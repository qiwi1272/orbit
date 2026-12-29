"""SQLite storage and CRUD helpers for Orbit. Python 3.9+ stdlib only."""
from __future__ import annotations

from contextlib import closing, contextmanager
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Iterator

HARNESSES: tuple[str, ...] = ("agy", "codex", "shell")
SESSION_ROLES: tuple[str, ...] = ("standalone", "coordinator", "worker")
SESSION_MODES: tuple[str, ...] = ("pty", "structured")
SESSION_STATES: tuple[str, ...] = ("starting", "running", "idle", "waiting", "exited", "error")
GROUP_STATUSES: tuple[str, ...] = ("active", "paused", "completed", "archived")
EVENT_KINDS: tuple[str, ...] = ("info", "dispatch", "handoff", "summary", "board", "state", "error")

EXTERNAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_NAME_LEN = 120
MAX_TITLE_LEN = 160
MAX_NOTES_LEN = 16384
MAX_SUMMARY_LEN = 8192
MAX_PATH_LEN = 1024

_UNSET: Any = object()


def _clean_text(
    value: Any,
    max_len: int,
    field: str,
    *,
    allow_empty: bool = False,
    multiline: bool = False,
) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string.")
    if "\x00" in value:
        raise ValueError(f"{field} must not contain NUL bytes.")
    for ch in value:
        if multiline and ch in ("\n", "\t"):
            continue
        if not ch.isprintable():
            raise ValueError(f"{field} contains unsupported control characters.")
    cleaned = value.strip()
    if len(cleaned) > max_len:
        raise ValueError(f"{field} exceeds maximum length of {max_len}.")
    if not allow_empty and not cleaned:
        raise ValueError(f"{field} must not be empty.")
    return cleaned


