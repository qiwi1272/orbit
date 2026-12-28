"""Read-only workspace search, group timelines and live-buffer log exports."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import importlib.util
import sys
from pathlib import Path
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
batch = sibling("orbit_batch")
MAX_EXPORT_BYTES = 256 * 1024
MAX_SEARCH_LIMIT = 200
_FIELDS = {
    "projects": ("name", "root_path", "notes"),
    "groups": ("name", "status"),
    "sessions": ("title", "harness", "role", "state", "cwd"),
    "events": ("kind", "summary"),
}


def _clean_query(query: str) -> str:
    clean = query.strip() if isinstance(query, str) else ""
    if not clean or not clean.isprintable():
        raise ValueError("Query must be a non-empty printable string.")
    return clean


def _check_range(name: str, value: int, low: int, high: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise ValueError(f"{name} must be an integer between {low} and {high}.")


def _events(db, project_id, group_id):
    # Stream newest first, including posts without an associated session.
    sql = "SELECT * FROM group_events"
    params = ()
    if group_id is not None:
        sql += " WHERE group_id=?"
        params = (group_id,)
    elif project_id is not None:
        sql += " WHERE group_id IN (SELECT id FROM chat_groups WHERE project_id=?)"
        params = (project_id,)
    for row in db.execute(sql + " ORDER BY id DESC", params):
        yield dict(row)


def search_workspace(
    db, query: str, *, project_id: int | None = None, group_id: int | None = None,
    kinds: Sequence[str] | None = None, limit: int = 50,
) -> dict[str, Any]:
    """Match literal substrings in displayable text, sharing one result budget."""
    clean = _clean_query(query)
    needle = clean.casefold()
    _check_range("limit", limit, 1, MAX_SEARCH_LIMIT)
    if kinds is None:
        kinds = tuple(_FIELDS)
    if (not isinstance(kinds, Sequence) or isinstance(kinds, (str, bytes, bytearray))
            or any(not isinstance(kind, str) or kind not in _FIELDS for kind in kinds)):
        raise ValueError("Expected a sequence of workspace search kinds.")

    result: dict[str, Any] = {"query": clean, "total": 0, **{kind: [] for kind in _FIELDS}}
    group = project = None
    if group_id is not None:
        group = store.get_group(db, group_id)
        if group is None or (project_id is not None and group["project_id"] != project_id):
            return result
        project_id = group["project_id"]
    if project_id is not None:
        project = store.get_project(db, project_id)
        if project is None:
            return result

    for kind, fields in _FIELDS.items():
        if kind not in kinds:
            continue
        if kind == "projects":
            rows = [project] if project else store.list_projects(db, include_archived=True)
        elif kind == "groups":
            rows = [group] if group else store.list_groups(db, project_id=project_id)
        elif kind == "sessions":
            rows = store.list_sessions(db, project_id=project_id, group_id=group_id)
        else:
            rows = _events(db, project_id, group_id)

        for row in rows:
            if kind == "events":
                # Matching the redacted text also keeps masked values out of hit counts.
                row["summary"] = batch.redact_summary(row["summary"])
            if any(needle in row[field].casefold() for field in fields):
                result[kind].append(row)
                result["total"] += 1
                if result["total"] == limit:
                    return result
    return result


def _buffer_lines(data: bytes) -> list[str]:
    # Assignments and quoted values can span lines, even across the tail cutoff.
    text = batch.strip_ansi(data.decode("utf-8", errors="replace"))
    return batch.redact_summary(text).splitlines()


def search_buffer(
    data: bytes, query: str, *, context_lines: int = 2, max_matches: int = 50,
) -> list[dict[str, Any]]:
    """Return one match per line with context from the same redacted buffer."""
    needle = _clean_query(query).casefold()
    _check_range("context_lines", context_lines, 0, 10)
    _check_range("max_matches", max_matches, 1, MAX_SEARCH_LIMIT)
    lines = _buffer_lines(data)
    matches = []
    for i, line in enumerate(lines):
        if needle in line.casefold():
            matches.append({
                "line_no": i + 1, "line": line,
                "before": lines[max(0, i - context_lines):i],
                "after": lines[i + 1:i + 1 + context_lines],
            })
            if len(matches) == max_matches:
                break
    return matches


def export_session_log(
    session: Mapping[str, Any], buffer_bytes: bytes, *, max_lines: int = 500,
    include_header: bool = True,
) -> dict[str, Any]:
    """Keep the newest output within both limits. The header is not a log line."""
    _check_range("max_lines", max_lines, 1, 2000)
    sid = int(session["id"])
    header = ""
    if include_header:
        # Only include known metadata, never arbitrary titles, paths or resume IDs.
        parts = [f"# Orbit session #{sid}"]
        for field, choices in (("harness", store.HARNESSES), ("role", store.SESSION_ROLES),
                               ("state", store.SESSION_STATES)):
            value = session.get(field)
            if value in choices:
                parts.append(value)
        header = " · ".join(parts) + "\n"

    lines = _buffer_lines(buffer_bytes)
    truncated = len(lines) > max_lines
    tail = lines[-max_lines:]
    count = len(tail)
    body = "\n".join(tail)
    budget = MAX_EXPORT_BYTES - len(header.encode("utf-8"))
    encoded = body.encode("utf-8")
    if len(encoded) > budget:
        # Only the first code point of this freshly encoded suffix can be partial.
        body = encoded[-budget:].decode("utf-8", errors="ignore")
        count = body.count("\n") + 1
        truncated = True
    return {"session_id": sid, "lines": count, "truncated": truncated, "text": header + body}


def group_timeline(db, group_id: int, *, limit: int = 100) -> dict[str, Any]:
    """Summarize the whole group and return its latest entries in time order."""
    _check_range("limit", limit, 1, 500)
    group = store.get_group(db, group_id)
    if group is None:
        raise LookupError("Group not found.")

    params = (group_id,)
    active = db.execute(
        "SELECT COUNT(*) FROM sessions WHERE group_id=? AND state IN ('starting','running','waiting')",
        params,
    ).fetchone()[0]
    counts = dict(db.execute(
        "SELECT kind, COUNT(*) FROM group_events WHERE group_id=? GROUP BY kind", params,
    ))
    handoffs = {str(sid): count for sid, count in db.execute(
        """SELECT session_id, COUNT(*) FROM group_events
           WHERE group_id=? AND kind='handoff' AND session_id IS NOT NULL GROUP BY session_id""",
        params,
    )}

    # Only the latest limit rows of either type can survive the combined cutoff.
    starts = db.execute(
        """SELECT id AS session_id, role, harness, title, created_at FROM sessions
           WHERE group_id=? ORDER BY created_at DESC, id DESC LIMIT ?""", (group_id, limit),
    )
    entries = [{"type": "session_started", **row} for row in starts]
    events = db.execute(
        """SELECT id, kind, session_id, summary, created_at FROM group_events
           WHERE group_id=? ORDER BY created_at DESC, id DESC LIMIT ?""", (group_id, limit),
    )
    entries.extend({"type": "event", **row} for row in events)
    entries.sort(key=lambda e: (e["created_at"], e["type"], e.get("id", e["session_id"])))
    entries = entries[-limit:]
    for entry in entries:
        if entry["type"] == "event":
            entry["summary"] = batch.redact_summary(entry["summary"])
    return {
        "group": group, "active_count": active, "event_counts_by_kind": counts,
        "handoffs_by_session": handoffs, "entries": entries,
    }
