"""Standalone loopback workspace for Orbit daemons and local SSH forwards."""
from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
from contextlib import ExitStack
import hashlib
import http.client
from http import HTTPStatus
import importlib.util
import sys
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import signal
import ssl
import stat
from typing import NamedTuple
from urllib.parse import unquote, urlsplit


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


orbit_remotes = sibling("orbit_remotes")
orbit_hub = sibling("orbit_hub")
orbit_forgejo = sibling("orbit_forgejo")
orbit_lan_viewer = sibling("orbit_lan_viewer")

DEFAULT_WORKSPACE_HOST = "127.0.0.1"
DEFAULT_WORKSPACE_PORT = 4790
DEFAULT_LOCAL_DAEMON = "http://127.0.0.1:4780"
MAX_BODY = 1024 * 1024
MAX_IMPORT_BODY = 9 * 1024 * 1024
_LOOPBACK = ("127.0.0.1", "localhost", "::1")
_WEB_ROOT = Path(__file__).resolve().with_name("web")
_ROUTE = re.compile(r"/d/([^/]+)(/api/.+|/ws/sessions/[0-9]+)")
_LONG_API = re.compile(r"^/api/groups/[0-9]+/(?:cloud-)?batch$")
_SECURITY = (
    "X-Content-Type-Options: nosniff", "X-Frame-Options: DENY",
    "Content-Security-Policy: default-src 'self'; connect-src 'self' ws: wss:; img-src 'self' data:; "
    "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'",
)


def is_loopback_url(url: str) -> bool:
    try:
        return urlsplit(orbit_forgejo.validate_base_url(url)).hostname in _LOOPBACK
    except (TypeError, ValueError):
        return False


def rewrite_set_cookie_path(header_value: str, host_name: str) -> str:
    if not isinstance(host_name, str) or not orbit_remotes.PROFILE_NAME_RE.fullmatch(host_name):
        raise ValueError("Invalid workspace host name.")
    if "\r" in header_value or "\n" in header_value:
        raise ValueError("Invalid cookie header.")
    # Skip the name/value pair, even for a cookie named Path. Do not split
    # on commas (Expires dates contain them) or reserialize other attributes.
    scope = f"Path=/d/{host_name}/"
    value, count = re.subn(r"(?i)(;[ \t]*)path[ \t]*=[^;]*", rf"\g<1>{scope}", header_value)
    return value if count else header_value.rstrip("; ") + "; " + scope


class _HTTPError(Exception):
    def __init__(self, status, code, message, **details):
        super().__init__(message)
        self.status = status
        self.data = {"error": {"code": code, "message": message, **details}}


def _offline():
    return _HTTPError(502, "host_offline", "Cannot reach the selected daemon.")


def _localhost_health(url, timeout):
    """Probe the same IPv4 socket as the proxy, retaining the configured TLS name."""
    base = urlsplit(url)
    tls = base.scheme == "https"
    port = base.port or (443 if tls else 80)
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        if tls:
            client.connect()
            client.sock = ssl.create_default_context().wrap_socket(client.sock, server_hostname="localhost")
        client.request("GET", base.path, headers={"Host": base.netloc, "Accept": "application/json"})
        with client.getresponse() as response:
            if response.status != 200:
                return response.status, ""
            data = response.read(orbit_hub.MAX_RESPONSE_BYTES + 1)
            if len(data) > orbit_hub.MAX_RESPONSE_BYTES or response.length:
                raise ValueError("Invalid health response size.")
            return response.status, data.decode("utf-8")
    finally:
        client.close()


def _head(status, headers, *, upgrade=False, etag=None, tls=False, csp=None):
    try:
        reason = HTTPStatus(status).phrase
    except ValueError:
        reason = ""
    connection = "Upgrade" if upgrade else "close"
    security = _SECURITY if csp is None else (*_SECURITY[:-1], f"Content-Security-Policy: {csp}")
    lines = [f"HTTP/1.1 {status} {reason}", f"Connection: {connection}", *security, *headers]
    if etag is not None and status in (200, 304):
        lines.extend(("Cache-Control: private, no-cache", f"ETag: {etag}"))
    else:
        lines.append("Cache-Control: no-store")
    if tls:
        lines.append("Strict-Transport-Security: max-age=31536000")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


