"""Orbit fleet discovery and standalone read-only status hub."""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import errno
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import sys
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit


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


orbit_forgejo = sibling("orbit_forgejo")
orbit_lan_viewer = sibling("orbit_lan_viewer")
orbit_remotes = sibling("orbit_remotes")

SCHEMA_VERSION = 1
DEFAULT_HUB_HOST = "127.0.0.1"
DEFAULT_HUB_PORT = 8080
DEFAULT_DAEMON_ID_PATH = Path.home() / ".orbit-agy" / "daemon-id"
DEFAULT_TIMEOUT = 3.0
DEFAULT_CACHE_TTL = 5.0
MAX_RESPONSE_BYTES = 256 * 1024

_FEATURES = (
    "capabilities", "shared_servers", "fleet", "portable", "remotes", "search",
    "log", "timeline", "doctor", "batch", "worktrees", "forgejo", "lan_viewer",
    "settings", "git_remotes", "files", "cloud_batch",
)
_ID_PERMISSIONS = "Use a private 0700 directory and a regular 0600 daemon ID file."


@contextmanager
def _directory(path: Path, *, create=False):
    """Pin each directory as we descend, without traversing symlinks."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor or ".", flags)
    try:
        for part in path.parts:
            if part == path.anchor:
                continue
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _read_file(directory, name, limit, *, private=False):
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError("Regular file required.")
        if private and (stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid()):
            raise PermissionError(_ID_PERMISSIONS)
        if info.st_size > limit:
            raise ValueError("File exceeds size limit.")
        with open(fd, "rb", closefd=False) as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("File exceeds size limit.")
        return data
    finally:
        os.close(fd)


def _publish_id(directory: int, name: str) -> None:
    # Link a complete file without overwriting a concurrent creator's identity.
    temporary = ".daemon-id-" + secrets.token_hex(8)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            os.fchmod(fd, 0o600)
            stream.write(secrets.token_hex(16) + "\n")
            stream.flush()
            os.fsync(fd)
        try:
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory,
                    follow_symlinks=False)
        except FileExistsError:
            pass
    finally:
        os.unlink(temporary, dir_fd=directory)


def load_daemon_id(path: Path | str | None = None) -> str:
    """Read a stable identity, creating it only when the private file is absent."""
    target = DEFAULT_DAEMON_ID_PATH if path is None else Path(path)
    try:
        with _directory(target.parent, create=True) as directory:
            info = os.fstat(directory)
            if stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.geteuid():
                raise PermissionError(_ID_PERMISSIONS)
            try:
                data = _read_file(directory, target.name, 33, private=True)
            except FileNotFoundError:
                _publish_id(directory, target.name)
                data = _read_file(directory, target.name, 33, private=True)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENXIO):
            raise PermissionError(_ID_PERMISSIONS) from None
        raise
    if not re.fullmatch(rb"[0-9a-f]{32}\n?", data):
        raise ValueError("Invalid daemon ID.")
    return data[:32].decode("ascii")


def build_capabilities(
    *, daemon_id: str, version: str, bind_mode: str, auth_required: bool, role: str,
    harnesses: Mapping[str, str | None], active_sessions: int,
    shared_servers: Mapping[str, Any] | None = None, features: Sequence[str] | None = None,
) -> dict[str, Any]:
    return orbit_lan_viewer.redact_value({
        "schema": SCHEMA_VERSION, "daemon_id": daemon_id, "version": version,
        "bind_mode": bind_mode, "auth_required": auth_required, "role": role,
        "harnesses": dict(harnesses), "modes": ["pty", "structured"], "bundle_schema": 1,
        "active_sessions": active_sessions, "features": list(_FEATURES if features is None else features),
        "shared_servers": None if shared_servers is None else dict(shared_servers),
    })


def _http_get(url: str, timeout: float) -> tuple[int, str]:
    """One direct request. No proxy, cookie jar, authentication or redirect handler."""
    parts = urlsplit(url)
    client = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    connection = client(parts.hostname, parts.port, timeout=timeout)
    try:
        connection.request("GET", parts.path, headers={"Accept": "application/json"})
        with connection.getresponse() as response:
            if response.status != 200:
                return response.status, ""
            if response.length is not None and response.length > MAX_RESPONSE_BYTES:
                raise ValueError("Response exceeds size limit.")
            data = response.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES or response.length:
                raise ValueError("Invalid response size.")
            return response.status, data.decode("utf-8")
    finally:
        connection.close()


def _json_object(body: str) -> dict:
    if not isinstance(body, str) or len(body.encode("utf-8")) > MAX_RESPONSE_BYTES:
        raise ValueError("Invalid response size.")
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object.")
    return orbit_lan_viewer.redact_value(data)


def _daemon_row(profile: Mapping, health: Mapping, error: str | None = None) -> dict:
    """Keep only observer-visible fields, including on older daemons without IDs."""
    def text(value, default=None):
        return value if isinstance(value, str) else default

    def count(value, default=None):
        return value if type(value) is int and value >= 0 else default

    auth = health.get("auth_required")
    harnesses = health.get("harnesses")
    return orbit_lan_viewer.redact_value({
        "name": text(profile.get("name"), ""), "url": text(profile.get("url"), ""),
        "ssh_host": text(profile.get("ssh_host")), "notes": text(profile.get("notes"), ""),
        "reachable": error is None, "error": error, "daemon_id": text(health.get("daemon_id")),
        "version": text(health.get("version")), "bind_mode": text(health.get("bind_mode")),
        "auth_required": auth if isinstance(auth, bool) else None,
        "active_sessions": count(health.get("active_sessions"), 0),
        "harnesses": dict(harnesses) if isinstance(harnesses, Mapping) else {},
        "uptime_seconds": count(health.get("uptime_seconds")),
    })


def probe_daemon(
    profile: Mapping[str, Any], *, timeout: float = DEFAULT_TIMEOUT, fetcher=None,
) -> dict[str, Any]:
    """Probe public health only. Failed probes retain a row with zero sessions."""
    try:
        base = orbit_forgejo.validate_base_url(profile.get("url"))
        # Apply the bookmark credential restrictions to direct callers too.
        bookmark = orbit_remotes.validate_profile({
            "name": profile.get("name", "remote"), "url": base,
            "ssh_host": profile.get("ssh_host"), "notes": profile.get("notes", ""),
        })
    except (TypeError, ValueError):
        name = profile.get("name")
        if not isinstance(name, str) or not orbit_remotes.PROFILE_NAME_RE.fullmatch(name):
            name = ""
        return _daemon_row({"name": name}, {}, "Invalid remote profile or URL.")
    try:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError
        status, body = (fetcher or _http_get)(base + "/api/health", timeout)
        if status != 200:
            error = "Redirect refused." if 300 <= status < 400 else "Health request failed."
            return _daemon_row(bookmark, {}, error)
        return _daemon_row(bookmark, _json_object(body))
    except (OSError, http.client.HTTPException):
        return _daemon_row(bookmark, {}, "Daemon is unreachable.")
    except (TypeError, ValueError, OverflowError, RecursionError):
        return _daemon_row(bookmark, {}, "Invalid health response.")


def _empty_status() -> dict:
    return {"schema": SCHEMA_VERSION, "execution_enabled": False, "sources": {}}


def write_snapshot_atomic(
    snapshot_dir: Path | str, name: str, payload: Mapping[str, Any],
) -> Path:
    """Publish a redacted schema-1 source as <name>.json for load_snapshot_dir."""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name):
        raise ValueError("Invalid snapshot name.")
    if not isinstance(payload, Mapping):
        raise ValueError("Expected a snapshot object.")
    snapshot = dict(payload)
    schema = snapshot.setdefault("schema", SCHEMA_VERSION)
    if type(schema) is not int or schema != SCHEMA_VERSION:
        raise ValueError("Unsupported snapshot schema.")
    # Normalize JSON arrays (including Python tuples) before recursive redaction.
    clean = orbit_lan_viewer.redact_value(json.loads(json.dumps(snapshot, allow_nan=False)))
    data = json.dumps(clean, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_RESPONSE_BYTES:
        raise ValueError("Snapshot exceeds size limit.")

    target = Path(snapshot_dir) / (name + ".json")
    try:
        with _directory(target.parent, create=True) as directory:
            info = os.fstat(directory)
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise PermissionError("Use a snapshot directory writable only by its owner.")
            try:
                existing = os.lstat(target.name, dir_fd=directory)
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISREG(existing.st_mode):
                    raise PermissionError("Expected a regular snapshot target without symlinks.")

            # Pin both sides of the rename. Readers ignore the temporary filename.
            temporary = ".snapshot-" + secrets.token_hex(12)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as stream:
                    os.fchmod(fd, 0o600)
                    stream.write(data)
                    stream.flush()
                    os.fsync(fd)
                os.replace(temporary, target.name, src_dir_fd=directory, dst_dir_fd=directory)
            except BaseException:
                os.unlink(temporary, dir_fd=directory)
                raise
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise PermissionError("Expected a snapshot directory without symlinks.") from None
        raise
    return target


def load_snapshot_dir(snapshot_dir: Path | str) -> dict[str, Any]:
    status = _empty_status()
    try:
        with _directory(Path(snapshot_dir)) as directory:
            for name in sorted(os.listdir(directory)):
                if not name.endswith(".json"):
                    continue
                try:
                    raw = _read_file(directory, name, MAX_RESPONSE_BYTES)
                    stem = orbit_lan_viewer.redact_value(Path(name).stem)
                    status["sources"][stem] = _json_object(raw.decode("utf-8"))
                except (OSError, ValueError, OverflowError, RecursionError):
                    continue
    except OSError:
        pass
    return status


def _viewer_base(url):
    # Apply the same credential restrictions to subpaths as to daemon URLs.
    return orbit_remotes.validate_profile({"name": "viewer", "url": url})["url"]


def _viewer_status(lan_viewer_url, timeout, lan_fetcher, *, separate_sources):
    try:
        base = _viewer_base(lan_viewer_url)
        if lan_fetcher is None:
            client = orbit_lan_viewer.LanViewerClient(
                base, timeout=timeout, separate_sources=separate_sources)
            return client.summary()
        result = lan_fetcher(base + "/status.json", timeout)
        if isinstance(result, dict):
            return orbit_lan_viewer.redact_value(result)
        status, body = result
        if status == 200:
            return _json_object(body)
    except (OSError, http.client.HTTPException, TypeError, ValueError, OverflowError, RecursionError):
        pass
    return {"reachable": False, "error": "LAN viewer unavailable.", "hosts": [], "venues": []}


def _source_map(sources):
    """Keep map keys intact and index the viewer's list form by source name."""
    if isinstance(sources, dict):
        return sources
    result = {}
    if isinstance(sources, list):
        for item in sources:
            if isinstance(item, str):
                item = {"name": item}
            if isinstance(item, dict):
                name = item.get("name") or item.get("venue")
                if isinstance(name, str) and name:
                    result[name] = item
    return result


