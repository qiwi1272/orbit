"""Read-only LAN status client. Only redacted data leaves the fetch helper or enters the cache."""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import http.client
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request


DEFAULT_VIEWER_URL = "http://127.0.0.1:8080"
MAX_RESPONSE_BYTES = 256 * 1024
DEFAULT_TIMEOUT = 5.0
DEFAULT_CACHE_TTL = 15.0

_STATUS_PATH = "/status.json"
_SECRET_KEY = re.compile(
    r"token|secret|password|private[_ -]?key|api[_ -]?key|authorization|cookie|mnemonic|seed",
    re.IGNORECASE,
)
_SECRET_TEXT = re.compile(
    r"AIza[0-9A-Za-z_-]{20,}|ghp_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}"
    r"|sk-[A-Za-z0-9_-]{20,}|(?:0[xX])?[0-9a-fA-F]{64,}"
)
_REDACTED = "[redacted]"


def sibling(name):
    module = sys.modules.get(name) or sys.modules.get(f"orbit_lib.{name}")
    if module is not None:
        sys.modules.setdefault(name, module)
        return module
    here = Path(__file__).resolve().parent
    for path in (here / f"{name}.py", here.parent / f"{name}.py"):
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


# Both services have the same loopback/RFC1918 origin policy. Only share the
# URL validator, never the authenticated Forgejo request machinery.
_validate_base_url = sibling("orbit_forgejo").validate_base_url


def validate_viewer_url(url: str) -> str:
    try:
        return _validate_base_url(url)
    except (TypeError, ValueError):
        raise ValueError("Expected a loopback or RFC1918 HTTP(S) viewer URL.") from None


def redact_value(value: Any) -> Any:
    """Scrub JSON without changing the caller's data, including secrets embedded in text."""
    def clean(node, depth):
        # Leave headroom for copying the cache and serializing the HTTP response.
        if depth > 100:
            raise ValueError("Viewer data is nested too deeply.")
        if isinstance(node, dict):
            result = {}
            for key, item in node.items():
                if isinstance(key, str) and _SECRET_KEY.search(key):
                    result[_SECRET_TEXT.sub(_REDACTED, key)] = _REDACTED
                else:
                    result[clean(key, depth + 1)] = clean(item, depth + 1)
            return result
        if isinstance(node, list):
            return [clean(item, depth + 1) for item in node]
        if isinstance(node, str):
            return _SECRET_TEXT.sub(_REDACTED, node)
        if isinstance(node, float) and not math.isfinite(node):
            raise ValueError("Invalid JSON number.")
        return node

    return clean(value, 0)


def _exclude_path(base_url: str) -> str | None:
    if urllib.parse.urlsplit(base_url).hostname in ("127.0.0.1", "::1", "localhost"):
        return None
    return shutil.which("mullvad-exclude")


def load_config(settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    if settings is None:
        settings = {"lan_viewer_url": os.environ.get("ORBIT_LAN_VIEWER_URL")}
    base_url = validate_viewer_url(settings.get("lan_viewer_url") or DEFAULT_VIEWER_URL)
    use_mullvad = settings.get("use_mullvad_exclude") is not False and bool(_exclude_path(base_url))
    return {"base_url": base_url, "use_mullvad_exclude": use_mullvad}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class _TooLarge(ValueError):
    pass


def _http_get(url: str, timeout: float) -> tuple[int, str]:
    # Recheck stdin in the isolated child. It can fetch only this one resource.
    if not isinstance(url, str) or not url.endswith(_STATUS_PATH):
        raise ValueError("Invalid viewer endpoint.")
    base = validate_viewer_url(url[:-len(_STATUS_PATH)])
    if url != base + _STATUS_PATH or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Invalid viewer request.")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    request = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with opener.open(request, timeout=timeout) as response:
            if response.length is not None and response.length > MAX_RESPONSE_BYTES:
                raise _TooLarge
            data = response.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                raise _TooLarge
            return response.status, data.decode("utf-8")
    except urllib.error.HTTPError as exc:
        # Do not forward error bodies, redirect locations or reason strings.
        with exc:
            return exc.code, ""


def _payload(body: str) -> dict:
    if len(body.encode("utf-8")) > MAX_RESPONSE_BYTES:
        raise _TooLarge
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("Invalid viewer payload.")
    sections = {key: data[key] for key in ("hosts", "venues", "sources") if key in data}
    if not sections or not all(isinstance(item, (dict, list)) for item in sections.values()):
        raise ValueError("Expected a viewer map or list.")
    if "sources" in sections:
        for meta in ("schema", "execution_enabled", "updated_at", "generated_at"):
            if meta in data and type(data[meta]) in (int, bool, str):
                sections[meta] = data[meta]
    return redact_value(sections)


def _fetch_main() -> int:
    try:
        request = json.loads(sys.stdin.buffer.read(65536))
        status, body = _http_get(request["url"], request["timeout"])
        # The helper's stdout is a private JSON pipe, but never print raw status data.
        safe = ""
        if status == 200:
            safe = json.dumps(_payload(body), ensure_ascii=False, separators=(",", ":"))
        print(json.dumps({"status": status, "body": safe}))
        return 0
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError,
            RecursionError, OverflowError):
        return 1