def _response(status, body, media="application/json; charset=utf-8", *, etag=None, tls=False):
    if not isinstance(body, bytes):
        body = json.dumps(body, separators=(",", ":")).encode()
    headers = [f"Content-Type: {media}", f"Content-Length: {len(body)}"]
    return _head(status, headers, etag=etag, tls=tls) + body


def _asset(root, path, if_none_match=None, *, tls=False):
    if path == "/":
        name = "index.html"
    elif path.startswith("/static/"):
        name = path[len("/static/"):]
    elif path.startswith("/vendor/"):
        name = path[1:]
    else:
        raise _HTTPError(404, "not_found", "Unknown route.")
    parts = name.split("/")
    if any(not part or part.startswith(".") for part in parts):
        raise _HTTPError(403, "forbidden", "Invalid asset path.")
    # Pin each directory while descending, including the configured web root.
    try:
        with ExitStack() as stack:
            directory = None
            for part in (*root.parts, *parts[:-1]):
                directory = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                stack.callback(os.close, directory)
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
            stack.callback(os.close, fd)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise _HTTPError(404, "not_found", "Asset not found.")
            with open(fd, "rb", closefd=False) as asset:
                data = asset.read()
    except OSError:
        raise _HTTPError(404, "not_found", "Asset not found.") from None
    etag = f'"{hashlib.sha256(data).hexdigest()[:16]}"'
    if if_none_match:
        tags = (tag.strip().removeprefix("W/") for tag in if_none_match.split(","))
        if if_none_match == "*" or etag in tags:
            return _head(304, [], etag=etag, tls=tls)
    media = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return _response(200, data, media, etag=etag, tls=tls)


async def _read_head(reader):
    raw = await reader.readuntil(b"\r\n\r\n")
    first, *lines = raw[:-4].decode("latin-1").split("\r\n")
    fields = []
    for line in lines:
        name, sep, value = line.partition(":")
        if (not sep or not re.fullmatch(r"[a-zA-Z0-9!#$%&'*+.^_|~-]+", name)
                or not value.replace("\t", " ").isprintable()):
            raise ValueError("Invalid HTTP header.")
        fields.append((name.lower(), value.strip(" \t")))
    return first, fields


class _Request(NamedTuple):
    method: str
    path: str
    query: str
    headers: dict[str, str]
    body: bytes


async def _read_request(reader):
    first, fields = await _read_head(reader)
    match = re.fullmatch(r"([A-Z]+) (/[^ #]*) HTTP/1\.1", first)
    if not match or not first.isascii() or not first.isprintable():
        raise ValueError("Invalid request line.")
    method, target = match.groups()
    headers = dict(fields)
    if len(headers) != len(fields) or "transfer-encoding" in headers:
        raise ValueError("Ambiguous request headers.")
    # A loopback bind by itself does not constrain the browser's Host header.
    host = headers.get("host", "").lower()
    if not re.fullmatch(r"(127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?", host):
        raise _HTTPError(403, "forbidden", "Expected a loopback Host.")
    path, sep, query = target.partition("?")
    decoded = unquote(path, errors="strict")
    if (not decoded.isprintable() or "\\" in decoded or decoded.startswith("//")
            or any(part in (".", "..") for part in decoded.split("/"))):
        raise ValueError("Invalid request path.")
    length = headers.get("content-length", "0")
    if not re.fullmatch(r"[0-9]{1,16}", length):
        raise ValueError("Invalid Content-Length.")
    importing = method == "POST" and re.fullmatch(r"/d/[^/]+/api/import", path)
    if int(length) > (MAX_IMPORT_BODY if importing else MAX_BODY):
        raise _HTTPError(413, "invalid_request", "Request body exceeds the size limit.")
    if method == "GET" and int(length):
        raise ValueError("Unexpected request body.")
    return _Request(method, path, sep + query, headers, await reader.readexactly(int(length)))