def _lan_status(snapshot_dir, lan_viewer_url, timeout, lan_fetcher):
    if lan_viewer_url is None:
        return load_snapshot_dir(snapshot_dir) if snapshot_dir is not None else None
    viewer = _viewer_status(lan_viewer_url, timeout, lan_fetcher,
                            separate_sources=snapshot_dir is not None)
    if snapshot_dir is None:
        return viewer

    # Reachability describes the viewer only. Always read current local files.
    local = load_snapshot_dir(snapshot_dir)
    return {
        "reachable": True, "error": None, "hosts": [], "venues": [], **viewer,
        **local, "sources": {**_source_map(viewer.get("sources")), **local["sources"]},
    }


def aggregate_fleet(
    profiles: Sequence[Mapping[str, Any]], *, lan_viewer_url: str | None = None,
    snapshot_dir: Path | str | None = None, local_health: Mapping[str, Any] | None = None,
    timeout: float = DEFAULT_TIMEOUT, fetcher=None, lan_fetcher=None,
) -> dict[str, Any]:
    """Poll in parallel and return rows in profile order, after any local daemon.

    Fetchers receive the full endpoint URL and timeout. The LAN fetcher may
    supply a summary directly or return the same (status, text) pair as health.
    """
    def probe(profile):
        return probe_daemon(profile, timeout=timeout, fetcher=fetcher)

    daemons = []
    if local_health is not None:
        daemons.append(_daemon_row({"name": "local"}, local_health))
    with ThreadPoolExecutor(max_workers=8) as pool:
        pending = pool.map(probe, profiles)
        lan_status = _lan_status(snapshot_dir, lan_viewer_url, timeout, lan_fetcher)
        daemons.extend(pending)
    return {
        "schema": SCHEMA_VERSION, "generated_at": int(time.time()), "daemons": daemons,
        "totals": {
            "daemons_total": len(daemons),
            "daemons_online": sum(row["reachable"] for row in daemons),
            "active_sessions": sum(row["active_sessions"] for row in daemons),
        },
        "lan_status": lan_status,
    }


