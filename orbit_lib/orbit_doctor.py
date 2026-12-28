"""Read-only health checks for the local Orbit workspace."""
from __future__ import annotations

from collections.abc import Mapping
import importlib.util
import sys
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from typing import Any
from urllib.parse import urlsplit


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


store = sibling("orbit_db")
harnesses = sibling("orbit_harnesses")
worktrees = sibling("orbit_worktrees")
forgejo = sibling("orbit_forgejo")
lan_viewer = sibling("orbit_lan_viewer")
shared = sibling("orbit_shared")

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_ROOT = REPO_ROOT / "web"
_ASSETS = ("index.html", "app.js", "app.css", "vendor/xterm.js",
           "vendor/xterm.css", "vendor/addon-fit.js")
_HTML_SINK = re.compile(
    r"""\b(?:innerHTML|outerHTML|insertAdjacentHTML|document\s*(?:\??\.\s*|\[\s*['"])write(?:ln)?)\b"""
)
# The SVG namespace in xmlns and createElementNS is an identifier, never a fetch.
_SVG_NAMESPACE = re.compile(
    r"""(?:\bxmlns\s*=|\bcreateElementNS\s*\()\s*(['"])http://www\.w3\.org/2000/svg\1"""
)
_EXTERNAL = re.compile(r"(?:https?|wss?)://|//[a-z0-9_.\[-]|@import\b", re.IGNORECASE)


def _db_integrity(db):
    try:
        integrity = [row[0] for row in db.execute("PRAGMA integrity_check")]
        foreign_keys = db.execute("PRAGMA foreign_keys").fetchone()[0]
        secure_delete = db.execute("PRAGMA secure_delete").fetchone()[0]
    except sqlite3.Error:
        return "fail", "Cannot check the database.", "Verify the SQLite file and its availability."
    if integrity != ["ok"]:
        return "fail", "SQLite integrity check failed.", "Verify the database against a known good backup."
    settings = {"foreign_keys": foreign_keys, "secure_delete": secure_delete}
    disabled = [name for name, value in settings.items() if value != 1]
    if disabled:
        return ("fail", "SQLite requires " + " and ".join(disabled) + " to be ON.",
                "Enable these settings on the connection.")
    return "ok", "SQLite integrity, foreign keys and secure deletion verified.", None


def _lstat(path: Path):
    # lstat alone on a leaf would still traverse a symlinked parent.
    for parent in reversed(path.parents):
        if not stat.S_ISDIR(os.lstat(parent).st_mode):
            raise NotADirectoryError
    return os.lstat(path)


def _private_mode(path, private_files):
    # Retain only file identities so the asset scan can refuse even hard links
    # to the database or Forgejo token before reading any bytes.
    info = _lstat(path)
    private_files.add((info.st_dev, info.st_ino))
    return info.st_mode


def _db_permissions(db_path, private_files):
    if db_path is None:
        return "ok", "Skipped database permissions without a file path.", None
    path = Path(db_path)
    fix = "Use a regular file with mode 0600 in a directory with mode 0700, without symlinks."
    try:
        mode = _private_mode(path, private_files)
        parent = os.lstat(path.parent).st_mode
    except FileNotFoundError:
        return "warn", "Database file missing.", "Verify the configured database path."
    except OSError:
        return "fail", "Cannot safely inspect the database path.", fix
    if not stat.S_ISREG(mode) or not stat.S_ISDIR(parent) or (mode | parent) & 0o077:
        return "fail", "Unsafe database file or directory permissions.", fix
    return "ok", "Database file and directory are private.", None


def _stale_sessions(db, active_session_ids):
    if active_session_ids is None:
        return "ok", "Skipped session comparison without live session IDs.", None
    active = set(active_session_ids)
    rows = db.execute("SELECT id FROM sessions WHERE state IN ('starting', 'running', 'waiting')")
    stale = sum(row[0] not in active for row in rows)
    if stale:
        message = "1 stale session." if stale == 1 else f"{stale} stale sessions."
        return "warn", message, "Review stale sessions and restart any that are still needed."
    return "ok", "All active session records match live sessions.", None