def _upstream_head(request, base, path, websocket):
    # Only forward end-to-end fields used by the daemon. In particular, never
    # let incoming Host, forwarding headers or framing select the destination.
    lines = [f"{request.method} {base.path}{path}{request.query} HTTP/1.1",
             f"Host: {base.netloc}"]
    if websocket or "origin" in request.headers:
        lines.append(f"Origin: {base.scheme}://{base.netloc}")
    if websocket:
        lines.extend(("Connection: Upgrade", "Upgrade: websocket"))
    else:
        lines.extend(("Connection: close", f"Content-Length: {len(request.body)}"))
    for name, value in request.headers.items():
        if (name in ("cookie", "authorization", "content-type", "accept")
                or websocket and name.startswith("sec-websocket-")):
            lines.append(f"{name}: {value}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


async def _daemon_reply(reader, host_name, websocket):
    """Scope every cookie, including on errors, before releasing any response."""
    first, fields = await _read_head(reader)
    match = re.fullmatch(r"HTTP/1\.[01] ([1-5][0-9]{2})(?: .*)?", first)
    if not match:
        raise ValueError("Invalid daemon response.")
    status = int(match[1])
    upgrade = status == 101
    if status < 200 and not (upgrade and websocket
                            and dict(fields).get("upgrade", "").lower() == "websocket"):
        raise ValueError("Unexpected daemon upgrade.")
    headers = []
    if upgrade:
        headers.append("Upgrade: websocket")
    length = None
    chunked = False
    csp = None
    for name, value in fields:
        if name == "set-cookie":
            headers.append("Set-Cookie: " + rewrite_set_cookie_path(value, host_name))
        elif name == "content-security-policy" and value.strip().lower() == "default-src 'none'":
            csp = "default-src 'none'"
        elif name == "content-length":
            if length is not None or not re.fullmatch(r"[0-9]{1,16}", value):
                raise ValueError("Invalid response length.")
            length = int(value)
        elif name == "transfer-encoding":
            if chunked or value.lower() != "chunked":
                raise ValueError("Invalid transfer encoding.")
            chunked = True
        elif (name in ("content-type", "content-encoding", "content-disposition", "retry-after")
              or upgrade and name.startswith("sec-websocket-")):
            headers.append(f"{name}: {value}")
    # Never follow redirects or expose a Location that can leave this route.
    if chunked and length is not None:
        raise ValueError("Ambiguous daemon response.")
    if upgrade or status in (204, 304):
        length = 0
    elif chunked:
        headers.append("Transfer-Encoding: chunked")
    elif length is not None:
        headers.append(f"Content-Length: {length}")
    return _head(status, headers, upgrade=upgrade, csp=csp), length, upgrade


async def _copy(reader, writer, remaining=None):
    while remaining != 0:
        size = 65536 if remaining is None else min(remaining, 65536)
        data = await reader.read(size)
        if not data:
            break
        writer.write(data)
        await writer.drain()
        if remaining is not None:
            remaining -= len(data)


async def _relay(reader, writer, remote_reader, remote_writer):
    pumps = (asyncio.create_task(_copy(reader, remote_writer)),
             asyncio.create_task(_copy(remote_reader, writer)))
    try:
        await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in pumps:
            task.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)


async def _close(writer):
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), 2)
    except (OSError, asyncio.TimeoutError):
        writer.transport.abort()


async def _discard_upload(reader):
    # The client may still be sending a large body when it receives the 413.
    # Drain in bounded chunks so closing the socket doesn't reset the response.
    remaining = 2 * MAX_IMPORT_BODY
    while remaining:
        data = await reader.read(min(remaining, 65536))
        if not data:
            break
        remaining -= len(data)


