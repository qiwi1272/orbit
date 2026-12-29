"""Orbit's local HTTP and WebSocket daemon. Run with python3 -I orbitd.py."""
from __future__ import annotations

import argparse
import asyncio
from collections import OrderedDict
from contextlib import ExitStack, suppress
import hashlib
from http import HTTPStatus
import importlib.util
import inspect
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import signal
import sqlite3
import ssl
import stat
import sys
import threading
import time
from typing import Any, NamedTuple
from urllib.parse import parse_qsl, unquote


def sibling(name):
    module = sys.modules.get(name) or sys.modules.get(f"orbit_lib.{name}")
    if module is not None:
        sys.modules.setdefault(name, module)
        return module
    here = Path(__file__).resolve().parent
    for path in (here / f"{name}.py", here / "orbit_lib" / f"{name}.py"):
        if path.is_file():
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            alias = f"orbit_lib.{name}" if path.parent.name == "orbit_lib" else None
            if alias:
                sys.modules.setdefault(alias, module)
            try:
                spec.loader.exec_module(module)
            except BaseException:
                sys.modules.pop(name, None)
                if alias and sys.modules.get(alias) is module:
                    sys.modules.pop(alias, None)
                raise
            return module
    raise FileNotFoundError(f"Orbit module not found: {name}")


store = sibling("orbit_db")
harnesses = sibling("orbit_harnesses")
auth = sibling("orbit_auth")
ws = sibling("orbit_ws")

DEFAULT_PORT = 4780
MAX_BODY = 1024 * 1024
MAX_IMPORT_BODY = 9 * 1024 * 1024
JSON_TYPE = "application/json; charset=utf-8"
WEB_ROOT = Path(__file__).resolve().with_name("web")
RESOURCE = re.compile(r"/api/(projects|sessions|groups)(?:/([0-9]+)(?:/([a-z]+))?)?")
FORGEJO = re.compile(r"/api/forgejo/(status|summary)")
LAN_VIEWER = re.compile(r"/api/lan-viewer/summary")
DOCTOR = re.compile(r"/api/doctor")
SEARCH = re.compile(r"/api/search")
EXPORT = re.compile(r"/api/export")
IMPORT = re.compile(r"/api/import")
REMOTES = re.compile(r"/api/remotes(?:/([^/]+))?")
SETTINGS = re.compile(r"/api/settings")
CAPABILITIES = re.compile(r"/api/capabilities")
SHARED_SERVERS = re.compile(r"/api/shared-servers(?:/(start))?")
FLEET = re.compile(r"/api/fleet")
WORKTREE = re.compile(r"/api/projects/([0-9]+)/worktrees(?:/([^/]+)(?:/(diff))?)?")
PROJECT_GIT = re.compile(r"/api/projects/([0-9]+)/git-remotes")
PROJECT_FILES = re.compile(r"/api/projects/([0-9]+)/(files|file-preview|file-raw)")
CLOUD_BATCH_STATUS = re.compile(r"/api/cloud-batch/status")
GROUP_CLOUD_BATCH = re.compile(r"/api/groups/([0-9]+)/cloud-batch")
WEBSOCKET = re.compile(r"/ws/sessions/([0-9]+)")
SIGNALS = {"SIGTERM": signal.SIGTERM, "SIGINT": signal.SIGINT, "SIGKILL": signal.SIGKILL}
MAX_TAIL_BYTES = 65536
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_DCS_RE = re.compile(r"\x1b[P_^][^\x1b]*\x1b\\")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ANSI_ESC_RE = re.compile(r"\x1b[@-Z\\-_]")


def strip_ansi(text: str) -> str:
    text = _ANSI_OSC_RE.sub("", text)
    text = _ANSI_DCS_RE.sub("", text)
    text = _ANSI_CSI_RE.sub("", text)
    text = _ANSI_ESC_RE.sub("", text)
    text = text.replace("\r\n", "\n")
    out_lines = []
    for line in text.split("\n"):
        if "\r" in line:
            parts = line.split("\r")
            line = next((p for p in reversed(parts) if p), "")
        out_lines.append("".join(ch for ch in line if ch == "\t" or ch.isprintable()))
    return "\n".join(out_lines)


class Request(NamedTuple):
    method: str
    path: str
    query: dict
    headers: dict[str, str]
    body: bytes

    def json(self) -> dict:
        if not self.body:
            return {}
        media = self.headers.get("content-type", "").partition(";")[0]
        if media.strip().lower() != "application/json":
            raise ValueError("Expected application/json.")
        try:
            obj = json.loads(self.body.decode("utf-8"))
        except (ValueError, RecursionError):
            raise ValueError("Invalid UTF-8 JSON body.") from None
        if not isinstance(obj, dict):
            raise ValueError("Expected a JSON object.")
        return obj


async def read_request(reader: asyncio.StreamReader) -> Request:
    """Read a single bounded request. Every HTTP response closes the connection."""
    try:
        raw = await reader.readuntil(b"\r\n\r\n")
    except asyncio.LimitOverrunError:
        raise ValueError("Request headers too large.") from None
    first, *lines = raw[:-4].decode("ascii").split("\r\n")
    parts = first.split(" ")
    if len(parts) != 3 or parts[2] != "HTTP/1.1":
        raise ValueError("Expected HTTP/1.1.")
    method, target, _ = parts
    if (not target.startswith("/") or target.startswith("//") or "#" in target
            or not target.isprintable() or not re.fullmatch("[A-Z]+", method)):
        raise ValueError("Invalid request line.")
    headers = {}
    for line in lines:
        name, sep, value = line.partition(":")
        name = name.lower()
        if (not sep or not re.fullmatch(r"[a-z0-9!#$%&'*+.^_|~-]+", name)
                or name in headers or not value.replace("\t", " ").isprintable()):
            raise ValueError("Invalid or duplicate HTTP header.")
        headers[name] = value.strip(" \t")
    if not re.fullmatch(r"(?:[a-zA-Z0-9_.-]+|\[[a-fA-F0-9:.]+\])(?::[0-9]{1,5})?",
                        headers.get("host", "")):
        raise ValueError("Expected a Host header.")
    length = headers.get("content-length", "0")
    if "transfer-encoding" in headers or not re.fullmatch("[0-9]{1,16}", length):
        raise ValueError("Expected Content-Length framing.")
    path, _, query = target.partition("?")
    path = unquote(path, errors="strict")
    if not path.isprintable() or "\\" in path:
        raise ValueError("Invalid request path.")
    limit = MAX_IMPORT_BODY if (method == "POST" and path == "/api/import") else MAX_BODY
    if int(length) > limit:
        label = "9 MiB" if limit == MAX_IMPORT_BODY else "1 MiB"
        raise auth.HTTPError(413, "invalid_request", f"Request body exceeds {label}.")
    if int(length) and method == "GET":
        raise ValueError("Unexpected request body.")
    params = parse_qsl(query, keep_blank_values=True, max_num_fields=32, errors="strict")
    if len(params) != len(dict(params)):
        raise ValueError("Duplicate query parameter.")
    return Request(method, path, dict(params), headers, await reader.readexactly(int(length)))


_CSP = (
    "default-src 'self'; connect-src 'self' ws: wss:; img-src 'self' data:; "
    "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'"
)


def _validate_tls_key(path: str | Path) -> None:
    """Verify the TLS private key is an owner-only regular file without symlinks."""
    target = Path(path)
    if not target.is_absolute():
        target = Path.cwd() / target
    parts = target.parts
    if not parts or ".." in parts:
        raise PermissionError("TLS private key path must not contain '..' components.")
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    err = "TLS private key must be a regular file owned by the current user with mode 0600 (no symlinks)."
    try:
        with ExitStack() as stack:
            directory = os.open(target.anchor or ".", dir_flags)
            stack.callback(os.close, directory)
            for part in parts[1:-1]:
                child = os.open(part, dir_flags, dir_fd=directory)
                stack.callback(os.close, child)
                directory = child
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
    except OSError:
        raise PermissionError(err) from None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or (info.st_mode & 0o077) != 0):
        raise PermissionError(err)


class Response(NamedTuple):
    status: int
    data: Any = None
    cookie: str | None = None
    media_type: str = JSON_TYPE
    etag: str | None = None
    inline_image: bool = False

    def encode(self, *, tls: bool = False) -> bytes:
        lines = [f"HTTP/1.1 {self.status} {HTTPStatus(self.status).phrase}",
                 "Connection: close",
                 "X-Content-Type-Options: nosniff", "X-Frame-Options: DENY"]
        if self.inline_image:
            lines.extend(("Content-Disposition: inline", "Content-Security-Policy: default-src 'none'"))
        else:
            lines.append("Content-Security-Policy: " + _CSP)
        if self.etag is not None and self.status in (200, 304):
            lines.extend(("Cache-Control: private, no-cache", f"ETag: {self.etag}"))
        else:
            lines.append("Cache-Control: no-store")
        if tls:
            lines.append("Strict-Transport-Security: max-age=31536000")
        if self.cookie:
            lines.append("Set-Cookie: " + self.cookie)
        body = b""
        if self.status not in (204, 304):
            body = self.data if isinstance(self.data, bytes) else json.dumps(self.data).encode()
            lines.extend((f"Content-Type: {self.media_type}", f"Content-Length: {len(body)}"))
        return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + body