def _orphaned_worktrees(db):
    orphaned = skipped = 0
    for project in store.list_projects(db):
        sessions = store.list_sessions(db, project_id=project["id"])
        try:
            rows = worktrees.list_worktrees(project["root_path"], sessions=sessions)
            orphaned += sum(bool(row.get("orphaned")) for row in rows)
        except (OSError, RuntimeError, ValueError):
            skipped += 1
    if orphaned or skipped:
        message = "Found 1 orphaned worktree." if orphaned == 1 else f"Found {orphaned} orphaned worktrees."
        if skipped:
            message += " Could not inspect 1 project." if skipped == 1 else f" Could not inspect {skipped} projects."
        return ("warn", message, "Check project paths and preview pruning before removing clean orphans.")
    return "ok", "No orphaned worktrees found.", None


def _harnesses():
    available = harnesses.probe_harnesses()
    if not available.get("shell"):
        return "fail", "Shell unavailable.", "Make bash or sh executable and available on PATH."
    missing = [name for name in ("agy", "codex") if not available.get(name)]
    if missing:
        return "warn", "Could not find " + " or ".join(missing) + ".", "Install the missing CLIs or check PATH."
    return "ok", "agy, codex and shell are available.", None


def _shared_servers():
    if not harnesses.probe_harnesses().get("codex"):
        return "ok", "Codex not installed; shared server check skipped.", None
    state = shared.probe_codex_daemon()
    if state.get("running"):
        return "ok", "Codex shared background server is running.", None
    return (
        "warn",
        "Codex shared background server is not running.",
        "Run 'codex app-server daemon start' or start it from Orbit's Fleet panel for ~3x lower worker RAM.",
    )


def _forgejo_token(private_files):
    fix = "Use a regular Forgejo token file with mode 0600 and no symlinks."
    try:
        path = forgejo.load_config()["token_path"]
        mode = _private_mode(Path(path), private_files)
    except ValueError:
        return "fail", "Invalid Forgejo configuration.", "Check the Forgejo URL and repository names."
    except FileNotFoundError:
        return "warn", "Forgejo token file missing.", fix
    except OSError:
        return "fail", "Cannot safely inspect the Forgejo token path.", fix
    if not stat.S_ISREG(mode) or mode & 0o077:
        return "fail", "Unsafe Forgejo token file.", fix
    return "ok", "Forgejo token file is private.", None


def _lan_viewer_config():
    try:
        url = urlsplit(lan_viewer.load_config()["base_url"])
    except ValueError:
        return ("fail", "Invalid LAN viewer URL.",
                "Set ORBIT_LAN_VIEWER_URL to a loopback or private HTTP(S) URL.")
    # Only show the validated origin. A deployment subpath can contain private data.
    return "ok", f"LAN viewer configured at {url.scheme}://{url.netloc}.", None


def _web_assets(root, private_files):
    fix = "Restore Orbit's local web assets and vendored terminal bundles."
    try:
        missing = []
        for name in _ASSETS:
            try:
                if not stat.S_ISREG(_lstat(root / name).st_mode):
                    missing.append(name)
            except FileNotFoundError:
                missing.append(name)
        if missing:
            return "fail", "Missing or invalid " + ", ".join(missing) + ".", fix
        for path in root.iterdir():
            if path.suffix not in (".js", ".css", ".html"):
                continue
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) in private_files:
                return "fail", "Unsafe web asset.", fix
            # Do not follow links or block on special files during a scan.
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, encoding="utf-8") as asset:
                if not os.path.samestat(info, os.fstat(fd)):
                    return "fail", "Web asset changed during inspection.", "Retry after the update finishes."
                source = asset.read()
            if path.suffix == ".js" and _HTML_SINK.search(source):
                return ("fail", "HTML injection sink in JavaScript.",
                        "Build DOM nodes with createElement and textContent.")
            if _EXTERNAL.search(_SVG_NAMESPACE.sub("", source)):
                return ("fail", "External URL or @import in web assets.",
                        "Use only local scripts, styles and resources.")
    except (OSError, UnicodeError):
        return "fail", "Cannot safely read web assets.", fix
    return "ok", "Required web assets present and first-party sources passed inspection.", None