class WorkspaceServer:
    def __init__(self, *, host=DEFAULT_WORKSPACE_HOST, port=DEFAULT_WORKSPACE_PORT,
                 local_daemon=DEFAULT_LOCAL_DAEMON, remotes_path=None, web_root=None,
                 timeout=5.0, long_timeout=600.0, probe_fetcher=None):
        if not isinstance(host, str) or host.lower() not in _LOOPBACK:
            raise ValueError("Workspace requires a loopback bind address.")
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("Invalid workspace port.")
        if not is_loopback_url(local_daemon):
            raise ValueError("Workspace requires a loopback local daemon.")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Expected a positive timeout.")
        if not math.isfinite(long_timeout) or long_timeout <= 0:
            raise ValueError("Expected a positive long_timeout.")
        self.host = "127.0.0.1" if host.lower() == "localhost" else host
        self.port = port
        self.local_daemon = orbit_remotes.validate_profile({"name": "local", "url": local_daemon})["url"]
        self.remotes_path = remotes_path
        self.web_root = _WEB_ROOT if web_root is None else Path(web_root)
        self.timeout = timeout
        self.long_timeout = float(long_timeout)
        self.probe_fetcher = probe_fetcher
        self.server = None
        self._clients = set()

    async def start(self):
        if self.server is not None:
            raise RuntimeError("Workspace already started.")
        self.server = await asyncio.start_server(self._client, self.host, self.port, limit=32768)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def close(self):
        server, self.server = self.server, None
        if server is None:
            return
        server.close()
        for task in self._clients:
            task.cancel()
        await asyncio.gather(*self._clients, return_exceptions=True)
        await server.wait_closed()

    def _profiles(self):
        profiles = {"local": {"name": "local", "url": self.local_daemon, "ssh_host": None, "notes": ""}}
        try:
            for profile in orbit_remotes.load_profiles(self.remotes_path):
                name = profile["name"]
                if name in profiles:
                    raise ValueError("Reserved workspace host name.")
                profiles[name] = {key: profile[key] for key in ("name", "url", "ssh_host", "notes")}
        except (OSError, ValueError):
            raise _HTTPError(503, "invalid_config", "Check remote profiles and file permissions.") from None
        return profiles

    async def _probe(self, profile):
        fetcher = self.probe_fetcher
        if fetcher is None and urlsplit(profile["url"]).hostname == "localhost":
            fetcher = _localhost_health
        return await asyncio.to_thread(orbit_hub.probe_daemon, profile, timeout=self.timeout, fetcher=fetcher)

    async def _discovery(self, probe):
        profiles = (await asyncio.to_thread(self._profiles)).values()
        result = {"mode": "workspace", "default_host": "local", "hosts": []}
        if probe:
            rows = await asyncio.gather(*(self._probe(profile) for profile in profiles))
        else:
            result["version"] = "0.17.0"
            rows = orbit_lan_viewer.redact_value(list(profiles))
        for profile, row in zip(profiles, rows):
            loopback = is_loopback_url(profile["url"])
            result["hosts"].append(dict(row, loopback=loopback, proxied=loopback))
        return _response(200, result)

    async def _route(self, request, reader, writer):
        if request.method not in ("GET", "POST", "PATCH", "DELETE"):
            raise _HTTPError(405, "method_not_allowed", "Unsupported method.")
        if request.method == "GET" and request.path in ("/workspace/config", "/workspace/hosts"):
            return await self._discovery(request.path == "/workspace/hosts")
        match = _ROUTE.fullmatch(request.path)
        if not match:
            if request.method == "GET":
                return await asyncio.to_thread(_asset, self.web_root, unquote(request.path),
                                               request.headers.get("if-none-match"),
                                               tls=writer.get_extra_info("ssl_object") is not None)
            raise _HTTPError(404, "not_found", "Unknown route.")
        name, path = match.groups()
        websocket = path.startswith("/ws/")
        headers = request.headers
        origin = headers.get("origin")
        if (websocket or request.method != "GET") and origin is not None:
            if origin.lower() != "http://" + headers["host"].lower():
                raise _HTTPError(403, "forbidden", "Origin does not match this workspace.")
        if websocket and (request.method != "GET" or headers.get("upgrade", "").lower() != "websocket"):
            raise _HTTPError(400, "invalid_request", "Expected a WebSocket upgrade.")
        profile = (await asyncio.to_thread(self._profiles)).get(name)
        if profile is None:
            raise _HTTPError(404, "not_found", "Unknown workspace host.")
        if not is_loopback_url(profile["url"]):
            raise _HTTPError(403, "loopback_only", "Use a loopback tunnel for this daemon.")
        expected = headers.get("x-orbit-expected-daemon-id")
        if expected:
            health = await self._probe(profile)
            if not health["reachable"]:
                raise _offline()
            if health["daemon_id"] != expected:
                raise _HTTPError(409, "daemon_mismatch", "The selected daemon has changed.",
                                 expected=expected, actual=health["daemon_id"])
        await self._proxy(request, profile, path, websocket, reader, writer)

    async def _proxy(self, request, profile, path, websocket, reader, writer):
        base = urlsplit(profile["url"])
        tls = base.scheme == "https"
        address = "127.0.0.1" if base.hostname == "localhost" else base.hostname
        port = base.port or (443 if tls else 80)
        remote_writer = None
        try:
            try:
                connect = asyncio.open_connection(address, port, ssl=tls,
                                                  server_hostname=base.hostname if tls else None)
                remote_reader, remote_writer = await asyncio.wait_for(connect, self.timeout)
                remote_writer.write(_upstream_head(request, base, path, websocket))
                remote_writer.write(request.body)
                await asyncio.wait_for(remote_writer.drain(), self.timeout)
                reply_timeout = (self.long_timeout
                                 if request.method == "POST" and _LONG_API.fullmatch(path)
                                 else self.timeout)
                reply = _daemon_reply(remote_reader, profile["name"], websocket)
                head, length, upgrade = await asyncio.wait_for(reply, reply_timeout)
            except (OSError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError,
                    asyncio.LimitOverrunError):
                raise _offline() from None
            # Once the status has been sent, a failure must close the stream.
            writer.write(head)
            await writer.drain()
            if upgrade:
                await _relay(reader, writer, remote_reader, remote_writer)
            else:
                await asyncio.wait_for(_copy(remote_reader, writer, length), self.timeout)
        finally:
            if remote_writer is not None:
                await _close(remote_writer)

    async def _client(self, reader, writer):
        task = asyncio.current_task()
        self._clients.add(task)
        try:
            if self.server is None:
                return
            oversized = False
            try:
                request = await asyncio.wait_for(_read_request(reader), 15)
                response = await self._route(request, reader, writer)
            except _HTTPError as exc:
                response = _response(exc.status, exc.data)
                oversized = exc.status == 413
            except (ValueError, asyncio.LimitOverrunError):
                response = _response(400, {"error": {"code": "invalid_request", "message": "Invalid request."}})
            if response is not None:
                writer.write(response)
                await asyncio.wait_for(writer.drain(), 15)
                if oversized:
                    writer.write_eof()
                    await asyncio.wait_for(_discard_upload(reader), 1)
        except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError):
            pass
        finally:
            try:
                await _close(writer)
            finally:
                self._clients.discard(task)


async def _run(server):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        await server.start()
        host = f"[{server.host}]" if ":" in server.host else server.host
        print(f"Orbit workspace listening on http://{host}:{server.port}", flush=True)
        await stop.wait()
    finally:
        await server.close()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--host", default=DEFAULT_WORKSPACE_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_WORKSPACE_PORT)
    parser.add_argument("--local-daemon", default=DEFAULT_LOCAL_DAEMON)
    parser.add_argument("--remotes", type=Path)
    parser.add_argument("--web-root", type=Path)
    args = parser.parse_args(argv)
    try:
        server = WorkspaceServer(host=args.host, port=args.port, local_daemon=args.local_daemon,
                                 remotes_path=args.remotes, web_root=args.web_root)
        asyncio.run(_run(server))
    except (OSError, ValueError, OverflowError):
        parser.error("Check the loopback bind address, port and local daemon URL.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
