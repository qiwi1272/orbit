"""Recover Orbit's session records and prepare relaunches without starting a CLI."""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import contextmanager
import importlib.util
import sys
import os
from pathlib import Path
import re
import textwrap
from typing import Any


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
_ACTIVE = ("starting", "running", "waiting")


class _Batch:
    """Keep orbit_db's individual 'with db' writes inside the caller's savepoint."""

    def __init__(self, db):
        self.execute = db.execute

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@contextmanager
def _transaction(db):
    # A savepoint also works inside a transaction owned by the daemon.
    db.execute("SAVEPOINT orbit_recovery")
    try:
        yield _Batch(db)
        db.execute("RELEASE orbit_recovery")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK TO orbit_recovery")
            db.execute("RELEASE orbit_recovery")
        raise


def reconcile_stale_sessions(
    db, *, active_session_ids: Sequence[int] = (), post_board_note: bool = True,
) -> list[dict[str, Any]]:
    """Mark stale sessions exited and record their IDs once per active group."""
    if type(post_board_note) is not bool:
        raise ValueError("post_board_note must be a boolean.")
    active = set()
    for sid in active_session_ids:
        if type(sid) is not int or sid <= 0:
            raise ValueError("Expected positive integer session IDs.")
        active.add(sid)

    updated = []
    affected: dict[int, list[int]] = {}
    with _transaction(db) as batch:
        rows = batch.execute(
            "SELECT id FROM sessions WHERE state IN (?, ?, ?) ORDER BY id", _ACTIVE,
        ).fetchall()
        for (sid,) in rows:
            if sid in active:
                continue
            session = store.update_session(batch, sid, state="exited")
            updated.append(session)
            if post_board_note and session["group_id"] is not None:
                affected.setdefault(session["group_id"], []).append(sid)

        for gid, ids in affected.items():
            group = store.get_group(batch, gid)
            if group and group["status"] == "active":
                labels = ", ".join(f"#{sid}" for sid in ids)
                noun = "session" if len(ids) == 1 else "sessions"
                note = f"Reconciled stale {noun} {labels} as exited."
                note = textwrap.shorten(note, store.MAX_SUMMARY_LEN, placeholder=" … as exited.")
                store.add_group_event(batch, gid, "state", note)
    return updated


def build_relaunch_spec(db, session_id: int, *, resume: bool = True) -> dict[str, Any]:
    """Select the best surviving directory without modifying the original session."""
    session = store.get_session(db, session_id)
    if session is None:
        raise LookupError("Session not found.")
    if session["state"] in _ACTIVE:
        raise ValueError("Cannot restart an active session.")
    if type(resume) is not bool:
        raise ValueError("resume must be a boolean.")

    worktree = session["worktree_path"]
    cwd = session["cwd"]
    # Losing a worktree is a fallback even when the saved cwd still exists.
    preferred = worktree or cwd
    if worktree and os.path.isdir(worktree):
        cwd = worktree
    else:
        worktree = None
        if not os.path.isdir(cwd):
            project = store.get_project(db, session["project_id"])
            if project is None:
                raise LookupError("Project not found.")
            cwd = project["root_path"]

    external = session["external_id"] if resume else None
    return {
        "project_id": session["project_id"], "group_id": session["group_id"],
        "role": session["role"], "harness": session["harness"], "mode": session["mode"],
        "title": session["title"], "account_id": session["account_id"],
        "cwd": harnesses.validate_cwd(cwd), "worktree_path": worktree,
        "external_id": harnesses.validate_session_id(external) if external else None,
        "replaced_session_id": session_id, "cwd_fallback": cwd != preferred,
    }


# Board text is free-form. Drop the entire line for credential assignments,
# including quoted values, cookies and multi-word phrases.
_SENSITIVE = re.compile(
    r"(?:token|secret|password|passwd|private[_ -]?key|api[_ -]?key|authorization|cookie"
    r"|mnemonic|seed(?:[_ -]?phrase)?)[\w.-]*[\"']?\s*[:=]"
    r"|\bBearer\s+\S+|--(?:token|password|api-key)\s+"
    r"|[0-9a-f]{64,}|\b(?:sk-|gh[pousr]_|github_pat_)[\w-]{12,}|://[^\s/]+@",
    re.IGNORECASE,
)


def _clean_text(text: str) -> str:
    if re.search(r"-----BEGIN [^-\n]*PRIVATE KEY-----", text, re.IGNORECASE):
        return "[redacted]"
    lines = []
    for line in text.split("\n"):
        if _SENSITIVE.search(line):
            if line.rstrip().endswith((":", "=")):
                return "[redacted]"  # The value may continue on subsequent lines.
            line = "[redacted]"
        lines.append(line)
    return "\n".join(lines)


def _markdown(group: dict, sessions: list[dict], handoffs: list[dict]) -> str:
    # Keep paths, account data, arbitrary session titles and resume IDs out of
    # the portable handoff. Render posts literally, including embedded Markdown.
    name = re.sub(r"([\\*\[\]_<>])", r"\\\1", _clean_text(group["name"]))
    members = [f"- #{s['id']} · {s['role']} · {s['harness']} · {s['state']}" for s in sessions]
    blocks = [f"# Group snapshot — {name}", f"Group #{group['id']} · {group['status']}",
              "## Sessions", "\n".join(members) or "_No sessions._", "## Handoffs"]
    for event in handoffs:
        sid = event["session_id"]
        author = f"Session #{sid}" if sid is not None else "Group"
        blocks.append(f"### {author} · {event['kind']} (event {event['id']})")
        blocks.append(textwrap.indent(_clean_text(event["summary"]), "    "))
    if not handoffs:
        blocks.append("_No handoffs yet._")
    return "\n\n".join(blocks) + "\n"


def export_group_snapshot(db, group_id: int, *, max_events: int = 50) -> dict[str, Any]:
    """Read one consistent group snapshot, presenting the newest posts in board order."""
    if type(max_events) is not int or not 0 <= max_events < 2**63:
        raise ValueError("max_events must be a non-negative SQLite integer.")
    with _transaction(db) as batch:
        group = store.get_group(batch, group_id)
        if group is None:
            raise LookupError("Group not found.")
        sessions = store.list_sessions(batch, group_id=group_id)
        # Filter before limiting, even when the newest board pages are all dispatches.
        rows = batch.execute(
            """SELECT * FROM group_events
               WHERE group_id=? AND kind IN ('handoff', 'summary')
               ORDER BY id DESC LIMIT ?""", (group_id, max_events),
        )
        handoffs = [dict(row) for row in rows]
        handoffs.reverse()
    return {"group": group, "sessions": sessions, "handoffs": handoffs,
            "markdown": _markdown(group, sessions, handoffs)}
