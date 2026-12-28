"""Read-only Forgejo, Gitea and local Git summaries."""
from __future__ import annotations

from collections.abc import Mapping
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
PROVIDERS = ("auto", "forgejo", "gitea", "git")
DEFAULT_TOKEN_PATH = Path.home() / ".orbit-agy" / "forgejo.token"
MAX_RESPONSE_BYTES = 256 * 1024
DEFAULT_TIMEOUT = 5.0
DEFAULT_CACHE_TTL = 15.0

_LOOPBACK = ("127.0.0.1", "::1", "localhost")
# Only the three RFC 1918 prefixes, not every address marked non-global.
_PRIVATE = tuple(ipaddress.IPv4Network((bytes(prefix).ljust(4, b"\0"), bits))
                 for prefix, bits in (((10,), 8), ((172, 16), 12), ((192, 168), 16)))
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


_SCP_REMOTE = re.compile(r"(?:[^/\s]+@)?(\[[^\]]+\]|[^/:@\s]+):(.+)")


def sanitize_remote_url(url: str) -> str:
    """Keep the location, dropping userinfo, query strings and fragments."""
    if not url:
        return ""
    if not url.isprintable():
        return "[redacted]"
    url = url.strip()
    if "://" not in url and not url.startswith("//"):
        # Git also accepts [user@]host:path and ordinary filesystem paths.
        location = re.split(r"[?#]", url, maxsplit=1)[0]
        scp = _SCP_REMOTE.fullmatch(location)
        if scp:
            if scp[2].startswith(":"):  # Opaque remote helper arguments.
                return "[redacted]"
            return f"{scp[1]}:{scp[2]}"
        return location
    try:
        parts = urllib.parse.urlsplit(url)
        if not parts.hostname and parts.scheme != "file":
            return "[redacted]"
        authority = parts.netloc.rpartition("@")[2]
        if parts.port is not None and not 1 <= parts.port <= 65535:
            return "[redacted]"
        return urllib.parse.urlunsplit((parts.scheme, authority, parts.path, "", ""))
    except ValueError:
        return "[redacted]"


def _local_or_lan(url: str) -> bool:
    """Classify a sanitized location without DNS or other network access."""
    if not url or url == "[redacted]":
        return False
    if "://" in url or url.startswith("//"):
        host = urllib.parse.urlsplit(url).hostname
        if not host:
            return url.startswith("file://")
    else:
        scp = _SCP_REMOTE.fullmatch(url)
        if not scp:
            return True
        host = scp[1].strip("[]")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        host = host.lower().rstrip(".")
        return host == "localhost" or host.endswith((".local", ".lan", ".localhost"))
    return (address.is_loopback or address.is_link_local
            or any(address in network for network in _PRIVATE)
            or (address.version == 6 and address in ipaddress.IPv6Network("fc00::/7")))


def _git(root: Path, *args: str, optional: bool = False) -> str:
    # Do not inherit GIT_DIR, credentials or config overrides. Deny all
    # transports, including implicit lazy fetches in partial clones.
    env = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C",
           "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_OPTIONAL_LOCKS": "0",
           "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1"}
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "-c", "core.hooksPath=" + os.devnull, *args],
            shell=False, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
            timeout=DEFAULT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("Cannot inspect local Git repository.") from None
    if result.returncode:
        if optional:
            return ""
        raise RuntimeError("Git inspection failed.")
    return result.stdout.removesuffix("\n")


def _git_remotes(root: Path) -> list[dict]:
    remotes = []
    for name in _git(root, "remote").splitlines():
        # get-url applies local insteadOf and pushInsteadOf rewrites.
        fetch = sanitize_remote_url(_git(root, "remote", "get-url", "--", name))
        push = sanitize_remote_url(_git(root, "remote", "get-url", "--push", "--", name))
        remotes.append({"name": name, "fetch_url": fetch, "push_url": push,
                        "is_local_or_lan": _local_or_lan(fetch) and _local_or_lan(push)})
    return remotes