_HUB_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Orbit · Fleet hub</title>
  <link rel="stylesheet" href="/hub.css">
  <script defer src="/hub.js"></script>
</head>
<body>
  <main>
    <header>
      <div><p class="brand">Orbit / Read-only</p><h1>Fleet hub</h1></div>
      <button type="button" id="refresh">Refresh</button>
    </header>
    <p id="updated" role="status">Loading fleet…</p>
    <dl>
      <div><dt>Daemons online</dt><dd id="online">—</dd></div>
      <div><dt>Active sessions</dt><dd id="active">—</dd></div>
      <div><dt>LAN sources</dt><dd id="count">—</dd></div>
    </dl>
    <section id="queue" hidden>
      <h2>Action queue</h2>
      <div id="queue-filters" role="group" aria-label="Filter by status"></div>
      <div id="queue-items" class="grid"></div>
      <p id="queue-empty" hidden>No actions match this filter.</p>
    </section>
    <section id="telemetry" hidden>
      <h2>Telemetry</h2>
      <div id="metrics"></div>
    </section>
    <section><h2>Daemons</h2><div id="daemons" class="grid"></div></section>
    <section><h2>LAN status</h2><div id="sources" class="grid"></div></section>
  </main>
</body>
</html>
"""

_HUB_CSS = """
:root { color-scheme: dark; --line: #2b3949; --muted: #a4b5c8; --mint: #69e5c1; }
* { box-sizing: border-box; }
body { margin: 0; background: #0b1017; color: #edf4fc; font: 1rem/1.5 system-ui, sans-serif; }
main { width: min(92%, 68rem); margin: 0 auto; padding: 3rem 0; }
header, .row { display: flex; align-items: center; justify-content: space-between; gap: 1rem; }
h1, h2, h3, h4, p, dd { margin: 0; }
h1 { font-size: 2rem; letter-spacing: -.04em; }
h2 { margin: 2rem 0 .75rem; font-size: 1.15rem; }
h3 { font-size: 1rem; }
p, dt { color: var(--muted); font-size: .9rem; }
.brand { color: var(--mint); font: 600 .78rem monospace; text-transform: uppercase; letter-spacing: .14em; }
button { border: 0; border-radius: .55rem; padding: .7rem 1.1rem; background: var(--mint);
         color: #092f2b; font: 600 .9rem system-ui; cursor: pointer; }
button:hover { background: #abffe6; }
button:disabled { opacity: .6; cursor: wait; }
dl, article { background: #121c27; border: 1px solid var(--line); border-radius: .85rem; }
dl { display: grid; grid-template-columns: repeat(3, 1fr); margin: 1.5rem 0; }
dl div { padding: 1.25rem; }
dl div + div { border-left: 1px solid var(--line); }
dd { font-size: 1.8rem; font-weight: 600; font-variant-numeric: tabular-nums; }
.grid { display: grid; gap: .85rem; grid-template-columns: repeat(auto-fit, minmax(min(19rem, 100%), 1fr)); }
article { padding: 1.1rem; overflow-wrap: anywhere; min-width: 0; }
article p { margin-top: .45rem; }
.badge { border-radius: .5rem; padding: .18rem .55rem; font-size: .8rem; background: #243246; }
.online { background: #143833; color: var(--mint); }
.offline { background: #442831; color: #ffb5b3; }
.waiting { background: #40321f; color: #ffd38a; }
.progress { background: #203a58; color: #a3d4ff; }
#queue-filters { display: flex; flex-wrap: wrap; gap: .45rem; margin-bottom: .85rem; }
#queue-filters button { padding: .4rem .85rem; border-radius: 2rem; }
#queue-filters button[aria-pressed="false"] { background: #192635; color: #c4d4e7; }
#queue-filters button[aria-pressed="false"]:hover { background: #2b4057; }
#queue-items .badge { flex: none; }
#queue-items .meta { font-size: .8rem; font-variant-numeric: tabular-nums; }
#metrics h3 { margin: 1rem 0 .5rem; overflow-wrap: anywhere; }
#metrics > p { margin-bottom: .5rem; overflow-wrap: anywhere; }
.metrics { grid-template-columns: repeat(auto-fit, minmax(min(14rem, 100%), 1fr)); }
.metrics article { padding: .9rem 1rem; }
.metrics h4 { font-size: .9rem; font-weight: 500; }
.reading { font-variant-numeric: tabular-nums; }
.reading strong { font-size: 1.4rem; color: #edf4fc; }
@media (max-width: 32rem) {
  dl div { padding: .75rem; }
  dd { font-size: 1.3rem; }
  dt { font-size: .8rem; min-height: 2.5rem; }
}
"""

_HUB_JS = """
const byId = id => document.getElementById(id);
const refresh = byId("refresh");

function node(tag, text, style) {
  const element = document.createElement(tag);
  element.textContent = text;
  if (style) element.className = style;
  return element;
}

function card(name, label, tone = "", heading = "h3") {
  const panel = node("article", "");
  const row = node("div", "", "row");
  row.append(node(heading, name));
  if (label) row.append(node("span", label, "badge " + tone));
  panel.append(row);
  return panel;
}

function showFleet(fleet) {
  const list = byId("daemons");
  list.replaceChildren();
  const totals = fleet?.totals;
  byId("online").textContent = fleet ? totals.daemons_online + " / " + totals.daemons_total : "—";
  byId("active").textContent = fleet ? totals.active_sessions : "—";
  if (!fleet || !fleet.daemons.length) {
    list.append(node("p", fleet ? "No remote profiles configured." : "Check the remotes file."));
    return;
  }
  for (const daemon of fleet.daemons) {
    const online = daemon.reachable;
    const panel = card(daemon.name, online ? "Online" : "Offline", online ? "online" : "offline");
    panel.append(node("p", daemon.url));
    if (online) {
      const info = [daemon.version, daemon.bind_mode, daemon.active_sessions + " active sessions"];
      panel.append(node("p", info.filter(Boolean).join(" · ")));
      const tools = Object.keys(daemon.harnesses).filter(key => daemon.harnesses[key]);
      if (tools.length) panel.append(node("p", tools.join(" · ")));
    } else {
      panel.append(node("p", daemon.error));
    }
    list.append(panel);
  }
}

function scalar(value) {
  return typeof value === "string" || typeof value === "number" ? String(value) : "";
}

function appendUpdated(panel, source) {
  const updated = scalar(source.updated_at) || scalar(source.updated_utc);
  if (updated) panel.append(node("p", "Updated " + updated));
}

const queueStates = new Map([
  ["READY_FOR_YOU", ["Ready", "online"]],
  ["IN_PROGRESS", ["In progress", "progress"]],
  ["WAITING_EXTERNAL", ["Waiting", "waiting"]],
  ["HOLD", ["On hold", "waiting"]],
  ["DONE", ["Done", ""]]
]);
let queueFilter = "All";

function filterQueue(filter) {
  queueFilter = filter;
  for (const button of byId("queue-filters").children) {
    button.setAttribute("aria-pressed", String(button.textContent === filter));
  }
  let visible = 0;
  for (const panel of byId("queue-items").children) {
    panel.hidden = filter !== "All" && panel.dataset.filter !== filter;
    if (!panel.hidden) visible++;
  }
  byId("queue-empty").hidden = visible > 0;
}

for (const label of ["All", "Ready", "In progress", "Waiting", "Done"]) {
  const button = node("button", label);
  button.type = "button";
  button.addEventListener("click", () => filterQueue(label));
  byId("queue-filters").append(button);
}

function appendQueue(name, items) {
  byId("queue").hidden = false;
  for (const item of items) {
    const state = queueStates.get(item?.status);
    if (!state) continue;
    const [label, tone] = state;
    const id = scalar(item.id);
    const title = scalar(item.title);
    if (!title && !id) continue;
    const panel = card(title || id, label, tone);
    panel.dataset.filter = item.status === "HOLD" ? "Waiting" : label;
    const note = scalar(item.note) || scalar(item.summary);
    if (note) panel.append(node("p", note));
    const owner = scalar(item.owner) || scalar(item.source) || name;
    panel.append(node("p", [title && id, owner].filter(Boolean).join(" · "), "meta"));
    byId("queue-items").append(panel);
  }
}

function metricTone(value) {
  const tone = value.toLowerCase();
  if (["ok", "good", "healthy", "success"].includes(tone)) return "online";
  if (["warn", "warning"].includes(tone)) return "waiting";
  if (["error", "bad", "critical", "danger", "over"].includes(tone)) return "offline";
  return "";
}

function appendTelemetry(name, source) {
  const grid = node("div", "", "grid metrics");
  for (const metric of source.metrics) {
    const label = scalar(metric?.label);
    if (!label) continue;
    const status = scalar(metric.status);
    const tone = scalar(metric.tone);
    const panel = card(label, status || tone, metricTone(tone || status), "h4");
    const reading = node("p", "", "reading");
    reading.append(node("strong", scalar(metric.value) || "—"));
    const limit = scalar(metric.limit);
    const unit = scalar(metric.unit);
    if (limit) reading.append(node("span", " / " + limit));
    if (unit) reading.append(node("span", " " + unit));
    panel.append(reading);
    for (const note of new Set([scalar(metric.note), scalar(metric.detail)])) {
      if (note) panel.append(node("p", note));
    }
    grid.append(panel);
  }
  if (!grid.childElementCount) return;
  const metrics = byId("metrics");
  metrics.append(node("h3", scalar(source.title) || name));
  const summary = scalar(source.summary);
  if (summary) metrics.append(node("p", summary));
  appendUpdated(metrics, source);
  metrics.append(grid);
}

function appendSourceDetails(name, source) {
  if (!source || (source.schema !== undefined && source.schema !== 1)) return "";
  if (source.kind === "operator_queue" && Array.isArray(source.items)) {
    appendQueue(name, source.items);
    return "Action queue";
  }
  if (source.kind === "telemetry" && Array.isArray(source.metrics)) {
    appendTelemetry(name, source);
    return "Telemetry";
  }
  return "";
}

function showStatus(status) {
  const list = byId("sources");
  list.replaceChildren();
  byId("queue").hidden = true;
  byId("queue-items").replaceChildren();
  byId("metrics").replaceChildren();
  const failed = !status || status.reachable === false;
  if (status) {
    const supported = status.schema === undefined || status.schema === 1;
    const groups = failed ? ["sources"] : ["sources", "hosts", "venues"];
    for (const group of groups) {
      for (const [key, source] of Object.entries(status[group] || {})) {
        if (source == null) continue;
        const name = group === "sources" ? key : source.name;
        // Viewer-only mode folds upstream sources into venue details.
        const data = group === "sources" ? source : group === "venues" ? source.details : null;
        const kind = supported && appendSourceDetails(name, data);
        let state = typeof source === "string" ? source : scalar(source.state) || scalar(source.status);
        if (kind && (!state || state === "unknown")) state = kind;
        const panel = card(name, state || "Unknown");
        appendUpdated(panel, source);
        list.append(panel);
      }
    }
  }
  filterQueue(queueFilter);
  byId("telemetry").hidden = !byId("metrics").childElementCount;
  const count = list.childElementCount;
  byId("count").textContent = failed && !count ? "—" : count;
  if (status?.reachable === false) {
    list.append(node("p", "LAN viewer offline. Host and venue status unavailable."));
  } else if (!count) {
    list.append(node("p", failed ? "LAN status unavailable." : "No LAN sources reported."));
  }
}

async function read(path) {
  try {
    const response = await fetch(path, {cache: "no-store", credentials: "omit"});
    return response.ok ? await response.json() : null;
  } catch {
    return null;
  }
}

async function update(force = false) {
  if (refresh.disabled) return;
  refresh.disabled = true;
  byId("updated").textContent = "Refreshing…";
  try {
    const fleet = await read(force ? "/fleet.json?refresh=1" : "/fleet.json");
    showFleet(fleet);
    showStatus(await read("/status.json"));
    const stamp = fleet ? "Fleet as of " + new Date(fleet.generated_at * 1000).toLocaleTimeString()
                        : "Fleet unavailable";
    byId("updated").textContent = stamp + " · Refreshes every 10 seconds";
  } finally {
    refresh.disabled = false;
  }
}

refresh.addEventListener("click", () => update(true));
update();
setInterval(update, 10000);
"""

_ASSETS = {
    "/": ("text/html", _HUB_HTML.encode()),
    "/hub.css": ("text/css", _HUB_CSS.encode()),
    "/hub.js": ("text/javascript", _HUB_JS.encode()),
}


class _HubHandler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, *args):
        # Request targets and headers are untrusted and may contain secrets.
        pass

    def _send(self, status, body, media="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", media + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", "default-src 'self'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cache-Control", "no-store")
        if status == 405:
            self.send_header("Allow", "GET")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        self._send(code, b'{"error":"Request rejected."}')

    def parse_request(self):
        if not super().parse_request():
            return False
        # Reject even extension methods before the stdlib's default 501 dispatch.
        if self.command != "GET":
            self.send_error(405)
            return False
        return True

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path in _ASSETS:
            media, body = _ASSETS[path]
            self._send(200, body, media)
            return
        if path == "/healthz":
            data = {"ok": True, "service": "orbit-hub", "schema": SCHEMA_VERSION,
                    "uptime_seconds": int(time.monotonic() - self.server.started)}
        elif path == "/status.json":
            data = self.server.status()
        elif path == "/fleet.json":
            try:
                refresh = parse_qs(query).get("refresh") == ["1"]
                data = self.server.fleet(refresh)
            except (OSError, ValueError):
                self._send(503, b'{"error":"Cannot load fleet configuration."}')
                return
        else:
            self.send_error(404)
            return
        self._send(200, json.dumps(data, separators=(",", ":")).encode())


class _HubServer(ThreadingHTTPServer):
    def __init__(self, address, remotes_path, lan_viewer_url, snapshot_dir, cache_ttl, timeout):
        self.remotes_path = remotes_path
        self.snapshot_dir = snapshot_dir
        self.cache_ttl = cache_ttl
        self.probe_timeout = timeout
        self.viewer = None
        if lan_viewer_url is not None:
            self.viewer = orbit_lan_viewer.LanViewerClient(
                _viewer_base(lan_viewer_url), timeout=timeout, cache_ttl=cache_ttl,
                separate_sources=snapshot_dir is not None)
        self._lock = threading.Lock()
        self._cached = None
        self._expires = 0
        self.started = time.monotonic()
        super().__init__(address, _HubHandler)

    def _lan_options(self, force):
        return {
            "snapshot_dir": self.snapshot_dir, "timeout": self.probe_timeout,
            "lan_viewer_url": self.viewer.base_url if self.viewer else None,
            "lan_fetcher": lambda url, timeout: self.viewer.summary(force=force),
        }

    def status(self, *, force=False):
        return _lan_status(**self._lan_options(force)) or _empty_status()

    def fleet(self, refresh):
        # Coalesce simultaneous dashboard requests. The viewer has its own lock
        # so standalone status reads never wait on the daemon poll.
        with self._lock:
            if not refresh and self._cached is not None and time.monotonic() < self._expires:
                return self._cached
            profiles = orbit_remotes.load_profiles(self.remotes_path)
            self._cached = aggregate_fleet(profiles, **self._lan_options(refresh))
            self._expires = time.monotonic() + self.cache_ttl
            return self._cached


def create_hub_server(
    host: str = DEFAULT_HUB_HOST, port: int = DEFAULT_HUB_PORT, *,
    remotes_path: Path | str | None = None, lan_viewer_url: str | None = None,
    snapshot_dir: Path | str | None = None, cache_ttl: float = DEFAULT_CACHE_TTL,
    timeout: float = DEFAULT_TIMEOUT,
):
    if not math.isfinite(cache_ttl) or cache_ttl < 0:
        raise ValueError("Expected a nonnegative cache TTL.")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Expected a positive timeout.")
    return _HubServer((host, port), remotes_path, lan_viewer_url, snapshot_dir, cache_ttl, timeout)


def _publish_snapshot(directory: str, name: str, input_file: Path | None) -> None:
    if input_file is None:
        raw = sys.stdin.buffer.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("Snapshot input exceeds size limit.")
    else:
        with _directory(input_file.parent) as parent:
            raw = _read_file(parent, input_file.name, MAX_RESPONSE_BYTES)
    target = write_snapshot_atomic(directory, name, json.loads(raw.decode("utf-8")))
    result = {"ok": True, "name": name, "path": str(target), "bytes": target.stat().st_size}
    print(json.dumps(orbit_lan_viewer.redact_value(result), separators=(",", ":")))


def main():
    parser = argparse.ArgumentParser(
        description="Serve the read-only Orbit fleet dashboard or publish a local snapshot.")
    parser.add_argument("--host", default=DEFAULT_HUB_HOST, help="bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_HUB_PORT, help="listen port (default 8080)")
    parser.add_argument("--remotes", type=Path, help="private remotes JSON file")
    parser.add_argument("--lan-viewer-url", help="loopback or private LAN viewer base URL")
    parser.add_argument("--snapshot-dir", type=Path, help="local snapshots override matching viewer sources")
    parser.add_argument("--cache-ttl", type=float, default=DEFAULT_CACHE_TTL, help="cache lifetime in seconds")
    parser.add_argument("--publish-snapshot", nargs=2, metavar=("DIR", "NAME"),
                        help="publish a redacted JSON snapshot and exit")
    parser.add_argument("--input", type=Path, metavar="FILE",
                        help="snapshot JSON object (default stdin, max 256 KiB)")
    args = parser.parse_args()
    if args.publish_snapshot:
        directory, name = args.publish_snapshot
        try:
            _publish_snapshot(directory, name, args.input)
        except (OSError, ValueError, OverflowError, RecursionError):
            parser.error("Cannot publish snapshot. Check the directory, source name and JSON object (max 256 KiB).")
        return
    if args.input is not None:
        parser.error("--input requires --publish-snapshot.")
    try:
        server = create_hub_server(
            args.host, args.port, remotes_path=args.remotes, lan_viewer_url=args.lan_viewer_url,
            snapshot_dir=args.snapshot_dir, cache_ttl=args.cache_ttl,
        )
    except (OSError, OverflowError, ValueError):
        parser.error("Check the bind address, port, LAN viewer URL and cache TTL.")
    with server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