def _module_shadowing(repo_root):
    root = REPO_ROOT if repo_root is None else Path(repo_root)
    library = root / "orbit_lib"
    shadowed = sorted(
        path.name for path in root.glob("orbit_*.py")
        if path.is_file() and (library / path.name).is_file()
    )
    if shadowed:
        return ("fail", ", ".join(shadowed),
                "Remove stale copies from the installation root or re-extract Orbit into a clean directory.")
    return "ok", "No root modules shadow orbit_lib modules.", None


def _reachability(service):
    # Authentication belongs exclusively to the opt-in client. Never report
    # response fields or exception text, which could contain private values.
    try:
        if service == "Forgejo":
            result = forgejo.ForgejoClient(**forgejo.load_config()).status()
        else:
            result = lan_viewer.LanViewerClient(**lan_viewer.load_config()).summary(force=True)
        if result.get("reachable"):
            return "ok", f"{service} is reachable.", None
    except (OSError, ValueError, RuntimeError):
        pass
    return "warn", f"Could not reach {service}.", "Check the service configuration and network connection."


def run_doctor(db, *, db_path=None, web_root=None, active_session_ids=None,
               check_network: bool = False, repo_root=None) -> dict[str, Any]:
    """Inspect an existing connection and workspace without applying repairs."""
    checked_at = int(time.time())
    checks = []
    private_files = set()

    def check(name, category, probe, *args):
        try:
            status, message, remediation = probe(*args)
        except (sqlite3.Error, OSError, ValueError, RuntimeError):
            status, message = "fail", "Check could not complete."
            remediation = "Verify local configuration and access."
        checks.append({"id": name, "category": category, "status": status,
                       "message": message, "remediation": remediation})

    check("db_integrity", "database", _db_integrity, db)
    check("db_permissions", "database", _db_permissions, db_path, private_files)
    check("stale_sessions", "sessions", _stale_sessions, db, active_session_ids)
    check("orphaned_worktrees", "worktrees", _orphaned_worktrees, db)
    check("harnesses", "harnesses", _harnesses)
    check("shared_servers", "harnesses", _shared_servers)
    check("forgejo_token", "integrations", _forgejo_token, private_files)
    check("lan_viewer_config", "integrations", _lan_viewer_config)
    root = WEB_ROOT if web_root is None else Path(web_root)
    check("web_assets", "web", _web_assets, root, private_files)
    check("module_shadowing", "installation", _module_shadowing, repo_root)
    if check_network:
        check("forgejo_reachability", "integrations", _reachability, "Forgejo")
        check("lan_viewer_reachability", "integrations", _reachability, "LAN viewer")

    summary = {key: sum(row["status"] == key for row in checks) for key in ("ok", "warn", "fail")}
    summary["total"] = len(checks)
    return {"ok": summary["fail"] == 0, "checked_at": checked_at, "summary": summary, "checks": checks}


def format_doctor_report(report: Mapping[str, Any]) -> str:
    """Render the same diagnostics returned to the workspace."""
    summary = report["summary"]
    overall = "OK" if report["ok"] else "FAIL"
    lines = [f"Orbit doctor [{overall}]  {summary['total']} checks, {summary['ok']} OK, "
             f"{summary['warn']} WARN, {summary['fail']} FAIL"]
    for row in report["checks"]:
        lines.append(f"[{row['status'].upper()}] {row['id']}  {row['message']}")
        if row.get("remediation"):
            lines.append(f"  {row['remediation']}")
    return "\n".join(lines)