def _git_context(repo_root: Path | str) -> tuple[Path, dict, str]:
    root = Path(repo_root).resolve()
    if not root.is_dir() or _git(root, "rev-parse", "--show-toplevel", optional=True) != str(root):
        raise ValueError("Expected the top-level Git working directory.")
    local_ref = _git(root, "symbolic-ref", "--quiet", "HEAD", optional=True)
    branch = local_ref.removeprefix("refs/heads/")
    head = _git(root, "rev-parse", "--verify", "--quiet", "HEAD", optional=True)
    # Keep the configured destination even if its tracking ref has disappeared.
    upstream = _git(root, "for-each-ref", "--format=%(upstream)", local_ref) if branch and head else ""
    info = {"root": str(root), "branch": branch or None, "head_sha": head or None,
            "short_sha": head[:8] or None, "remotes": _git_remotes(root),
            "upstream": None, "ahead": 0, "behind": 0, "unpushed_commits": []}
    return root, info, upstream


def _compare_git_ref(root: Path, info: dict, ref: str) -> str | None:
    # Resolve the exact ref once so counts and preview use the same two commits.
    tip = _git(root, "show-ref", "--verify", "--hash", ref, optional=True) if ref else ""
    if not tip:
        return None
    info["upstream"] = ref.removeprefix("refs/remotes/").removeprefix("refs/heads/")
    head = info["head_sha"]
    if not head or tip == head:
        return tip
    counts = _git(root, "rev-list", "--left-right", "--count", f"{head}...{tip}", "--")
    info["ahead"], info["behind"] = map(int, counts.split())
    if info["ahead"]:
        log = _git(root, "log", "--no-show-signature", "--no-patch", "--no-color", "--no-notes",
                   "-z", "--format=%H%x09%s", "-n", "10", f"{tip}..{head}", "--")
        for record in log.removesuffix("\0").split("\0"):
            sha, _, subject = record.partition("\t")
            # Merge subjects can contain the original credential-bearing URL.
            subject = re.sub(r"\b(?:https?|ssh|git)://\S+", lambda m: sanitize_remote_url(m[0]),
                             subject, flags=re.IGNORECASE)
            info["unpushed_commits"].append({"sha": sha, "short_sha": sha[:8], "subject": subject})
    return tip


def inspect_git_remotes(repo_root: Path | str) -> dict:
    """Compare HEAD to its configured upstream using locally available refs."""
    root, info, upstream = _git_context(repo_root)
    _compare_git_ref(root, info, upstream)
    return info


def select_git_remote_summary(repo_root: Path | str, *, remote: str | None = None,
                              branch: str | None = None) -> dict:
    """Compare HEAD to a destination branch without changing the checkout.

    Prefer the tracked remote and branch, then origin or the first remote
    and the current branch. A missing tracking ref leaves remote_sha unset.
    """
    root, info, upstream = _git_context(repo_root)
    names = [item["name"] for item in info["remotes"]]
    if remote is not None and remote not in names:
        raise ValueError("Unknown Git remote.")
    if remote is None and names:
        tracked = [name for name in names if upstream.startswith(f"refs/remotes/{name}/")]
        remote = max(tracked, key=len) if tracked else ("origin" if "origin" in names else names[0])
    prefix = f"refs/remotes/{remote}/" if remote else ""
    if branch is None:
        branch = upstream[len(prefix):] if prefix and upstream.startswith(prefix) else info["branch"]
    if branch is not None:
        if not isinstance(branch, str) or not branch or branch.startswith("-") or "\0" in branch:
            raise ValueError("Invalid Git branch.")
        ref = f"refs/heads/{branch}"
        if _git(root, "check-ref-format", "--normalize", ref, optional=True) != ref:
            raise ValueError("Invalid Git branch.")
    ref = prefix + branch if prefix and branch else ""
    info.update(current_branch=info["branch"], remote=remote, branch=branch, remote_ref=ref or None)
    info["remote_sha"] = _compare_git_ref(root, info, ref)
    return info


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


def _validate_provider(provider: str) -> str:
    if provider not in PROVIDERS:
        raise ValueError("Expected auto, forgejo, gitea or git.")
    return provider