def error(status: int, code: str, message: str) -> Response:
    return Response(status, {"error": {"code": code, "message": message}})


_STATIC_CACHE_ENTRIES = 64
_STATIC_CACHE_MAX_FILE_BYTES = 512 * 1024
_STATIC_CACHE: OrderedDict[tuple[int, int, int, int], tuple[str, str, bytes]] = OrderedDict()
_STATIC_CACHE_LOCK = threading.Lock()


def _static_key(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def _static_asset(fd: int, name: str) -> tuple[str, str, bytes]:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise LookupError("Asset not found.")
    key = _static_key(info)
    # A rename or hard link can give the same inode a different media type.
    media = mimetypes.guess_type(name)[0] or "application/octet-stream"
    with _STATIC_CACHE_LOCK:
        cached = _STATIC_CACHE.get(key)
        if cached is not None and cached[1] == media:
            _STATIC_CACHE.move_to_end(key)
            return cached

    # Keep disk I/O and hashing outside the lock shared by request threads.
    with open(fd, "rb", closefd=False) as asset:
        data = asset.read()
    etag = f'"{hashlib.sha256(data).hexdigest()[:16]}"'
    entry = (etag, media, data)
    if len(data) == info.st_size <= _STATIC_CACHE_MAX_FILE_BYTES and _static_key(os.fstat(fd)) == key:
        with _STATIC_CACHE_LOCK:
            _STATIC_CACHE[key] = entry
            _STATIC_CACHE.move_to_end(key)
            if len(_STATIC_CACHE) > _STATIC_CACHE_ENTRIES:
                _STATIC_CACHE.popitem(last=False)
    return entry


def static_file(root: Path, path: str, if_none_match: str | None = None) -> Response:
    if path == "/":
        name = "index.html"
    elif path.startswith("/static/"):
        name = path[len("/static/"):]
    elif path.startswith("/vendor/"):
        name = path[1:]
    else:
        raise LookupError("Unknown route.")
    parts = name.split("/")
    if any(not part or part.startswith(".") for part in parts):
        raise PermissionError("Invalid asset path.")
    try:
        # Pin the original components, including the web root, even on cache hits.
        with ExitStack() as stack:
            directory = None
            for component in (*root.parts, *parts[:-1]):
                directory = os.open(component, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                stack.callback(os.close, directory)
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            stack.callback(os.close, fd)
            etag, media, data = _static_asset(fd, parts[-1])
    except PermissionError:
        raise PermissionError("Invalid asset path.") from None
    except (OSError, RuntimeError):
        raise LookupError("Asset not found.") from None
    if if_none_match:
        tags = (tag.strip().removeprefix("W/") for tag in if_none_match.split(","))
        if if_none_match == "*" or etag in tags:
            return Response(304, etag=etag)
    return Response(200, data, media_type=media, etag=etag)


def fields(data: dict, allowed: str, required: str = "") -> dict:
    """Only explicitly permitted fields may reach the DB and argv builders."""
    if data.keys() - set(allowed.split()):
        raise ValueError("Unexpected request field.")
    for key in required.split():
        if key not in data:
            raise ValueError(f"Missing {key}.")
    return data


def filters(query: dict, allowed: str) -> dict:
    params = fields(query, allowed).copy()
    for key in ("project_id", "group_id", "limit", "after_id"):
        if key in params:
            if not re.fullmatch("[0-9]+", params[key]):
                raise ValueError(f"Invalid {key}.")
            params[key] = int(params[key])
    return params


def terminal_input(text: str, submit: bool, mode: str = "pty") -> bytes:
    if not isinstance(text, str) or type(submit) is not bool:
        raise ValueError("Expected a string and a boolean submit flag.")
    return (text + ("\r" if submit and mode == "pty" else "")).encode("utf-8")


def command(harness: str, mode: str, cwd: str, data: dict) -> list[str]:
    options = {}
    if harness in ("agy", "codex"):
        options.update(resume_id=data.get("external_id") or None, model=data.get("model"),
                       effort=data.get("effort"))
        if mode == "structured":
            options["prompt"] = data.get("prompt")
        if harness == "codex" and not (mode == "structured" and options["resume_id"]):
            options.update(cwd=cwd, sandbox=data.get("sandbox"))
        if harness == "codex" and mode == "pty" and data.get("profile") is not None:
            options["profile"] = data.get("profile")
    return harnesses.build_command(harness, mode, **options)


class Upgrade(NamedTuple):
    headers: bytes
    session_id: int
    identity: auth.Identity
    backend: Any


class _Batch:
    """Let orbit_db's individual 'with db' writes share one outer transaction."""

    def __init__(self, db):
        self.execute = db.execute

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        # Only the outer sqlite3.Connection context commits or rolls back.
        return False


class OrbitDaemon:
    def __init__(self, *, host=None, port=DEFAULT_PORT, lan=False, allow_insecure_lan=False,
                 require_auth=False, observer_token=False, ssl_context=None, db_path=None,
                 web_root=WEB_ROOT, backend=None, exec_backend=None, groups=None, forgejo=None,
                 worktrees=None, lan_viewer=None, recovery=None, batch=None, doctor=None,
                 search=None, dispatch=None, portable=None, remotes=None,
                 shared=None, hub=None, settings=None, files=None, cloud_batch=None):
        self.host = host if host is not None else ("0.0.0.0" if lan else "127.0.0.1")
        if not self.host or not 0 <= port <= 65535:
            raise ValueError("Expected a host and a port between 0 and 65535.")
        self.port = port
        self.lan = lan or not auth.is_loopback(self.host)
        if self.lan and ssl_context is None and not allow_insecure_lan:
            raise ValueError("LAN mode requires --tls-cert and --tls-key (or --allow-insecure-lan).")
        self.ssl_context = ssl_context
        self.auth = auth.Auth(required=self.lan or require_auth or observer_token,
                              observer_token=observer_token, tls=ssl_context is not None)
        self.web_root = Path(web_root)
        self.db_path = db_path or store.account_file()
        self.backends = {"pty": backend, "structured": exec_backend or backend}
        self.groups = groups
        self._forgejo = forgejo
        self._injected_forgejo = forgejo is not None
        self._worktrees = worktrees
        self._lan_viewer = lan_viewer
        self._injected_lan_viewer = lan_viewer is not None
        self._recovery = recovery
        self._batch = batch
        self._doctor = doctor
        self._search = search
        self._dispatch_mod = dispatch
        self._portable = portable
        self._remotes = remotes
        self._shared = shared
        self._hub = hub
        self._settings = settings
        self._files = files
        self._cloud_batch = cloud_batch
        self.daemon_id = None
        self.server = None
        self._local_server = None
        self._resources = ExitStack()
        self._clients = set()
        self._websockets = {}
        self._watchers = {}
        self._active_batch_workers = 0

    def _active_worker_count(self) -> int:
        return len(self._watchers) + self._active_batch_workers

    def _atomic_pty_writer(self, backend):
        write_all = getattr(backend, "write_all", None)
        return write_all if inspect.iscoroutinefunction(write_all) else None

    def _effective_settings(self) -> dict[str, Any]:
        try:
            resolved = self._settings_service().resolve_effective_settings()
            eff = resolved.get("effective") if isinstance(resolved, dict) else None
            return eff if isinstance(eff, dict) else {}
        except (auth.HTTPError, OSError, PermissionError, ValueError):
            return {}

    async def start(self):
        if self.server is not None:
            raise RuntimeError("Daemon already started.")
        self._mutation_lock = asyncio.Lock()
        self.started = time.monotonic()
        self.harnesses = harnesses.probe_harnesses()
        self.db = self._resources.enter_context(store.open_directory(self.db_path))
        try:
            self.daemon_id = self._hub_service().load_daemon_id(Path(self.db_path).with_name("daemon-id"))
        except (OSError, PermissionError, ValueError, auth.HTTPError):
            self.daemon_id = secrets.token_hex(16)
        try:
            self._recovery_service().reconcile_stale_sessions(self.db)
        except auth.HTTPError:
            pass
        try:
            options = dict(ssl=self.ssl_context, limit=32768, start_serving=False)
            self.server = await asyncio.start_server(self._client, self.host, self.port, **options)
            self.port = self.server.sockets[0].getsockname()[1]
            # orbit-ctl only accepts loopback URLs. An explicit LAN address
            # doesn't cover loopback, so reserve it before issuing child tokens.
            local = {"127.0.0.1": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::1": "[::1]", "::": "[::1]"}
            for sock in self.server.sockets:
                address, port = sock.getsockname()[:2]
                if address in local:
                    self._local_address = f"{local[address]}:{port}"
                    break
            else:
                self._local_server = await asyncio.start_server(self._client, "127.0.0.1", self.port,
                                                                 **options)
                self._local_address = f"127.0.0.1:{self.port}"
                await self._local_server.start_serving()
            await self.server.start_serving()
        except BaseException:
            for server in (self.server, self._local_server):
                if server:
                    server.close()
            self.server = self._local_server = None
            self._resources.close()
            raise
        return self

    async def close(self):
        if self.server is None:
            return
        servers = [s for s in (self.server, self._local_server) if s]
        self.server = self._local_server = None
        for server in servers:
            server.close()
        try:
            for client in self._clients:
                client.cancel()
            await asyncio.gather(*self._clients, return_exceptions=True)
            managers = {id(b): b for b in self.backends.values() if b is not None}
            await asyncio.gather(*(self._teardown(b) for b in managers.values()))
            await asyncio.gather(*(server.wait_closed() for server in servers))
        finally:
            pending = list(self._watchers)
            for task in self._watchers.values():
                task.cancel()
            await asyncio.gather(*self._watchers.values(), return_exceptions=True)
            try:
                for sid in pending:
                    with suppress(LookupError):
                        store.update_session(self.db, sid, state="exited")
            finally:
                self.auth.revoke_all_worker_tokens()
                self._resources.close()

    async def _teardown(self, backend):
        teardown = getattr(backend, "close_all", None) or getattr(backend, "kill_all", None)
        if teardown:
            await teardown()
        else:
            sessions = (store.get_session(self.db, sid) for sid in self._watchers)
            await asyncio.gather(*(self._stop(s) for s in sessions
                                   if s and self.backends[s["mode"]] is backend))

    async def _client(self, reader, writer):
        task = asyncio.current_task()
        self._clients.add(task)
        try:
            if self.server is None:
                return
            peer = writer.get_extra_info("peername")[0]
            try:
                request = await asyncio.wait_for(read_request(reader), 15)
                result = await self._route(request, peer)
            except auth.HTTPError as exc:
                result = error(exc.status, exc.code, str(exc))
            except (ValueError, OverflowError) as exc:
                result = error(400, "invalid_request", str(exc))
            except LookupError as exc:
                result = error(404, "not_found", str(exc))
            except PermissionError as exc:
                result = error(403, "forbidden", str(exc))
            except (RuntimeError, sqlite3.IntegrityError):
                result = error(409, "conflict", "Operation conflicts with current state.")
            except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
                return
            except Exception as exc:
                # Never log requests, headers, child environments or tokens.
                print(f"orbitd: request failed ({type(exc).__name__})", file=sys.stderr)
                result = error(500, "internal_error", "Operation failed.")
            if isinstance(result, Upgrade):
                identity = result.identity
                self._websockets[task] = (identity, auth.normalize_peer(peer))
                writer.write(result.headers)
                timeout = None if identity.expires_at is None else identity.expires_at - time.time()
                await asyncio.wait_for(ws.serve(reader, writer, result.backend, result.session_id,
                                                identity.role), timeout)
            else:
                writer.write(result.encode(tls=self.auth.tls))
                await asyncio.wait_for(writer.drain(), 15)
        except (ConnectionError, asyncio.TimeoutError, ssl.SSLError):
            pass
        finally:
            self._websockets.pop(task, None)
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), 2)
            except (OSError, asyncio.TimeoutError):
                writer.transport.abort()
            except asyncio.CancelledError:
                writer.transport.abort()
                raise
            finally:
                self._clients.discard(task)

    async def _route(self, request: Request, peer: str) -> Response | Upgrade:
        method, path, query, headers, _ = request
        if method == "GET" and not path.startswith(("/api/", "/ws/")):
            return await asyncio.to_thread(static_file, self.web_root, path, headers.get("if-none-match"))
        if method == "GET" and path == "/api/health":
            return Response(200, {"version": "0.17.0", "daemon_id": self.daemon_id,
                                  "bind_mode": "lan" if self.lan else "loopback",
                                  "auth_required": self.auth.required, "harnesses": self.harnesses,
                                  "active_sessions": len(self._watchers),
                                  "uptime_seconds": int(time.monotonic() - self.started)})
        if method == "POST" and path == "/api/auth/pair":
            self.auth.check_origin(headers)
            identity = self.auth.pair(peer, request.json().get("token"))
            return Response(200, {"authenticated": True, "role": identity.role,
                                  "expires_at": identity.expires_at}, self.auth.cookie(identity.token))

        identity = self.auth.authenticate(peer, headers)
        upgrade = WEBSOCKET.fullmatch(path)
        resource = RESOURCE.fullmatch(path)
        forgejo_match = FORGEJO.fullmatch(path)
        lan_viewer_match = LAN_VIEWER.fullmatch(path)
        doctor_match = DOCTOR.fullmatch(path)
        search_match = SEARCH.fullmatch(path)
        export_match = EXPORT.fullmatch(path)
        import_match = IMPORT.fullmatch(path)
        remotes_match = REMOTES.fullmatch(path)
        settings_match = SETTINGS.fullmatch(path)
        capabilities_match = CAPABILITIES.fullmatch(path)
        shared_match = SHARED_SERVERS.fullmatch(path)
        fleet_match = FLEET.fullmatch(path)
        worktree_match = WORKTREE.fullmatch(path)
        project_git_match = PROJECT_GIT.fullmatch(path)
        project_files_match = PROJECT_FILES.fullmatch(path)
        cloud_batch_status_match = CLOUD_BATCH_STATUS.fullmatch(path)
        group_cloud_batch_match = GROUP_CLOUD_BATCH.fullmatch(path)
        mutation = method != "GET"
        if mutation or upgrade:
            self.auth.check_origin(headers)
        # Only explicitly listed Wave 1/2/3/4 APIs are remotely accessible. Host
        # operations (login, settings/hooks, token rotation) have no LAN route.
        remote_actions = (
            None, "input", "resize", "kill", "dispatch", "events", "tail",
            "restart", "snapshot", "result", "health", "batch", "log", "timeline",
        )
        remote = (upgrade or (resource and resource[3] in remote_actions)
                  or (forgejo_match and method == "GET")
                  or (lan_viewer_match and method == "GET")
                  or (doctor_match and method == "GET")
                  or (search_match and method == "GET")
                  or (export_match and method == "GET")
                  or (import_match and method == "POST")
                  or (remotes_match and method in ("GET", "POST", "DELETE"))
                  or (settings_match and method in ("GET", "PATCH"))
                  or (capabilities_match and method == "GET")
                  or (shared_match and ((shared_match[1] is None and method == "GET")
                                        or (shared_match[1] == "start" and method == "POST")))
                  or (fleet_match and method == "GET")
                  or (worktree_match and method in ("GET", "DELETE"))
                  or (worktree_match and method == "POST"
                      and worktree_match[2] == "prune" and worktree_match[3] is None)
                  or (project_git_match and method == "GET")
                  or (project_files_match and method == "GET")
                  or (cloud_batch_status_match and method == "GET")
                  or (group_cloud_batch_match and method == "POST")
                  or path in ("/api/auth/me", "/api/accounts"))
        # Both roles can discard their own credential, including open streams.
        if method == "POST" and path == "/api/auth/logout":
            if identity.role == "worker":
                raise auth.HTTPError(403, "forbidden", "Worker token is not permitted on this route.")
            revoked = self.auth.logout(identity, headers)
            for task, (owner, _ws_peer) in list(self._websockets.items()):
                if owner in revoked:
                    task.cancel()
            return Response(204, cookie=self.auth.cookie(None))
        if identity.role == "worker":
            self._authorize_worker(identity, peer, method, path, resource, request)
        else:
            self.auth.authorize(identity, peer, mutation=mutation, host_only=not remote)
        if method == "POST" and path == "/api/auth/revoke-all":
            revoked = self.auth.revoke_all_sessions()
            closed = 0
            for task, (owner, ws_peer) in list(self._websockets.items()):
                if owner in revoked or not auth.is_loopback(ws_peer):
                    task.cancel()
                    closed += 1
            return Response(200, {"revoked_sessions": len(revoked), "closed_websockets": closed})
        if method == "GET" and upgrade:
            sid = int(upgrade[1])
            backend = self._managed(sid)
            backend.snapshot(sid)
            return Upgrade(ws.handshake(headers), sid, identity, backend)
        if method == "GET" and path == "/api/auth/me":
            return Response(200, {"authenticated": True, "role": identity.role,
                                  "loopback": auth.is_loopback(peer), "expires_at": identity.expires_at})
        if method == "GET" and path == "/api/accounts":
            return Response(200, {"accounts": store.list_accounts(self.db)})
        if forgejo_match and method == "GET":
            return await self._handle_forgejo(forgejo_match[1], query)
        if lan_viewer_match and method == "GET":
            refresh = fields(query, "refresh").get("refresh", "0")
            if refresh not in ("0", "1"):
                raise ValueError("refresh must be 0 or 1.")
            return Response(200, await asyncio.to_thread(
                self._lan_viewer_service().summary, force=(refresh == "1")
            ))
        if doctor_match and method == "GET":
            network = fields(query, "network").get("network", "0")
            if network not in ("0", "1"):
                raise ValueError("network must be 0 or 1.")
            active_ids = self._active_session_ids()
            doctor_svc = self._doctor_service()

            def _check():
                with store.open_directory(self.db_path) as db_conn:
                    return doctor_svc.run_doctor(
                        db_conn, db_path=self.db_path, web_root=self.web_root,
                        active_session_ids=active_ids, check_network=(network == "1"),
                    )

            return Response(200, await asyncio.to_thread(_check))
        if search_match and method == "GET":
            params = fields(query, "q project_id group_id kinds limit", "q")
            limit_raw = params.get("limit", "50")
            if not re.fullmatch(r"[0-9]{1,3}", limit_raw):
                raise ValueError("limit must be an integer between 1 and 200.")
            project_id = int(params["project_id"]) if "project_id" in params and re.fullmatch(r"[0-9]+", params["project_id"]) else None
            if "project_id" in params and project_id is None:
                raise ValueError("Invalid project_id.")
            group_id = int(params["group_id"]) if "group_id" in params and re.fullmatch(r"[0-9]+", params["group_id"]) else None
            if "group_id" in params and group_id is None:
                raise ValueError("Invalid group_id.")
            kinds = [k.strip() for k in params["kinds"].split(",") if k.strip()] if params.get("kinds") else None
            search_svc = self._search_service()

            def _run_search():
                with store.open_directory(self.db_path) as db_conn:
                    return search_svc.search_workspace(
                        db_conn, params["q"], project_id=project_id,
                        group_id=group_id, kinds=kinds, limit=int(limit_raw),
                    )

            return Response(200, await asyncio.to_thread(_run_search))
        if export_match and method == "GET":
            if identity.role != "controller":
                raise PermissionError("Controller access required.")
            params = fields(query, "include_events include_sessions include_conversations include_host_paths")
            for key, val in params.items():
                if val not in ("0", "1"):
                    raise ValueError(f"{key} must be 0 or 1.")
            bundle = self._portable_service().export_bundle(
                self.db,
                include_events=params.get("include_events", "1") == "1",
                include_sessions=params.get("include_sessions", "1") == "1",
                include_conversations=params.get("include_conversations", "0") == "1",
                include_host_paths=params.get("include_host_paths", "0") == "1",
            )
            return Response(200, bundle)
        if import_match and method == "POST":
            async with self._mutation_lock:
                if identity.token:
                    self.auth.authenticate(peer, headers)
                data = request.json()
                params = fields(data, "bundle mode remaps dry_run", "bundle")
                mode = params.get("mode", "merge")
                dry_run = params.get("dry_run", True)
                raw_remaps = params.get("remaps", [])
                if not isinstance(raw_remaps, list) or not all(
                    isinstance(pair, (list, tuple)) and len(pair) == 2 for pair in raw_remaps
                ):
                    raise ValueError("remaps must be a list of [old, new] pairs.")
                remaps = [(pair[0], pair[1]) for pair in raw_remaps]
                return Response(200, self._portable_service().import_bundle(
                    self.db, params["bundle"], mode=mode, remaps=remaps, dry_run=dry_run
                ))
        if remotes_match:
            svc = self._remotes_service()
            name = remotes_match[1]
            if method == "GET" and name is None:
                fields(query, "")
                return Response(200, {"profiles": svc.load_profiles(),
                                      "current_host": f"{self.host}:{self.port}"})
            if method == "POST" and name is None:
                async with self._mutation_lock:
                    if identity.token:
                        self.auth.authenticate(peer, headers)
                    validated = svc.validate_profile(request.json())
                    profiles = svc.upsert_profile(validated)
                    return Response(200, {"profile": validated, "profiles": profiles})
            if method == "DELETE" and name is not None:
                async with self._mutation_lock:
                    if identity.token:
                        self.auth.authenticate(peer, headers)
                    svc.delete_profile(name)
                    return Response(204)
            raise LookupError("Unknown remotes route.")
        if capabilities_match and method == "GET":
            fields(query, "")
            try:
                shared_svc = self._shared_service()
                shared_summary = await asyncio.to_thread(
                    shared_svc.shared_server_summary, active_workers=self._active_worker_count()
                )
            except (auth.HTTPError, OSError, ValueError, RuntimeError):
                shared_summary = None
            return Response(200, self._hub_service().build_capabilities(
                daemon_id=self.daemon_id, version="0.17.0",
                bind_mode="lan" if self.lan else "loopback",
                auth_required=self.auth.required, role=identity.role,
                harnesses=self.harnesses, active_sessions=len(self._watchers),
                shared_servers=shared_summary,
            ))
        if shared_match:
            shared_svc = self._shared_service()
            if shared_match[1] is None and method == "GET":
                fields(query, "")
                return Response(200, await asyncio.to_thread(
                    shared_svc.shared_server_summary, active_workers=self._active_worker_count()
                ))
            if shared_match[1] == "start" and method == "POST":
                async with self._mutation_lock:
                    if identity.token:
                        self.auth.authenticate(peer, headers)
                    data = fields(request.json(), "harness", "harness")
                    harness = data["harness"]
                    if harness not in ("codex", "agy"):
                        raise ValueError("harness must be 'codex' or 'agy'.")
                    starter = (shared_svc.start_codex_daemon
                               if harness == "codex" else shared_svc.start_agy_server)
                    res = await asyncio.to_thread(starter)
                    summary = await asyncio.to_thread(
                        shared_svc.shared_server_summary, active_workers=self._active_worker_count()
                    )
                    return Response(200, {"harness": harness, "result": res, "summary": summary})
            raise LookupError("Unknown shared-servers route.")
        if fleet_match and method == "GET":
            refresh = fields(query, "refresh").get("refresh", "0")
            if refresh not in ("0", "1"):
                raise ValueError("refresh must be 0 or 1.")
            local_health = {
                "daemon_id": self.daemon_id,
                "version": "0.17.0",
                "bind_mode": "lan" if self.lan else "loopback",
                "auth_required": self.auth.required,
                "harnesses": self.harnesses,
                "active_sessions": len(self._watchers),
                "uptime_seconds": int(time.monotonic() - self.started),
            }
            profiles = self._remotes_service().load_profiles()
            lan_url = None
            lan_fetcher = None
            try:
                lan_svc = self._lan_viewer_service()
                lan_url = getattr(lan_svc, "base_url", None)
                if lan_url:
                    force = refresh == "1"
                    lan_fetcher = lambda _url, _timeout: lan_svc.summary(force=force)
            except (auth.HTTPError, OSError, ValueError):
                lan_url = None
                lan_fetcher = None
            return Response(200, await asyncio.to_thread(
                self._hub_service().aggregate_fleet, profiles,
                local_health=local_health, lan_viewer_url=lan_url, lan_fetcher=lan_fetcher,
            ))
        if settings_match:
            settings_svc = self._settings_service()
            if method == "GET":
                fields(query, "")
                return Response(200, await asyncio.to_thread(settings_svc.resolve_effective_settings))
            if method == "PATCH":
                async with self._mutation_lock:
                    if identity.token:
                        self.auth.authenticate(peer, headers)
                    patch = request.json()
                    await asyncio.to_thread(settings_svc.update_settings, patch)
                    if not self._injected_forgejo:
                        self._forgejo = None
                    if not self._injected_lan_viewer:
                        self._lan_viewer = None
                    return Response(200, await asyncio.to_thread(settings_svc.resolve_effective_settings))
            raise LookupError("Unknown settings route.")
        if worktree_match:
            pid = int(worktree_match[1])
            name, sub = worktree_match[2], worktree_match[3]
            if not mutation:
                return await self._project_worktrees(method, pid, name, sub, query)
            async with self._mutation_lock:
                if identity.token:
                    self.auth.authenticate(peer, headers)
                return await self._project_worktrees(method, pid, name, sub, query, request.json() if method == "POST" else {})
        if project_git_match and method == "GET":
            return await self._project_git_remotes(int(project_git_match[1]), query)
        if project_files_match and method == "GET":
            return await self._project_files(int(project_files_match[1]), project_files_match[2], query)
        if cloud_batch_status_match and method == "GET":
            fields(query, "")
            return Response(200, await asyncio.to_thread(self._cloud_batch_service().cloud_batch_status))
        if group_cloud_batch_match and method == "POST":
            return await self._group_cloud_batch(
                identity, peer, headers, int(group_cloud_batch_match[1]), request.json()
            )
        if not resource:
            raise LookupError("Unknown route.")
        kind, item, action = resource.groups()
        item_id = int(item) if item else None
        handler = {"projects": self._projects, "sessions": self._sessions, "groups": self._groups}[kind]
        if not mutation:
            return await handler(method, item_id, action, query, {})
        if kind == "groups" and item_id is not None and action == "batch" and method == "POST":
            return await self._group_batch(identity, peer, headers, item_id, request.json())
        # Prevent a simultaneous spawn racing with project deletion, or a
        # membership edit halfway through a multi-session dispatch.
        async with self._mutation_lock:
            if identity.token:
                self.auth.authenticate(peer, headers)  # May have expired or logged out in queue.
            return await handler(method, item_id, action, query, request.json())

    async def _projects(self, method, pid, action, query, data):
        allowed = "name root_path default_harness notes"
        if action:
            raise LookupError("Unknown project route.")
        if pid is None:
            if method == "GET":
                archived = fields(query, "include_archived").get("include_archived", "0")
                if archived not in ("0", "1"):
                    raise ValueError("include_archived must be 0 or 1.")
                projects = store.list_projects(self.db, include_archived=archived == "1")
                return Response(200, {"projects": projects})
            if method == "POST":
                fields(data, allowed, "name root_path")
                create_data = dict(data)
                if "default_harness" not in create_data:
                    saved_harness = self._effective_settings().get("default_harness")
                    if saved_harness in harnesses.HARNESSES:
                        create_data["default_harness"] = saved_harness
                return Response(201, {"project": store.create_project(self.db, **create_data)})
        elif method == "GET":
            project = store.get_project(self.db, pid)
            if not project:
                raise LookupError("Project not found.")
            return Response(200, {"project": project})
        elif method == "PATCH":
            fields(data, allowed + " archived")
            return Response(200, {"project": store.update_project(self.db, pid, **data)})
        elif method == "DELETE":
            sessions = store.list_sessions(self.db, project_id=pid)
            await asyncio.gather(*(self._stop(s) for s in sessions))
            for session in sessions:
                self.auth.revoke_worker_token(session["id"])
            if not store.delete_project(self.db, pid):
                raise LookupError("Project not found.")
            return Response(204)
        raise LookupError("Unknown project route.")

    def _environment(self, session):
        env = os.environ.copy()
        scheme = "https" if self.auth.tls else "http"
        env.update(ORBIT_DAEMON_URL=f"{scheme}://{self._local_address}",
                   ORBIT_PROJECT_ID=str(session["project_id"]), ORBIT_SESSION_ID=str(session["id"]),
                   ORBIT_CTL=str(Path(__file__).resolve().with_name("orbit_ctl.py")))
        for name in ("ORBIT_GROUP_ID", "ORBIT_TOKEN"):
            env.pop(name, None)
        if session["group_id"] is not None:
            env["ORBIT_GROUP_ID"] = str(session["group_id"])
        role = session.get("role", "standalone")
        if self.auth.required:
            if role == "coordinator":
                env["ORBIT_TOKEN"] = self.auth.local_token
            elif role == "worker":
                env["ORBIT_TOKEN"] = self.auth.issue_worker_token(
                    session["id"], session.get("group_id"), session.get("project_id")
                )
        env.setdefault("TERM", "xterm-256color")
        return env

    @staticmethod
    def _authorize_worker(identity: auth.Identity, peer: str, method: str, path: str,
                          resource, request: Request) -> None:
        if not auth.is_loopback(peer):
            raise auth.HTTPError(403, "loopback_only", "Worker tokens require a loopback connection.")
        own_sid = identity.session_id
        own_gid = identity.group_id
        if method == "GET":
            if path in ("/api/capabilities", "/api/auth/me"):
                return
            if resource:
                kind, item, action = resource.groups()
                item_id = int(item) if item else None
                if kind == "sessions" and own_sid is not None and item_id == own_sid and action is None:
                    return
                if (kind == "groups" and own_gid is not None and item_id == own_gid
                        and action in (None, "events", "health")):
                    return
            raise auth.HTTPError(403, "forbidden", "Worker token is not permitted on this route.")
        if method == "POST" and resource:
            kind, item, action = resource.groups()
            item_id = int(item) if item else None
            if kind == "groups" and own_gid is not None and item_id == own_gid and action == "events":
                data = request.json()
                if type(data.get("session_id")) is int and data["session_id"] == own_sid:
                    return
                raise auth.HTTPError(403, "forbidden", "Worker tokens may only post events for their own session.")
        raise auth.HTTPError(403, "forbidden", "Worker token is not permitted on this route.")

    def _managed(self, sid):
        session = store.get_session(self.db, sid)
        backend = self.backends[session["mode"]] if session else None
        if backend is None:
            raise LookupError("Session unavailable.")
        return backend

    def _check_coordinator_slot(self, gid, pid):
        group = store.get_group(self.db, gid)
        if group is None:
            raise LookupError("Group not found.")
        if group["project_id"] != pid:
            raise ValueError("group_id must belong to the same project.")
        if group["coordinator_session_id"] is not None:
            raise auth.HTTPError(409, "conflict", "Group already has a coordinator.")

    def _activate_coordinator(self, session, gid):
        # Another database writer may have claimed the slot during spawn.
        # Never hold the SQLite write lock across a backend await.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._check_coordinator_slot(gid, session["project_id"])
            batch = _Batch(self.db)
            session = store.update_session(batch, session["id"], group_id=gid, state="running")
            store.update_group(batch, gid, coordinator_session_id=session["id"])
            return session

    async def _spawn(self, data):
        metadata = "project_id group_id role harness mode title cwd worktree_path account_id external_id"
        fields(data, metadata + " prompt model effort profile sandbox cols rows", "project_id")
        cols, rows = data.get("cols", 120), data.get("rows", 36)
        ws.validate_size(cols, rows)
        project = store.get_project(self.db, data["project_id"])
        if not project:
            raise LookupError("Project not found.")
        coordinator_group = data.get("group_id") if data.get("role") == "coordinator" else None
        if coordinator_group is not None:
            self._check_coordinator_slot(coordinator_group, project["id"])
        auto_worktree = False
        if (data.get("role") == "worker" and data.get("group_id") is not None
                and data.get("cwd") is None and data.get("worktree_path") is None):
            group = store.get_group(self.db, data["group_id"])
            if group is None:
                raise LookupError("Group not found.")
            if group["project_id"] != project["id"]:
                raise ValueError("group_id must belong to the same project.")
            auto_worktree = bool(group["use_worktrees"])
        harness = data.get("harness", project["default_harness"])
        mode = data.get("mode", "pty")
        cwd = project["root_path"] if data.get("cwd") is None else data["cwd"]
        harnesses.validate_cwd(cwd, must_exist=True)
        spawn_opts = dict(data)
        if harness == "codex" and "profile" not in spawn_opts:
            saved_profile = self._effective_settings().get("default_codex_profile")
            if isinstance(saved_profile, str) and saved_profile:
                spawn_opts["profile"] = saved_profile
        argv = command(harness, mode, cwd, spawn_opts)
        initial = data.get("prompt") if mode == "pty" else None
        if initial is not None:
            harnesses.validate_prompt(initial)
        backend = self.backends[mode]
        if backend is None:
            try:
                if mode == "structured":
                    backend = sibling("orbit_exec").ExecSessionBackend()
                else:
                    backend = sibling("orbit_pty").PtySessionBackend()
            except FileNotFoundError:
                raise auth.HTTPError(409, "conflict", "Session backend unavailable.") from None
            self.backends[mode] = backend
        attrs = {key: data[key] for key in metadata.split() if key in data}
        attrs["harness"] = harness
        if coordinator_group is not None:
            # Reserve an ID for the child without publishing half a group link.
            attrs["group_id"] = None
        session = store.create_session(self.db, **attrs)
        sid = session["id"]
        spawned = False
        created_worktree = None
        manager = None
        try:
            if auto_worktree:
                manager = self._group_service().WorktreeManager()
                created_worktree = await asyncio.to_thread(
                    manager.create_worktree, project["root_path"], sid
                )
                session = store.update_session(
                    self.db, sid, cwd=created_worktree, worktree_path=created_worktree
                )
                argv = command(harness, mode, created_worktree, spawn_opts)
            env = self._environment({**session, "group_id": data.get("group_id")})
            runtime = await backend.spawn(sid, argv, cwd=session["cwd"],
                                          env=env, cols=cols, rows=rows)
            spawned = True
            if initial is not None:
                await self._dispatch_service().send_pty_input(
                    self._write, sid, initial, harness=harness, mode="pty", submit=True,
                    bracketed_paste=(harness == "codex"),
                    atomic_writer=self._atomic_pty_writer(backend),
                )
            if coordinator_group is None:
                session = store.update_session(self.db, sid, state="running")
            else:
                session = self._activate_coordinator(session, coordinator_group)
        except BaseException:
            try:
                if spawned:
                    await self._stop(session)
            finally:
                if created_worktree is not None and manager is not None:
                    with suppress(OSError, RuntimeError, ValueError):
                        await asyncio.to_thread(
                            manager.remove_worktree, project["root_path"], created_worktree
                        )
                with suppress(LookupError):  # A concurrent project deletion can remove the reservation.
                    store.update_session(self.db, sid, state="error")
                self.auth.revoke_worker_token(sid)
            raise
        self._watchers[sid] = asyncio.create_task(self._watch(sid, backend))
        return Response(201, {"session": session, "runtime": runtime})

    async def _watch(self, sid, backend):
        """Persist child state even with no WebSocket clients attached."""
        try:
            async for event in backend.subscribe(sid):
                if event["type"] == "state":
                    store.update_session(self.db, sid, state=event["state"])
                elif event["type"] == "exit":
                    state = backend.snapshot(sid)["state"]
                    store.update_session(self.db, sid, state=state)
                    return
        except LookupError:
            pass  # The session or its project has been deleted.
        finally:
            self.auth.revoke_worker_token(sid)
            self._watchers.pop(sid, None)

    async def _stop(self, session):
        backend = self.backends[session["mode"]]
        if backend is not None:
            with suppress(LookupError):  # Historical session from a previous daemon.
                await backend.kill(session["id"])

    async def _discard(self, session):
        sid = session["id"]
        self.auth.revoke_worker_token(sid)
        watcher = self._watchers.pop(sid, None)
        if watcher is not None:
            if not watcher.done():
                watcher.cancel()
            with suppress(asyncio.CancelledError, LookupError):
                await watcher
        backend = self.backends[session["mode"]]
        if backend is None:
            return
        if hasattr(backend, "remove"):
            backend.remove(sid)
        elif isinstance(getattr(backend, "_sessions", None), dict):
            backend._sessions.pop(sid, None)
        elif isinstance(getattr(backend, "sessions", None), dict):
            backend.sessions.pop(sid, None)
            subs = getattr(backend, "subscribers", None)
            if isinstance(subs, dict):
                subs.pop(sid, None)

    async def _write(self, sid, payload):
        # Bound HTTP writes so a blocked child cannot indefinitely hold the
        # mutation lock and prevent a later kill request.
        try:
            await asyncio.wait_for(self._managed(sid).write(sid, payload), 10)
        except asyncio.TimeoutError:
            raise RuntimeError("Session input timed out.") from None

    async def _sessions(self, method, sid, action, query, data):
        if sid is None:
            if method == "GET":
                params = filters(query, "project_id group_id state harness role")
                return Response(200, {"sessions": store.list_sessions(self.db, **params)})
            if method == "POST":
                return await self._spawn(data)
            raise LookupError("Unknown session route.")
        session = store.get_session(self.db, sid)
        if session is None:
            raise LookupError("Session not found.")
        backend = self.backends[session["mode"]]
        if not action:
            if method == "GET":
                runtime = None
                if backend is not None:
                    with suppress(LookupError):
                        snap = backend.snapshot(sid)
                        runtime = {k: snap[k] for k in ("pid", "state", "exit_code", "cols", "rows", "seq")}
                return Response(200, {"session": session, "runtime": runtime})
            if method == "PATCH":
                fields(data, "group_id role title external_id account_id cwd worktree_path state")
                updated = store.update_session(self.db, sid, **data)
                if updated["role"] != session["role"] or updated["group_id"] != session["group_id"]:
                    self.auth.revoke_worker_token(sid)
                return Response(200, {"session": updated})
            if method == "DELETE":
                force = fields(query, "force").get("force", "0")
                if force not in ("0", "1"):
                    raise ValueError("force must be 0 or 1.")
                running = False
                if backend is not None:
                    with suppress(LookupError):
                        running = backend.snapshot(sid)["state"] in ("starting", "running", "waiting")
                if running and force != "1":
                    raise auth.HTTPError(
                        409,
                        "conflict",
                        "Stop the running session before deleting, or pass ?force=1.",
                    )
                if running:
                    await self._stop(session)
                await self._discard(session)
                store.delete_session(self.db, sid)
                return Response(204)
        if action == "result" and method == "GET":
            fields(query, "")
            if session["mode"] != "structured":
                raise ValueError("Structured result is only available for structured sessions.")
            if backend is not None and hasattr(backend, "result"):
                with suppress(LookupError):
                    return Response(200, backend.result(sid))
            state = "done" if session["state"] == "exited" else session["state"]
            return Response(200, {"session_id": sid, "state": state, "exit_code": None, "summary": ""})
        if action == "tail" and method == "GET":
            params = fields(query, "lines raw")
            lines_raw = params.get("lines", "80")
            if not re.fullmatch(r"[0-9]{1,4}", lines_raw) or not 1 <= int(lines_raw) <= 500:
                raise ValueError("lines must be an integer between 1 and 500.")
            raw_flag = params.get("raw", "0")
            if raw_flag not in ("0", "1"):
                raise ValueError("raw must be 0 or 1.")
            if backend is None:
                raise LookupError("Session unavailable.")
            snap = backend.snapshot(sid)
            decoded = snap["buffer"].decode("utf-8", "replace")
            content = decoded if raw_flag == "1" else strip_ansi(decoded)
            split_lines = content.split("\n") if raw_flag == "1" else content.splitlines()
            tail_lines = int(lines_raw)
            tail_text = "\n".join(split_lines[-tail_lines:])
            encoded = tail_text.encode("utf-8")
            if len(encoded) > MAX_TAIL_BYTES:
                tail_bytes = encoded[-MAX_TAIL_BYTES:]
                start = 0
                while start < len(tail_bytes) and start < 3 and 0x80 <= tail_bytes[start] <= 0xBF:
                    start += 1
                tail_text = tail_bytes[start:].decode("utf-8", "replace")
            return Response(200, {
                "session_id": sid,
                "state": snap["state"],
                "seq": snap["seq"],
                "lines": tail_lines,
                "text": tail_text,
            })
        if action == "log" and method == "GET":
            lines_raw = fields(query, "lines").get("lines", "300")
            if not re.fullmatch(r"[0-9]{1,4}", lines_raw) or not 1 <= int(lines_raw) <= 2000:
                raise ValueError("lines must be an integer between 1 and 2000.")
            buf = b""
            if backend is not None:
                with suppress(LookupError):
                    buf = backend.snapshot(sid)["buffer"]
            return Response(200, self._search_service().export_session_log(
                session, buf, max_lines=int(lines_raw)
            ))
        if method != "POST" or backend is None:
            raise LookupError("Session operation unavailable.")
        if action == "input":
            fields(data, "text submit bracketed_paste", "text")
            submit = data.get("submit", False)
            if "bracketed_paste" in data:
                bracketed = data["bracketed_paste"]
            elif submit is True and session["harness"] == "codex":
                bracketed = "\n" in data["text"].replace("\r\n", "\n")
            else:
                bracketed = False
            written = await self._dispatch_service().send_pty_input(
                self._write, sid, data["text"],
                harness=session["harness"], mode=session["mode"],
                submit=submit,
                bracketed_paste=bracketed,
                atomic_writer=self._atomic_pty_writer(backend) if session["mode"] == "pty" else None,
            )
            return Response(200, {"session_id": sid, "bytes_written": written})
        if action == "resize":
            fields(data, "cols rows", "cols rows")
            ws.validate_size(data["cols"], data["rows"])
            await backend.resize(sid, data["cols"], data["rows"])
            return Response(200, {"session_id": sid, **data})
        if action == "restart" and method == "POST":
            resume = fields(data, "resume").get("resume", True)
            if type(resume) is not bool:
                raise ValueError("resume must be a boolean.")
            spec = self._recovery_service().build_relaunch_spec(self.db, sid, resume=resume)
            spawn_keys = ("project_id", "group_id", "role", "harness", "mode", "title",
                          "cwd", "worktree_path", "account_id", "external_id")
            spawn_data = {k: spec[k] for k in spawn_keys if spec.get(k) is not None or k == "worktree_path"}
            cleared_group = None
            if spec["role"] == "coordinator" and spec["group_id"] is not None:
                grp = store.get_group(self.db, spec["group_id"])
                if grp and grp["coordinator_session_id"] == sid:
                    store.update_group(self.db, spec["group_id"], coordinator_session_id=None)
                    cleared_group = spec["group_id"]
            try:
                resp = await self._spawn(spawn_data)
            except BaseException:
                if cleared_group is not None:
                    with suppress(LookupError):
                        store.update_group(self.db, cleared_group, coordinator_session_id=sid)
                raise
            return Response(201, {**resp.data, "replaced_session_id": sid, "cwd_fallback": spec["cwd_fallback"]})
        if action == "kill":
            name = fields(data, "signal").get("signal", "SIGTERM")
            if not isinstance(name, str) or name not in SIGNALS:
                raise ValueError("Expected SIGTERM, SIGINT or SIGKILL.")
            await backend.kill(sid, sig=SIGNALS[name])
            watcher = self._watchers.get(sid)
            if watcher is not None:
                with suppress(asyncio.TimeoutError, asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(watcher), 1)
            store.update_session(self.db, sid, state="exited")
            self.auth.revoke_worker_token(sid)
            return Response(200, {"session_id": sid, "state": "exited"})
        raise LookupError("Unknown session route.")

    async def _groups(self, method, gid, action, query, data):
        allowed = "name coordinator_session_id use_worktrees status"
        if gid is None:
            if method == "GET":
                params = filters(query, "project_id status")
                return Response(200, {"groups": store.list_groups(self.db, **params)})
            if method == "POST":
                fields(data, allowed + " project_id", "name project_id")
                return Response(201, {"group": self._group_service().create_group(self.db, **data)})
            raise LookupError("Unknown group route.")
        group = store.get_group(self.db, gid)
        if not group:
            raise LookupError("Group not found.")
        if not action:
            if method == "GET":
                return Response(200, {"group": group, "sessions": store.list_sessions(self.db, group_id=gid),
                                      "events": store.list_group_events(self.db, gid)})
            if method == "PATCH":
                fields(data, allowed)
                return Response(200, {"group": store.update_group(self.db, gid, **data)})
            if method == "DELETE":
                store.delete_group(self.db, gid)
                return Response(204)
        if action == "events":
            if method == "GET":
                params = filters(query, "after_id limit")
                return Response(200, {"events": store.list_group_events(self.db, gid, **params)})
            if method == "POST":
                fields(data, "kind summary session_id", "kind summary")
                return Response(201, {"event": self._group_service().post_board(self.db, gid, **data)})
        if action == "snapshot" and method == "GET":
            max_events_raw = fields(query, "max_events").get("max_events", "50")
            if not re.fullmatch(r"[0-9]{1,3}", max_events_raw) or not 1 <= int(max_events_raw) <= 200:
                raise ValueError("max_events must be an integer between 1 and 200.")
            return Response(200, self._recovery_service().export_group_snapshot(
                self.db, gid, max_events=int(max_events_raw)
            ))
        if action == "health" and method == "GET":
            fields(query, "")
            sessions = store.list_sessions(self.db, group_id=gid)
            runtimes = {}
            for member in sessions:
                backend = self.backends.get(member["mode"])
                if backend is not None:
                    with suppress(LookupError):
                        runtimes[member["id"]] = backend.snapshot(member["id"])
            events = store.list_group_events(self.db, gid, limit=200)
            return Response(200, self._batch_service().summarize_group_health(
                group, sessions, runtimes, events
            ))
        if action == "timeline" and method == "GET":
            limit_raw = fields(query, "limit").get("limit", "100")
            if not re.fullmatch(r"[0-9]{1,3}", limit_raw) or not 1 <= int(limit_raw) <= 500:
                raise ValueError("limit must be an integer between 1 and 500.")
            return Response(200, self._search_service().group_timeline(
                self.db, gid, limit=int(limit_raw)
            ))
        if action == "dispatch" and method == "POST":
            return await self._dispatch(group, data)
        raise LookupError("Unknown group route.")

    def _forgejo_service(self):
        if self._forgejo is None:
            try:
                mod = sibling("orbit_forgejo")
            except FileNotFoundError:
                raise auth.HTTPError(409, "conflict", "Forgejo service unavailable.") from None
            self._forgejo = mod.ForgejoClient(**mod.load_config(settings=self._effective_settings()))
        return self._forgejo

    def _worktree_service(self):
        if self._worktrees is None:
            try:
                self._worktrees = sibling("orbit_worktrees")
            except FileNotFoundError:
                raise auth.HTTPError(409, "conflict", "Worktree service unavailable.") from None
        return self._worktrees

    async def _handle_forgejo(self, action, query):
        if action == "status":
            fields(query, "")
            return Response(200, await asyncio.to_thread(self._forgejo_service().status))
        if action == "summary":
            refresh = fields(query, "refresh").get("refresh", "0")
            if refresh not in ("0", "1"):
                raise ValueError("refresh must be 0 or 1.")
            return Response(200, await asyncio.to_thread(
                self._forgejo_service().summary, force=(refresh == "1")
            ))
        raise LookupError("Unknown Forgejo route.")

    async def _project_worktrees(self, method, pid, name, sub, query, data=None):
        project = store.get_project(self.db, pid)
        if not project:
            raise LookupError("Project not found.")
        svc = self._worktree_service()
        if name is None and sub is None and method == "GET":
            fields(query, "")
            sessions = store.list_sessions(self.db, project_id=pid)
            items = await asyncio.to_thread(svc.list_worktrees, project["root_path"], sessions=sessions)
            return Response(200, {"project_id": pid, "worktrees": items})
        if name == "prune" and sub is None and method == "POST":
            fields(query, "")
            params = fields(data or {}, "dry_run")
            dry_run = params.get("dry_run", True)
            if type(dry_run) is not bool:
                raise ValueError("dry_run must be a boolean.")
            active_paths = [
                s["worktree_path"] for s in store.list_sessions(self.db, project_id=pid)
                if s.get("worktree_path") and s["state"] in ("starting", "running", "waiting")
            ]
            result = await asyncio.to_thread(
                svc.prune_clean_orphans, project["root_path"],
                active_paths=active_paths, dry_run=dry_run,
            )
            return Response(200, {"project_id": pid, "dry_run": dry_run, **result})
        if name is None:
            raise LookupError("Unknown worktree route.")
        if ".." in name or name.endswith((".", ".lock")):
            raise ValueError("Invalid worktree name.")
        harnesses.validate_session_id(name)
        wt_path = Path(project["root_path"]) / ".orbit-worktrees" / name
        if not wt_path.exists() and not wt_path.is_symlink():
            raise LookupError("Worktree not found.")
        if sub == "diff" and method == "GET":
            fields(query, "")
            detail = await asyncio.to_thread(svc.inspect_worktree, project["root_path"], wt_path)
            return Response(200, {"project_id": pid, "worktree": detail})
        if sub is None and method == "DELETE":
            force = fields(query, "force").get("force", "0")
            if force not in ("0", "1"):
                raise ValueError("force must be 0 or 1.")
            await asyncio.to_thread(svc.remove_worktree, project["root_path"], wt_path, force=(force == "1"))
            return Response(204)
        raise LookupError("Unknown worktree route.")

    def _lan_viewer_service(self):
        if self._lan_viewer is None:
            try:
                mod = sibling("orbit_lan_viewer")
            except FileNotFoundError:
                raise auth.HTTPError(409, "conflict", "LAN viewer service unavailable.") from None
            self._lan_viewer = mod.LanViewerClient(**mod.load_config(settings=self._effective_settings()))
        return self._lan_viewer

    def _recovery_service(self):
        if self._recovery is None:
            try:
                self._recovery = sibling("orbit_recovery")
            except FileNotFoundError:
                raise auth.HTTPError(409, "conflict", "Recovery service unavailable.") from None
        return self._recovery

    def _batch_service(self):
        if self._batch is None:
            try:
                self._batch = sibling("orbit_batch")
            except FileNotFoundError:
                raise auth.HTTPError(409, "conflict", "Batch service unavailable.") from None
        return self._batch

    def _doctor_service(self):
        if self._doctor is None:
            try:
                self._doctor = sibling("orbit_doctor")
            except FileNotFoundError:
                raise auth.HTTPError(409, "conflict", "Doctor service unavailable.") from None
        return self._doctor

    def _search_service(self):
        if self._search is None:
            try:
                self._search = sibling("orbit_search")
            except FileNotFoundError:
                raise auth.HTTPError(409, "conflict", "Search service unavailable.") from None
        return self._search

    def _dispatch_service(self):
        if self._dispatch_mod is None:
            try:
                self._dispatch_mod = sibling("orbit_dispatch")
            except FileNotFoundError:
                raise auth.HTTPError(409, "conflict", "Dispatch service unavailable.") from None
        return self._dispatch_mod

    def _portable_service(self):
        if self._portable is None:
            try:
                self._portable = sibling("orbit_portable")
            except FileNotFoundError:
                raise auth.HTTPError(409, "conflict", "Portable export service unavailable.") from None
        return self._portable

    def _remotes_service(self):
        if self._remotes is None:
            try:
                self._remotes = sibling("orbit_remotes")
            except FileNotFoundError:
                raise auth.HTTPError(409, "conflict", "Remotes service unavailable.") from None
        return self._remotes

    def _shared_service(self):
        if self._shared is None:
            try:
                self._shared = sibling("orbit_shared")
            except FileNotFoundError:
                raise auth.HTTPError(409, "conflict", "Shared server service unavailable.") from None
        return self._shared

    def _hub_service(self):
        if self._hub is None:
            try:
                self._hub = sibling("orbit_hub")
            except FileNotFoundError:
                raise auth.HTTPError(409, "conflict", "Hub service unavailable.") from None
        return self._hub

    def _settings_service(self):
        if self._settings is None:
            try:
                self._settings = sibling("orbit_settings")
            except FileNotFoundError:
                raise auth.HTTPError(409, "conflict", "Settings service unavailable.") from None
        return self._settings

    def _files_service(self):
        if self._files is None:
            try:
                self._files = sibling("orbit_files")
            except FileNotFoundError:
                raise auth.HTTPError(409, "conflict", "File browser service unavailable.") from None
        return self._files

    def _cloud_batch_service(self):
        if self._cloud_batch is None:
            try:
                self._cloud_batch = sibling("orbit_cloud_batch")
            except FileNotFoundError:
                raise auth.HTTPError(409, "conflict", "Cloud batch service unavailable.") from None
        return self._cloud_batch

    async def _project_git_remotes(self, pid: int, query: dict[str, str]):
        project = store.get_project(self.db, pid)
        if not project:
            raise LookupError("Project not found.")
        params = fields(query, "remote branch")
        mod = sibling("orbit_forgejo")
        remote = params.get("remote") or None
        branch = params.get("branch") or None
        if remote or branch:
            summary = await asyncio.to_thread(
                mod.select_git_remote_summary, project["root_path"], remote=remote, branch=branch
            )
        else:
            summary = await asyncio.to_thread(mod.inspect_git_remotes, project["root_path"])
        return Response(200, {"project_id": pid, **summary})

    async def _project_files(self, pid: int, action: str, query: dict[str, str]):
        project = store.get_project(self.db, pid)
        if not project:
            raise LookupError("Project not found.")
        svc = self._files_service()
        if action == "files":
            params = fields(query, "path worktree include_hidden limit")
            include_hidden = params.get("include_hidden", "0")
            if include_hidden not in ("0", "1"):
                raise ValueError("include_hidden must be 0 or 1.")
            limit_raw = params.get("limit", str(svc.DEFAULT_MAX_ENTRIES))
            if not re.fullmatch(r"[0-9]{1,4}", limit_raw) or not 1 <= int(limit_raw) <= 500:
                raise ValueError("limit must be an integer between 1 and 500.")
            worktree = params.get("worktree") or None
            scoped = await asyncio.to_thread(svc.resolve_scoped_root, project["root_path"], worktree=worktree)
            listing = await asyncio.to_thread(
                svc.list_directory, scoped, params.get("path", ""),
                include_hidden=(include_hidden == "1"), limit=int(limit_raw),
            )
            return Response(200, {"project_id": pid, "worktree": worktree, **listing})
        if action == "file-preview":
            params = fields(query, "path worktree max_bytes max_lines", "path")
            max_bytes_raw = params.get("max_bytes", str(svc.DEFAULT_MAX_PREVIEW_BYTES))
            max_lines_raw = params.get("max_lines", str(svc.DEFAULT_MAX_PREVIEW_LINES))
            if not re.fullmatch(r"[0-9]{1,6}", max_bytes_raw) or not 1 <= int(max_bytes_raw) <= 262144:
                raise ValueError("max_bytes must be an integer between 1 and 262144.")
            if not re.fullmatch(r"[0-9]{1,4}", max_lines_raw) or not 1 <= int(max_lines_raw) <= 2000:
                raise ValueError("max_lines must be an integer between 1 and 2000.")
            worktree = params.get("worktree") or None
            scoped = await asyncio.to_thread(svc.resolve_scoped_root, project["root_path"], worktree=worktree)
            preview = await asyncio.to_thread(
                svc.read_file_preview, scoped, params["path"],
                max_bytes=int(max_bytes_raw), max_lines=int(max_lines_raw), redact=True,
            )
            return Response(200, {"project_id": pid, "worktree": worktree, **preview})
        if action == "file-raw":
            params = fields(query, "path worktree", "path")
            worktree = params.get("worktree") or None
            scoped = await asyncio.to_thread(svc.resolve_scoped_root, project["root_path"], worktree=worktree)
            img = await asyncio.to_thread(svc.read_file_image, scoped, params["path"])
            return Response(200, img["data"], media_type=img["media_type"], inline_image=True)
        raise LookupError("Unknown file browser route.")

    def _active_session_ids(self) -> list[int]:
        active = []
        for backend in {id(b): b for b in self.backends.values() if b is not None}.values():
            for sid in list(self._watchers):
                with suppress(LookupError):
                    if backend.snapshot(sid)["state"] in ("starting", "running", "waiting"):
                        active.append(sid)
        return sorted(set(active))

    def _group_service(self):
        if self.groups is None:
            try:
                self.groups = sibling("orbit_groups")
            except FileNotFoundError:
                raise auth.HTTPError(409, "conflict", "Group service unavailable.") from None
        return self.groups

    async def _group_cloud_batch(self, identity, peer, headers, gid, data):
        cloud_svc = self._cloud_batch_service()
        async with self._mutation_lock:
            if identity.token:
                self.auth.authenticate(peer, headers)
            if store.get_group(self.db, gid) is None:
                raise LookupError("Group not found.")

        def _run():
            with store.open_directory(self.db_path) as db_conn:
                return cloud_svc.run_cloud_batch(db_conn, gid, data)

        result = await asyncio.to_thread(_run)
        return Response(200, result)

    async def _group_batch(self, identity, peer, headers, gid, data):
        if isinstance(data, dict) and data.get("provider") == "cloud":
            return await self._group_cloud_batch(identity, peer, headers, gid, data)
        params = fields(data, "tasks max_concurrency post_board", "tasks")
        max_concurrency = params.get("max_concurrency")
        post_board = params.get("post_board", True)
        if not isinstance(post_board, bool):
            raise ValueError("post_board must be a boolean.")
        batch_svc = self._batch_service()
        if max_concurrency is not None and (
            not isinstance(max_concurrency, int) or isinstance(max_concurrency, bool)
            or not 1 <= max_concurrency <= batch_svc.MAX_CONCURRENCY
        ):
            raise ValueError(f"max_concurrency must be an integer between 1 and {batch_svc.MAX_CONCURRENCY}.")
        async with self._mutation_lock:
            if identity.token:
                self.auth.authenticate(peer, headers)
            if store.get_group(self.db, gid) is None:
                raise LookupError("Group not found.")
            backend = self.backends["structured"]
            if backend is None:
                try:
                    backend = sibling("orbit_exec").ExecSessionBackend()
                except FileNotFoundError:
                    raise auth.HTTPError(409, "conflict", "Structured session backend unavailable.") from None
                self.backends["structured"] = backend
            active_workers = self._active_worker_count()
        codex_shared = True
        if max_concurrency is None:
            try:
                shared_summary = await asyncio.to_thread(
                    self._shared_service().shared_server_summary, active_workers=active_workers
                )
                codex_shared = bool(shared_summary.get("codex", {}).get("running", False))
            except (auth.HTTPError, OSError, ValueError, RuntimeError):
                codex_shared = True

        def on_worker_delta(delta: int) -> None:
            self._active_batch_workers = max(0, self._active_batch_workers + delta)

        batch_sids: list[int] = []

        def batch_env(session):
            batch_sids.append(session["id"])
            return self._environment(session)

        try:
            results = await batch_svc.run_structured_batch(
                backend, self.db, gid, params["tasks"],
                max_concurrency=max_concurrency, post_board=post_board,
                env_factory=batch_env,
                codex_shared=codex_shared, active_workers=active_workers,
                on_worker_delta=on_worker_delta,
            )
        finally:
            for sid in batch_sids:
                self.auth.revoke_worker_token(sid)
        return Response(200, {"group_id": gid, "results": results})

    async def _dispatch(self, group, data):
        fields(data, "target prompt submit kind sender_session_id", "target prompt")
        harnesses.validate_prompt(data["prompt"])
        submit = data.get("submit", True)
        members = {s["id"]: s for s in store.list_sessions(self.db, group_id=group["id"])}
        dispatch_svc = self._dispatch_service()

        async def deliver(sid: int, payload: bytes) -> int:
            member = members.get(sid)
            if member and member["mode"] == "pty" and member["harness"] in ("codex", "agy") and submit:
                raw_text = payload[:-1].decode("utf-8") if payload.endswith(b"\r") else payload.decode("utf-8")
                backend = self.backends.get(member["mode"])
                return await dispatch_svc.send_pty_input(
                    self._write, sid, raw_text, harness=member["harness"], mode="pty", submit=True,
                    bracketed_paste=(member["harness"] == "codex"),
                    atomic_writer=self._atomic_pty_writer(backend),
                )
            await self._write(sid, payload)
            return len(payload)

        result = await self._group_service().dispatch(self.db, group["id"], runner=deliver, **data)
        return Response(200, result)


async def run(daemon: OrbitDaemon):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        await daemon.start()
        scheme = "https" if daemon.auth.tls else "http"
        host = f"[{daemon.host}]" if ":" in daemon.host else daemon.host
        print(f"Orbit listening on {scheme}://{host}:{daemon.port}", flush=True)
        if daemon.auth.controller_token:
            print("Controller pairing token:", daemon.auth.controller_token, flush=True)
        if daemon.auth.observer_token:
            print("Observer pairing token:", daemon.auth.observer_token, flush=True)
        await stop.wait()
    finally:
        try:
            await daemon.close()
        finally:
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(sig)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--host", help="bind address (default 127.0.0.1, or 0.0.0.0 with --lan)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="TCP port (default %(default)s)")
    parser.add_argument("--lan", action="store_true", help="enable LAN mode and require TLS + authentication")
    parser.add_argument("--allow-insecure-lan", action="store_true",
                        help="allow plaintext HTTP in LAN mode (not recommended)")
    parser.add_argument("--require-auth", action="store_true", help="require pairing even on loopback")
    parser.add_argument("--observer-token", action="store_true", help="also enable read-only pairing")
    parser.add_argument("--tls-cert", help="TLS certificate chain (PEM)")
    parser.add_argument("--tls-key", help="TLS private key (PEM, owner-only mode 0600)")
    parser.add_argument("--db", help="SQLite database path (default ~/.orbit-agy/accounts.sqlite3)")
    args = parser.parse_args()
    if bool(args.tls_cert) != bool(args.tls_key):
        parser.error("--tls-cert and --tls-key must be supplied together")
    lan_mode = args.lan or (args.host is not None and not auth.is_loopback(args.host))
    if lan_mode and not args.tls_cert and not args.allow_insecure_lan:
        parser.error("LAN mode requires --tls-cert and --tls-key (or pass --allow-insecure-lan)")
    context = None
    try:
        if args.tls_cert:
            _validate_tls_key(args.tls_key)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(args.tls_cert, args.tls_key)
        daemon = OrbitDaemon(host=args.host, port=args.port, lan=args.lan,
                             allow_insecure_lan=args.allow_insecure_lan,
                             require_auth=args.require_auth, observer_token=args.observer_token,
                             ssl_context=context, db_path=args.db)
        asyncio.run(run(daemon))
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