def _validate_abs_path(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string path.")
    if not value or len(value) > MAX_PATH_LEN or "\x00" in value or not value.isprintable():
        raise ValueError(f"{field} is not a valid path.")
    if not os.path.isabs(value):
        raise ValueError(f"{field} must be an absolute path.")
    stripped = value.rstrip("/")
    return stripped if stripped else "/"


def _validate_choice(value: Any, allowed: tuple[str, ...], field: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"Invalid {field}: expected one of {', '.join(allowed)}.")
    return value


def _validate_external_id(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not EXTERNAL_ID_RE.fullmatch(value):
        raise ValueError("Invalid external_id format.")
    return value


def _validate_int_id(value: Any, field: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{field} must be a positive integer.")
    return value


def _validate_bool(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{field} must be a boolean.")
    return value


def _timestamp(value: int | None) -> int:
    if value is None:
        return int(time.time())
    if type(value) is not int or value < 0:
        raise ValueError("Timestamp must be a non-negative integer.")
    return value


def _row_dict(row: sqlite3.Row | None, *, bool_fields: tuple[str, ...] = ()) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    for key in bool_fields:
        if key in data and data[key] is not None:
            data[key] = bool(data[key])
    return data


def _require_project(db: sqlite3.Connection, project_id: int) -> sqlite3.Row:
    row = db.execute("SELECT id, root_path FROM projects WHERE id=?", (project_id,)).fetchone()
    if row is None:
        raise LookupError(f"Project {project_id} not found.")
    return row


def _require_group(db: sqlite3.Connection, group_id: int) -> sqlite3.Row:
    row = db.execute("SELECT id, project_id FROM chat_groups WHERE id=?", (group_id,)).fetchone()
    if row is None:
        raise LookupError(f"Chat group {group_id} not found.")
    return row


def _require_session(db: sqlite3.Connection, session_id: int) -> sqlite3.Row:
    row = db.execute("SELECT id, project_id FROM sessions WHERE id=?", (session_id,)).fetchone()
    if row is None:
        raise LookupError(f"Session {session_id} not found.")
    return row


def _require_account(db: sqlite3.Connection, account_id: int) -> None:
    row = db.execute("SELECT id FROM accounts WHERE id=?", (account_id,)).fetchone()
    if row is None:
        raise LookupError(f"Account {account_id} not found.")


def account_file() -> Path:
    return Path.home() / ".orbit-agy" / "accounts.sqlite3"


@contextmanager
def open_directory(file: Path | str) -> Iterator[sqlite3.Connection]:
    path = Path(file)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA secure_delete=ON")
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS accounts("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT, "
                "email TEXT COLLATE NOCASE, kind TEXT, UNIQUE(email,kind))"
            )
            db.execute("CREATE TABLE IF NOT EXISTS preferences(name TEXT PRIMARY KEY,value TEXT)")
            db.execute(
                """CREATE TABLE IF NOT EXISTS conversations(
                    account INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                    conversation_id TEXT NOT NULL, title TEXT NOT NULL, project_dir TEXT,
                    updated_at INTEGER NOT NULL, PRIMARY KEY(account,conversation_id))"""
            )
            existing = {row[1] for row in db.execute("PRAGMA table_info(accounts)")}
            for name, typ in (
                ("plan_end", "TEXT"),
                ("session_end", "INTEGER"),
                ("manual_reset", "INTEGER"),
                ("last_seen", "INTEGER"),
                ("tier", "TEXT"),
                ("quota_json", "TEXT"),
                ("event", "TEXT"),
                ("product", "TEXT"),
                ("source", "TEXT"),
                ("quota_at", "INTEGER"),
                ("quota_source", "TEXT"),
                ("chrome_profile", "TEXT"),
                ("program", "TEXT"),
                ("in_terminal", "INTEGER"),
                ("plan_renew", "TEXT"),
            ):
                if name not in existing:
                    db.execute(f"ALTER TABLE accounts ADD COLUMN {name} {typ}")
            if "quota_at" not in existing:
                db.execute(
                    "UPDATE accounts SET quota_at=last_seen, quota_source='agy status line' "
                    "WHERE quota_json IS NOT NULL AND quota_json!='[]'"
                )

            db.execute(
                """CREATE TABLE IF NOT EXISTS projects(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    root_path TEXT NOT NULL,
                    default_harness TEXT NOT NULL DEFAULT 'agy',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    archived INTEGER NOT NULL DEFAULT 0
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS chat_groups(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    coordinator_session_id INTEGER REFERENCES sessions(id) ON DELETE SET NULL,
                    use_worktrees INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at INTEGER NOT NULL
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS sessions(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    group_id INTEGER REFERENCES chat_groups(id) ON DELETE SET NULL,
                    role TEXT NOT NULL DEFAULT 'standalone',
                    harness TEXT NOT NULL DEFAULT 'agy',
                    mode TEXT NOT NULL DEFAULT 'pty',
                    external_id TEXT,
                    account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
                    title TEXT NOT NULL DEFAULT '',
                    cwd TEXT NOT NULL,
                    worktree_path TEXT,
                    state TEXT NOT NULL DEFAULT 'starting',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS group_events(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id INTEGER NOT NULL REFERENCES chat_groups(id) ON DELETE CASCADE,
                    session_id INTEGER REFERENCES sessions(id) ON DELETE SET NULL,
                    kind TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                )"""
            )
            db.execute("CREATE INDEX IF NOT EXISTS idx_chat_groups_project ON chat_groups(project_id, id)")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project_id, updated_at DESC, id DESC)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS idx_sessions_group ON sessions(group_id, id)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_group_events_group ON group_events(group_id, id)")
        yield db


# --- Accounts (read-only metadata) ---

def list_accounts(db: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = db.execute(
        """SELECT id, label, email, kind, tier, plan_end, plan_renew, event, product,
                  source, session_end, last_seen, quota_at, quota_source, quota_json,
                  chrome_profile
           FROM accounts
           ORDER BY id ASC"""
    ).fetchall()
    return [dict(row) for row in rows]


# --- Projects ---

def create_project(
    db: sqlite3.Connection,
    name: str,
    root_path: str,
    *,
    default_harness: str = "agy",
    notes: str = "",
    created_at: int | None = None,
) -> dict[str, Any]:
    clean_name = _clean_text(name, MAX_NAME_LEN, "name")
    clean_root = _validate_abs_path(root_path, "root_path")
    clean_harness = _validate_choice(default_harness, HARNESSES, "default_harness")
    clean_notes = _clean_text(notes, MAX_NOTES_LEN, "notes", allow_empty=True, multiline=True)
    ts = _timestamp(created_at)
    with db:
        cur = db.execute(
            """INSERT INTO projects(name, root_path, default_harness, notes, created_at, archived)
               VALUES(?,?,?,?,?,0)""",
            (clean_name, clean_root, clean_harness, clean_notes, ts),
        )
        project_id = int(cur.lastrowid)
    result = get_project(db, project_id)
    assert result is not None
    return result


def get_project(db: sqlite3.Connection, project_id: int) -> dict[str, Any] | None:
    pid = _validate_int_id(project_id, "project_id")
    row = db.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
    return _row_dict(row, bool_fields=("archived",))


def list_projects(db: sqlite3.Connection, *, include_archived: bool = False) -> list[dict[str, Any]]:
    flag = _validate_bool(include_archived, "include_archived")
    if flag:
        rows = db.execute("SELECT * FROM projects ORDER BY archived ASC, id ASC").fetchall()
    else:
        rows = db.execute("SELECT * FROM projects WHERE archived=0 ORDER BY id ASC").fetchall()
    return [_row_dict(row, bool_fields=("archived",)) for row in rows]  # type: ignore[misc]


def update_project(
    db: sqlite3.Connection,
    project_id: int,
    *,
    name: Any = _UNSET,
    root_path: Any = _UNSET,
    default_harness: Any = _UNSET,
    notes: Any = _UNSET,
    archived: Any = _UNSET,
) -> dict[str, Any]:
    pid = _validate_int_id(project_id, "project_id")
    _require_project(db, pid)
    sets: list[str] = []
    params: list[Any] = []
    if name is not _UNSET:
        sets.append("name=?")
        params.append(_clean_text(name, MAX_NAME_LEN, "name"))
    if root_path is not _UNSET:
        sets.append("root_path=?")
        params.append(_validate_abs_path(root_path, "root_path"))
    if default_harness is not _UNSET:
        sets.append("default_harness=?")
        params.append(_validate_choice(default_harness, HARNESSES, "default_harness"))
    if notes is not _UNSET:
        sets.append("notes=?")
        params.append(_clean_text(notes, MAX_NOTES_LEN, "notes", allow_empty=True, multiline=True))
    if archived is not _UNSET:
        sets.append("archived=?")
        params.append(1 if _validate_bool(archived, "archived") else 0)
    if sets:
        params.append(pid)
        with db:
            db.execute(f"UPDATE projects SET {', '.join(sets)} WHERE id=?", params)
    result = get_project(db, pid)
    assert result is not None
    return result


def delete_project(db: sqlite3.Connection, project_id: int) -> bool:
    pid = _validate_int_id(project_id, "project_id")
    with db:
        cur = db.execute("DELETE FROM projects WHERE id=?", (pid,))
        return cur.rowcount > 0


# --- Chat groups ---

def create_group(
    db: sqlite3.Connection,
    project_id: int,
    name: str,
    *,
    coordinator_session_id: int | None = None,
    use_worktrees: bool = False,
    status: str = "active",
    created_at: int | None = None,
) -> dict[str, Any]:
    pid = _validate_int_id(project_id, "project_id")
    clean_name = _clean_text(name, MAX_NAME_LEN, "name")
    wt = _validate_bool(use_worktrees, "use_worktrees")
    clean_status = _validate_choice(status, GROUP_STATUSES, "status")
    ts = _timestamp(created_at)
    coord_id: int | None = None
    if coordinator_session_id is not None:
        coord_id = _validate_int_id(coordinator_session_id, "coordinator_session_id")
    _require_project(db, pid)
    if coord_id is not None:
        sess = _require_session(db, coord_id)
        if sess["project_id"] != pid:
            raise ValueError("coordinator_session_id must belong to the same project.")
    with db:
        cur = db.execute(
            """INSERT INTO chat_groups(project_id, name, coordinator_session_id, use_worktrees, status, created_at)
               VALUES(?,?,?,?,?,?)""",
            (pid, clean_name, coord_id, 1 if wt else 0, clean_status, ts),
        )
        group_id = int(cur.lastrowid)
    result = get_group(db, group_id)
    assert result is not None
    return result


def get_group(db: sqlite3.Connection, group_id: int) -> dict[str, Any] | None:
    gid = _validate_int_id(group_id, "group_id")
    row = db.execute("SELECT * FROM chat_groups WHERE id=?", (gid,)).fetchone()
    return _row_dict(row, bool_fields=("use_worktrees",))


def list_groups(
    db: sqlite3.Connection,
    *,
    project_id: int | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if project_id is not None:
        clauses.append("project_id=?")
        params.append(_validate_int_id(project_id, "project_id"))
    if status is not None:
        clauses.append("status=?")
        params.append(_validate_choice(status, GROUP_STATUSES, "status"))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = db.execute(f"SELECT * FROM chat_groups {where} ORDER BY id ASC", params).fetchall()
    return [_row_dict(row, bool_fields=("use_worktrees",)) for row in rows]  # type: ignore[misc]


def update_group(
    db: sqlite3.Connection,
    group_id: int,
    *,
    name: Any = _UNSET,
    coordinator_session_id: Any = _UNSET,
    use_worktrees: Any = _UNSET,
    status: Any = _UNSET,
) -> dict[str, Any]:
    gid = _validate_int_id(group_id, "group_id")
    existing = _require_group(db, gid)
    sets: list[str] = []
    params: list[Any] = []
    if name is not _UNSET:
        sets.append("name=?")
        params.append(_clean_text(name, MAX_NAME_LEN, "name"))
    if coordinator_session_id is not _UNSET:
        if coordinator_session_id is None:
            sets.append("coordinator_session_id=?")
            params.append(None)
        else:
            coord_id = _validate_int_id(coordinator_session_id, "coordinator_session_id")
            sess = _require_session(db, coord_id)
            if sess["project_id"] != existing["project_id"]:
                raise ValueError("coordinator_session_id must belong to the same project.")
            sets.append("coordinator_session_id=?")
            params.append(coord_id)
    if use_worktrees is not _UNSET:
        sets.append("use_worktrees=?")
        params.append(1 if _validate_bool(use_worktrees, "use_worktrees") else 0)
    if status is not _UNSET:
        sets.append("status=?")
        params.append(_validate_choice(status, GROUP_STATUSES, "status"))
    if sets:
        params.append(gid)
        with db:
            db.execute(f"UPDATE chat_groups SET {', '.join(sets)} WHERE id=?", params)
    result = get_group(db, gid)
    assert result is not None
    return result


def delete_group(db: sqlite3.Connection, group_id: int) -> bool:
    gid = _validate_int_id(group_id, "group_id")
    with db:
        cur = db.execute("DELETE FROM chat_groups WHERE id=?", (gid,))
        return cur.rowcount > 0


# --- Sessions ---

def create_session(
    db: sqlite3.Connection,
    project_id: int,
    *,
    harness: str = "agy",
    mode: str = "pty",
    role: str = "standalone",
    group_id: int | None = None,
    external_id: str | None = None,
    account_id: int | None = None,
    title: str = "",
    cwd: str | None = None,
    worktree_path: str | None = None,
    state: str = "starting",
    created_at: int | None = None,
) -> dict[str, Any]:
    pid = _validate_int_id(project_id, "project_id")
    clean_harness = _validate_choice(harness, HARNESSES, "harness")
    clean_mode = _validate_choice(mode, SESSION_MODES, "mode")
    clean_role = _validate_choice(role, SESSION_ROLES, "role")
    clean_state = _validate_choice(state, SESSION_STATES, "state")
    clean_external = _validate_external_id(external_id)
    clean_title = _clean_text(title, MAX_TITLE_LEN, "title", allow_empty=True)
    clean_worktree = _validate_abs_path(worktree_path, "worktree_path") if worktree_path is not None else None
    ts = _timestamp(created_at)

    project = _require_project(db, pid)
    clean_cwd = project["root_path"] if cwd is None else _validate_abs_path(cwd, "cwd")

    gid: int | None = None
    if group_id is not None:
        gid = _validate_int_id(group_id, "group_id")
        grp = _require_group(db, gid)
        if grp["project_id"] != pid:
            raise ValueError("group_id must belong to the same project.")

    aid: int | None = None
    if account_id is not None:
        aid = _validate_int_id(account_id, "account_id")
        _require_account(db, aid)

    with db:
        cur = db.execute(
            """INSERT INTO sessions(
                   project_id, group_id, role, harness, mode, external_id,
                   account_id, title, cwd, worktree_path, state, created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                pid,
                gid,
                clean_role,
                clean_harness,
                clean_mode,
                clean_external,
                aid,
                clean_title,
                clean_cwd,
                clean_worktree,
                clean_state,
                ts,
                ts,
            ),
        )
        session_id = int(cur.lastrowid)
    result = get_session(db, session_id)
    assert result is not None
    return result


def get_session(db: sqlite3.Connection, session_id: int) -> dict[str, Any] | None:
    sid = _validate_int_id(session_id, "session_id")
    row = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
    return _row_dict(row)


def list_sessions(
    db: sqlite3.Connection,
    *,
    project_id: int | None = None,
    group_id: int | None = None,
    state: str | None = None,
    harness: str | None = None,
    role: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if project_id is not None:
        clauses.append("project_id=?")
        params.append(_validate_int_id(project_id, "project_id"))
    if group_id is not None:
        clauses.append("group_id=?")
        params.append(_validate_int_id(group_id, "group_id"))
    if state is not None:
        clauses.append("state=?")
        params.append(_validate_choice(state, SESSION_STATES, "state"))
    if harness is not None:
        clauses.append("harness=?")
        params.append(_validate_choice(harness, HARNESSES, "harness"))
    if role is not None:
        clauses.append("role=?")
        params.append(_validate_choice(role, SESSION_ROLES, "role"))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = db.execute(
        f"SELECT * FROM sessions {where} ORDER BY updated_at DESC, id DESC",
        params,
    ).fetchall()
    return [dict(row) for row in rows]


def update_session(
    db: sqlite3.Connection,
    session_id: int,
    *,
    group_id: Any = _UNSET,
    role: Any = _UNSET,
    external_id: Any = _UNSET,
    account_id: Any = _UNSET,
    title: Any = _UNSET,
    cwd: Any = _UNSET,
    worktree_path: Any = _UNSET,
    state: Any = _UNSET,
    updated_at: int | None = None,
) -> dict[str, Any]:
    sid = _validate_int_id(session_id, "session_id")
    existing = _require_session(db, sid)
    sets: list[str] = []
    params: list[Any] = []
    if group_id is not _UNSET:
        if group_id is None:
            sets.append("group_id=?")
            params.append(None)
        else:
            gid = _validate_int_id(group_id, "group_id")
            grp = _require_group(db, gid)
            if grp["project_id"] != existing["project_id"]:
                raise ValueError("group_id must belong to the same project.")
            sets.append("group_id=?")
            params.append(gid)
    if role is not _UNSET:
        sets.append("role=?")
        params.append(_validate_choice(role, SESSION_ROLES, "role"))
    if external_id is not _UNSET:
        sets.append("external_id=?")
        params.append(_validate_external_id(external_id))
    if account_id is not _UNSET:
        if account_id is None:
            sets.append("account_id=?")
            params.append(None)
        else:
            aid = _validate_int_id(account_id, "account_id")
            _require_account(db, aid)
            sets.append("account_id=?")
            params.append(aid)
    if title is not _UNSET:
        sets.append("title=?")
        params.append(_clean_text(title, MAX_TITLE_LEN, "title", allow_empty=True))
    if cwd is not _UNSET:
        sets.append("cwd=?")
        params.append(_validate_abs_path(cwd, "cwd"))
    if worktree_path is not _UNSET:
        sets.append("worktree_path=?")
        params.append(None if worktree_path is None else _validate_abs_path(worktree_path, "worktree_path"))
    if state is not _UNSET:
        sets.append("state=?")
        params.append(_validate_choice(state, SESSION_STATES, "state"))
    if sets:
        ts = _timestamp(updated_at)
        sets.append("updated_at=?")
        params.append(ts)
        params.append(sid)
        with db:
            db.execute(f"UPDATE sessions SET {', '.join(sets)} WHERE id=?", params)
    result = get_session(db, sid)
    assert result is not None
    return result


def delete_session(db: sqlite3.Connection, session_id: int) -> bool:
    sid = _validate_int_id(session_id, "session_id")
    with db:
        cur = db.execute("DELETE FROM sessions WHERE id=?", (sid,))
        return cur.rowcount > 0


# --- Group events ---

def add_group_event(
    db: sqlite3.Connection,
    group_id: int,
    kind: str,
    summary: str,
    *,
    session_id: int | None = None,
    created_at: int | None = None,
) -> dict[str, Any]:
    gid = _validate_int_id(group_id, "group_id")
    clean_kind = _validate_choice(kind, EVENT_KINDS, "kind")
    clean_summary = _clean_text(summary, MAX_SUMMARY_LEN, "summary", multiline=True)
    ts = _timestamp(created_at)
    grp = _require_group(db, gid)
    sid: int | None = None
    if session_id is not None:
        sid = _validate_int_id(session_id, "session_id")
        sess = _require_session(db, sid)
        if sess["project_id"] != grp["project_id"]:
            raise ValueError("session_id must belong to the same project as the group.")
    with db:
        cur = db.execute(
            """INSERT INTO group_events(group_id, session_id, kind, summary, created_at)
               VALUES(?,?,?,?,?)""",
            (gid, sid, clean_kind, clean_summary, ts),
        )
        event_id = int(cur.lastrowid)
    row = db.execute("SELECT * FROM group_events WHERE id=?", (event_id,)).fetchone()
    assert row is not None
    return dict(row)


def list_group_events(
    db: sqlite3.Connection,
    group_id: int,
    *,
    after_id: int | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    gid = _validate_int_id(group_id, "group_id")
    if type(limit) is not int or not (1 <= limit <= 1000):
        raise ValueError("limit must be an integer between 1 and 1000.")
    clauses = ["group_id=?"]
    params: list[Any] = [gid]
    if after_id is not None:
        if type(after_id) is not int or after_id < 0:
            raise ValueError("after_id must be a non-negative integer.")
        clauses.append("id>?")
        params.append(after_id)
    params.append(limit)
    rows = db.execute(
        f"SELECT * FROM group_events WHERE {' AND '.join(clauses)} ORDER BY id ASC LIMIT ?",
        params,
    ).fetchall()
    return [dict(row) for row in rows]


def delete_group_event(db: sqlite3.Connection, event_id: int) -> bool:
    eid = _validate_int_id(event_id, "event_id")
    with db:
        cur = db.execute("DELETE FROM group_events WHERE id=?", (eid,))
        return cur.rowcount > 0
