"""Read-only LAN Forgejo summaries. Credentials stay in the token file and memory."""
from __future__ import annotations

from copy import deepcopy
import errno
import hashlib
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request


DEFAULT_BASE_URL = ""
DEFAULT_REPOS = ()
DEFAULT_TOKEN_PATH = Path.home() / ".orbit-agy" / "forgejo.token"
MAX_RESPONSE_BYTES = 256 * 1024
DEFAULT_TIMEOUT = 5.0
DEFAULT_CACHE_TTL = 15.0

_LOOPBACK = ("127.0.0.1", "::1", "localhost")
_PRIVATE = tuple(ipaddress.IPv4Network(net) for net in
                 ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
_TOKEN_PERMISSIONS = "Use a regular Forgejo token file without symlinks and chmod 600."
_TOKEN_LIMIT = 4096


def validate_base_url(url: str) -> str:
    # Match the entire authority, including brackets and port, before urllib
    # can normalize whitespace or interpret userinfo. Allow a subpath install.
    match = re.fullmatch(
        r"https?://(localhost|\[::1\]|[0-9.]+)(?::([0-9]{1,5}))?(/[^?#\\\s]*)?",
        url, re.ASCII | re.IGNORECASE,
    )
    if (not match or not url.isascii() or not url.isprintable()
            or (match[2] and not 1 <= int(match[2]) <= 65535)):
        raise ValueError("Expected a local HTTP(S) Forgejo base URL.")
    host = match[1].strip("[]").lower()
    if host not in _LOOPBACK:
        address = ipaddress.IPv4Address(host)
        if str(address) != host or not any(address in network for network in _PRIVATE):
            raise ValueError("Forgejo must use loopback or an RFC1918 IPv4 address.")
    return url.rstrip("/")


def validate_repo_slug(slug: str) -> tuple[str, str]:
    match = re.fullmatch(r"([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)", slug)
    if not match or any(part in (".", "..") for part in match.groups()):
        raise ValueError("Expected a Forgejo owner/repository slug.")
    return match[1], match[2]


def _validate_token(token: str) -> str:
    if not (0 < len(token) <= _TOKEN_LIMIT and token.isascii() and token.isprintable()):
        raise ValueError("Invalid Forgejo token file.")
    return token


def load_token(path: Path | str | None = None) -> str | None:
    try:
        # O_NONBLOCK prevents an unexpected FIFO from hanging the daemon.
        fd = os.open(DEFAULT_TOKEN_PATH if path is None else path,
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno not in (errno.ELOOP, errno.EACCES, errno.EPERM):
            raise
        raise PermissionError(_TOKEN_PERMISSIONS) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise PermissionError(_TOKEN_PERMISSIONS)
        if info.st_size > _TOKEN_LIMIT:
            raise ValueError("Forgejo token file exceeds 4096 bytes.")
        raw = os.read(fd, _TOKEN_LIMIT).strip()
    finally:
        os.close(fd)
    if not raw.isascii():
        raise ValueError("Invalid Forgejo token file.")
    return _validate_token(raw.decode("ascii"))


def _exclude_path(base_url: str) -> str | None:
    if urllib.parse.urlsplit(base_url).hostname not in _LOOPBACK:
        return shutil.which("mullvad-exclude")
    return None


def _repos(slugs) -> tuple[str, ...]:
    return tuple("/".join(validate_repo_slug(slug)) for slug in slugs)


def load_config() -> dict[str, Any]:
    base = os.environ.get("ORBIT_FORGEJO_URL") or DEFAULT_BASE_URL
    repos = os.environ.get("ORBIT_FORGEJO_REPOS", "").strip()
    return {
        "base_url": validate_base_url(base) if base else "",
        "repos": _repos(s.strip() for s in repos.split(",")) if repos else DEFAULT_REPOS,
        "token_path": Path(os.environ.get("ORBIT_FORGEJO_TOKEN_FILE") or DEFAULT_TOKEN_PATH),
        "use_mullvad_exclude": bool(base and os.environ.get("ORBIT_MULLVAD_EXCLUDE") == "1"
                                    and _exclude_path(base)),
    }


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class _FetchError(Exception):
    """Only fixed, locally generated messages may reach the dashboard."""


def _http_get(url: str, token: str, timeout: float) -> tuple[int, str]:
    # The helper is also an entry point. Apply the same LAN policy there.
    validate_base_url(url.partition("?")[0])
    if "#" in url or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Invalid Forgejo request.")
    request = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    request.add_unredirected_header("Authorization", "token " + _validate_token(token))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            data = response.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                raise _FetchError("Forgejo response exceeds the size limit.")
            return response.status, data.decode("utf-8")
    except urllib.error.HTTPError as error:
        # Reasons, response bodies and Location headers can echo credentials.
        with error:
            return error.code, ""


def _fetch_main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read(65536))
        status, body = _http_get(payload["url"], payload["token"], payload["timeout"])
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError,
            AttributeError, OverflowError, RecursionError, _FetchError):
        return 1
    print(json.dumps({"status": status, "body": body}))
    return 0