def load_config(settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    if settings is None:
        settings = {
            "forgejo_url": os.environ.get("ORBIT_FORGEJO_URL"),
            "forgejo_repos": os.environ.get("ORBIT_FORGEJO_REPOS"),
            "forgejo_provider": os.environ.get("ORBIT_FORGEJO_PROVIDER"),
            "forgejo_token_path": os.environ.get("ORBIT_FORGEJO_TOKEN_FILE"),
            "use_mullvad_exclude": os.environ.get("ORBIT_MULLVAD_EXCLUDE") == "1",
        }
    base = settings.get("forgejo_url") or DEFAULT_BASE_URL
    repos = settings.get("forgejo_repos") or ()
    if isinstance(repos, str):
        repos = (s.strip() for s in repos.split(",")) if repos.strip() else ()
    return {
        "base_url": validate_base_url(base) if base else "",
        "repos": _repos(repos) if repos else DEFAULT_REPOS,
        "provider": _validate_provider(settings.get("forgejo_provider") or "auto"),
        "token_path": Path(settings.get("forgejo_token_path") or DEFAULT_TOKEN_PATH),
        "use_mullvad_exclude": bool(base and settings.get("use_mullvad_exclude")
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
        "status": _text(run.get("status") or run.get("state") or run.get("conclusion")),
        "commit_sha": _text(run.get("commit_sha")) or _text(run.get("head_sha")),
    } for run in _rows(data)[:5] if type(run.get("id")) is int]


class ForgejoClient:
    def __init__(self, base_url=DEFAULT_BASE_URL, token_path=DEFAULT_TOKEN_PATH,
                 repos=DEFAULT_REPOS, timeout=DEFAULT_TIMEOUT, cache_ttl=DEFAULT_CACHE_TTL,
                 use_mullvad_exclude=None, provider: str = "auto"):
        self.provider = _validate_provider(provider)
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
        if self.provider == "git":
            return None, "Use local Git remote inspection for the git provider."
        if not self.base_url or not self.repos:
            return None, "Set ORBIT_FORGEJO_URL and ORBIT_FORGEJO_REPOS on the Orbit host."
        return _credential(self.token_path)

    def _version(self, token: str) -> str:
        version = _text(_object(self._get("version", token)).get("version"))
        if not version:
            raise _FetchError("Missing Forgejo version.")
        return version

    def _provider(self, version: str | None) -> str:
        if self.provider != "auto":
            return self.provider
        label = (version or "").lower()
        if "forgejo" in label or "gitea" not in label:
            return "forgejo"
        return "gitea"

    def status(self) -> dict[str, Any]:
        token, error = self._credentials()
        version = None
        if token:
            try:
                version = self._version(token)
            except _FetchError as exc:
                error = str(exc)
        return {"configured": bool(token), "reachable": bool(version), "base_url": self.base_url,
                "repos": list(self.repos), "version": version, "provider": self._provider(version),
                "error": error}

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
        if not isinstance(state, dict) or ("state" not in state and "status" not in state):
            raise _FetchError("Invalid Forgejo commit status.")
        result["ci_state"] = _text(state.get("state") or state.get("status")) or "unknown"
        result["checks"] = [{
            "context": _text(check.get("context")),
            "state": _text(check.get("state") or check.get("status")),
            "description": _text(check.get("description")),
        } for check in _rows(state.get("statuses") or [])]

    def _repo_summary(self, slug: str, token: str | None, error: str | None,
                      provider: str | None = None) -> dict[str, Any]:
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
        # Older Gitea servers expose tasks only. Actions is optional on both.
        endpoints = ("runs", "tasks") if (provider or self.provider) == "gitea" else ("tasks",)
        for endpoint in endpoints:
            try:
                result["runs"] = _runs(self._get(f"{root}/actions/{endpoint}?limit=5", token))
                break
            except _FetchError:
                continue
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
            version = None
            if token and self.provider == "auto":
                try:
                    version = self._version(token)
                except _FetchError:
                    pass  # Compatible APIs may not expose their version.
            provider = self._provider(version)
            items = [self._repo_summary(slug, token, None, provider) for slug in selected] if token else []
            reachable = any(item["error"] is None or item["default_branch"] for item in items)
            if items and not reachable:
                error = items[0]["error"]
            value = {"configured": bool(token), "reachable": reachable, "base_url": self.base_url,
                     "provider": provider, "fetched_at": int(time.time()), "repos": items, "error": error}
            self._cache = (key, time.monotonic() + self.cache_ttl, deepcopy(value)) if token else None
            return value


if __name__ == "__main__":
    sys.exit(_fetch_main() if sys.argv[1:] == ["--_fetch"] else 2)