def _excluded_get(binary: str, url: str, timeout: float) -> tuple[int, str]:
    result = subprocess.run(
        [binary, sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--_fetch"],
        input=json.dumps({"url": url, "timeout": timeout}), text=True, encoding="utf-8",
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={}, shell=False, timeout=timeout + 2,
    )
    if result.returncode:
        raise OSError("LAN viewer helper failed.")
    response = json.loads(result.stdout)
    status, body = response["status"], response["body"]
    if type(status) is not int or not 100 <= status <= 599 or not isinstance(body, str):
        raise ValueError("Invalid viewer helper response.")
    return status, body


def _rows(collection: dict | list, *, host: bool) -> list[dict]:
    if isinstance(collection, dict):
        entries = collection.items()
    else:
        entries = ((None, item) for item in collection)

    rows = []
    for key, item in entries:
        if isinstance(item, str):
            item = {"state": item} if key is not None else {"name": item}
        if not isinstance(item, dict):
            continue
        details = dict(item)
        name = details.pop("name", None) or key or details.pop("host" if host else "venue", None)
        if not isinstance(name, str) or not name:
            continue
        state = details.pop("state", None) or details.pop("status", None)
        row = {"name": name, "state": state if isinstance(state, str) and state else "unknown"}
        if host:
            updated = details.pop("updated_at", None)
            row["updated_at"] = updated if type(updated) in (str, int) else None
        nested = details.pop("details", None)
        if isinstance(nested, dict):
            details.update(nested)
        row["details"] = details
        rows.append(row)
    return rows


class LanViewerClient:
    def __init__(self, base_url=DEFAULT_VIEWER_URL, timeout=DEFAULT_TIMEOUT,
                 cache_ttl=DEFAULT_CACHE_TTL, use_mullvad_exclude=None, *, separate_sources=False):
        self.base_url = validate_viewer_url(base_url)
        self.timeout = timeout
        self.cache_ttl = cache_ttl
        self._separate_sources = separate_sources
        self._exclude = _exclude_path(self.base_url) if use_mullvad_exclude is not False else None
        self._lock = threading.Lock()
        self._cache = None

    def _fetch(self) -> dict[str, Any]:
        url = self.base_url + _STATUS_PATH
        error = None
        hosts, venues = [], []
        sources = {}
        try:
            if self._exclude:
                status, body = _excluded_get(self._exclude, url, self.timeout)
            else:
                status, body = _http_get(url, self.timeout)
            if status == 200:
                data = _payload(body)
                hosts, venues = (_rows(data.get("hosts", []), host=True),
                                 _rows(data.get("venues", []), host=False))
                if "sources" in data:
                    # The merged hub needs the original source keys for local overrides.
                    if self._separate_sources:
                        sources = data["sources"]
                    else:
                        venues.extend(_rows(data["sources"], host=False))
                    if not hosts and ("schema" in data or "execution_enabled" in data):
                        updated = data.get("updated_at") if type(data.get("updated_at")) in (str, int) else (
                            data.get("generated_at") if type(data.get("generated_at")) in (str, int) else None
                        )
                        details = {k: data[k] for k in ("schema", "execution_enabled") if k in data}
                        hosts = [{
                            "name": "lan-status-viewer",
                            "state": "execution-enabled" if data.get("execution_enabled") is True else "read-only",
                            "updated_at": updated,
                            "details": details,
                        }]
            elif 300 <= status < 400:
                error = "LAN viewer redirect refused."
            else:
                error = "LAN viewer returned an HTTP error."
        except _TooLarge:
            error = "LAN viewer response exceeds the size limit."
        except (OSError, http.client.HTTPException, subprocess.SubprocessError):
            error = "LAN viewer is unreachable."
        except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
            error = "Invalid LAN viewer response."
        summary = {"configured": True, "reachable": error is None, "base_url": redact_value(self.base_url),
                   "fetched_at": int(time.time()), "hosts": hosts, "venues": venues, "error": error}
        if self._separate_sources:
            summary["sources"] = sources
        return summary

    def summary(self, *, force: bool = False) -> dict[str, Any]:
        # Coalesce simultaneous dashboard polls and cache only sanitized summaries.
        with self._lock:
            if not force and self._cache is not None:
                expires, summary = self._cache
                if time.monotonic() < expires:
                    return deepcopy(summary)
            summary = self._fetch()
            self._cache = (time.monotonic() + self.cache_ttl, deepcopy(summary))
            return summary


if __name__ == "__main__":
    sys.exit(_fetch_main() if sys.argv[1:] == ["--_fetch"] else 2)