def _excluded_get(binary: str, url: str, token: str, timeout: float) -> tuple[int, str]:
    result = subprocess.run(
        [binary, sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--_fetch"],
        input=json.dumps({"url": url, "token": token, "timeout": timeout}),
        text=True, encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env={}, shell=False, timeout=timeout + 2,
    )
    if result.returncode:
        raise _FetchError("Forgejo helper failed.")
    response = json.loads(result.stdout)
    status, body = response["status"], response["body"]
    if (type(status) is not int or not 100 <= status <= 599
            or not isinstance(body, str) or len(body.encode()) > MAX_RESPONSE_BYTES):
        raise _FetchError("Invalid Forgejo helper response.")
    return status, body


def _credential(path: Path) -> tuple[str | None, str | None]:
    try:
        token = load_token(path)
    except PermissionError:
        return None, _TOKEN_PERMISSIONS
    except (OSError, ValueError):
        return None, "Cannot read a valid Forgejo token."
    return (token, None) if token else (None, "Forgejo token file is missing.")


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _object(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _rows(value: Any) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise _FetchError("Invalid Forgejo list response.")
    return value


def _head(row: dict) -> dict:
    commit = _object(row.get("commit"))
    author = _object(commit.get("author"))
    sha = _text(row.get("sha"))
    if not re.fullmatch(r"[a-fA-F0-9]{1,64}", sha):
        raise _FetchError("Invalid Forgejo commit SHA.")
    return {
        "sha": sha, "short_sha": sha[:8],
        "message": _text(commit.get("message")).partition("\n")[0],
        "author": _text(author.get("name")) or _text(_object(row.get("author")).get("login")),
        "timestamp": _text(author.get("date")) or _text(row.get("created")) or None,
    }


def _pulls(data: Any) -> list[dict]:
    return [{
        "number": pr["number"], "title": _text(pr.get("title")),
        "user": _text(_object(pr.get("user")).get("login")),
        "head": _text(_object(pr.get("head")).get("ref")),
        "draft": pr.get("draft") is True,
    } for pr in _rows(data)[:10] if type(pr.get("number")) is int]


def _runs(data: Any) -> list[dict]:
    if isinstance(data, dict):
        data = data.get("tasks") or data.get("workflow_runs") or data.get("runs") or []
    return [{
        "id": run["id"],
        "title": _text(run.get("title") or run.get("display_title") or run.get("name")),
        "status": _text(run.get("status")),
        "commit_sha": _text(run.get("commit_sha")) or _text(run.get("head_sha")),
    } for run in _rows(data)[:5] if type(run.get("id")) is int]


class ForgejoClient:
    def __init__(self, base_url=DEFAULT_BASE_URL, token_path=DEFAULT_TOKEN_PATH,
                 repos=DEFAULT_REPOS, timeout=DEFAULT_TIMEOUT, cache_ttl=DEFAULT_CACHE_TTL,
                 use_mullvad_exclude=None):
        self.base_url = validate_base_url(base_url) if base_url != "" else ""
        self.token_path = Path(token_path)
        self.repos = _repos(repos)
        self.timeout = timeout
        self.cache_ttl = cache_ttl
        self._exclude = _exclude_path(self.base_url) if self.base_url and use_mullvad_exclude else None
        self._lock = threading.Lock()
        self._cache = None

    def _get(self, path: str, token: str) -> Any:
        def safe_fields(fields):
            # Reject invalid Unicode and keep echoed credentials out of the
            # dashboard, the cache and subsequent branch/commit requests.
            for key, value in fields.items():
                if isinstance(value, str):
                    value.encode("utf-8")
                    fields[key] = value.replace(token, "[redacted]")
            return fields

        url = self.base_url + "/api/v1/" + path
        try:
            if self._exclude:
                status, body = _excluded_get(self._exclude, url, token, self.timeout)
            else:
                status, body = _http_get(url, token, self.timeout)
            if not 200 <= status < 300:
                raise _FetchError(f"Forgejo HTTP {status}.")
            return json.loads(body, object_hook=safe_fields)
        except (OSError, http.client.HTTPException, subprocess.SubprocessError):
            raise _FetchError("Forgejo request failed.") from None
        except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
            raise _FetchError("Invalid Forgejo response.") from None

    def _credentials(self):
        if not self.base_url or not self.repos:
            return None, "Set ORBIT_FORGEJO_URL and ORBIT_FORGEJO_REPOS on the Orbit host."
        return _credential(self.token_path)

    def status(self) -> dict[str, Any]:
        token, error = self._credentials()
        version = None
        if token:
            try:
                version = _text(_object(self._get("version", token)).get("version"))
                if not version:
                    raise _FetchError("Missing Forgejo version.")
            except _FetchError as exc:
                error = str(exc)
        return {"configured": bool(token), "reachable": bool(version), "base_url": self.base_url,
                "repos": list(self.repos), "version": version or None, "error": error}

    def repo_summary(self, slug: str) -> dict[str, Any]:
        validate_repo_slug(slug)
        return self._repo_summary(slug, *self._credentials())

    def _head_status(self, root: str, branch: str, token: str, result: dict) -> None:
        query = urllib.parse.urlencode({"sha": branch, "limit": 1})
        commits = _rows(self._get(f"{root}/commits?{query}", token))
        if not commits:
            return
        head = result["head"] = _head(commits[0])
        state = self._get(f"{root}/commits/{head['sha']}/status", token)
        if not isinstance(state, dict) or "state" not in state:
            raise _FetchError("Invalid Forgejo commit status.")
        result["ci_state"] = _text(state.get("state")) or "unknown"
        result["checks"] = [{
            "context": _text(check.get("context")),
            "state": _text(check.get("state") or check.get("status")),
            "description": _text(check.get("description")),
        } for check in _rows(state.get("statuses") or [])]

    def _repo_summary(self, slug: str, token: str | None, error: str | None) -> dict[str, Any]:
        result = {"repo": slug, "default_branch": None, "head": None,
                  "ci_state": "unknown", "checks": [], "open_prs": [], "runs": [],
                  "fetched_at": int(time.time()), "error": error}
        if not token:
            return result
        root = f"repos/{slug}"
        try:
            metadata = self._get(root, token)
            if not isinstance(metadata, dict) or "default_branch" not in metadata:
                raise _FetchError("Invalid Forgejo repository.")
        except _FetchError as exc:
            result["error"] = str(exc)
            return result

        branch = result["default_branch"] = _text(metadata["default_branch"]) or None
        if branch:
            try:
                self._head_status(root, branch, token, result)
            except _FetchError as exc:
                result["error"] = str(exc)
        try:
            result["open_prs"] = _pulls(self._get(root + "/pulls?state=open&limit=10", token))
        except _FetchError as exc:
            result["error"] = result["error"] or str(exc)
        try:
            result["runs"] = _runs(self._get(root + "/actions/tasks?limit=5", token))
        except _FetchError:
            pass  # Actions is optional, including on older Forgejo servers.
        return result

    def summary(self, repos=None, *, force: bool = False) -> dict[str, Any]:
        selected = self.repos if repos is None else _repos(repos)
        with self._lock:
            token, error = self._credentials()
            # Keep only the last selection. A removed or rotated token must
            # immediately invalidate cached private data, even within the TTL.
            key = (selected, hashlib.sha256(token.encode("ascii")).digest() if token else None)
            if token and not force and self._cache:
                cached_key, expires, value = self._cache
                if cached_key == key and time.monotonic() < expires:
                    return deepcopy(value)
            items = [self._repo_summary(slug, token, None) for slug in selected] if token else []
            reachable = any(item["error"] is None or item["default_branch"] for item in items)
            if items and not reachable:
                error = items[0]["error"]
            value = {"configured": bool(token), "reachable": reachable, "base_url": self.base_url,
                     "fetched_at": int(time.time()), "repos": items, "error": error}
            self._cache = (key, time.monotonic() + self.cache_ttl, deepcopy(value)) if token else None
            return value


if __name__ == "__main__":
    sys.exit(_fetch_main() if sys.argv[1:] == ["--_fetch"] else 2)
