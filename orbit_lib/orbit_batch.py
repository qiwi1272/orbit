"""Offline group summaries and bounded, one-shot structured worker batches."""
from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from contextlib import suppress
import importlib.util
import sys
from pathlib import Path
import re
import sqlite3
from typing import Any, NamedTuple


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
shared = sibling("orbit_shared")
MAX_CONCURRENCY = 32
MAX_BATCH_TASKS = 64
_ACTIVE = ("starting", "running", "waiting")
_ANSI = re.compile(
    r"\x1b(?:"
    r"\[[0-?]*[ -/]*[@-~]"              # CSI
    r"|\][^\x07\x1b]*(?:\x07|\x1b\\)"   # OSC terminated by BEL or ST
    r"|[P_^X].*?\x1b\\"                 # DCS, APC, PM, SOS
    r"|[0-~])",                         # Two-byte ESC
    re.DOTALL,
)
_HEX = re.compile(r"(?:0[xX])?[0-9a-fA-F]{64,}")
_ASSIGNMENT = re.compile(
    r"""
    \b(?P<key>(?:\w+_)?(?:token|secret|password|private_key|authorization
                          |(?P<cookie>cookie)|(?P<phrase>mnemonic|seed))["']?)
    [ \t]*(?P<sep>[:=])\s*
    (?:
        "(?:\\.|[^"\\])*(?:"|$) | '(?:\\.|[^'\\])*(?:'|$)
      | (?:(?:Bearer|Basic)[ \t]+)?[^\s,;]+
        # Include subsequent cookie pairs or words of a recovery phrase.
        (?(cookie)(?:;[ \t]*[\w.-]+=[^\s,;]*)*)
        (?(phrase)(?:[ \t]+(?![\w.-]+[ \t]*[:=])[^\s,;]+)*)
    )
    """, re.IGNORECASE | re.VERBOSE,
)


def strip_ansi(text: str) -> str:
    """Remove terminal escapes and keep printable text, line breaks and tabs."""
    text = _ANSI.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    return "".join(ch for ch in text if ch in "\n\t" or ch.isprintable())


def extract_activity_summary(data: bytes, *, max_lines: int = 4, max_chars: int = 400) -> str:
    if max_lines <= 0 or max_chars <= 0:
        return ""
    text = strip_ansi(data.decode("utf-8", errors="replace"))
    lines = [line for line in text.split("\n") if line.strip()]
    return "\n".join(lines[-max_lines:])[:max_chars]


def redact_summary(text: str) -> str:
    """Preserve field names, including their case, while masking secret values."""
    def replace(match):
        separator = "=" if match["sep"] == "=" else ": "
        return match["key"] + separator + "[redacted]"

    return _HEX.sub("[redacted]", _ASSIGNMENT.sub(replace, text))


def summarize_group_health(
    group: Mapping[str, Any], sessions: Sequence[Mapping[str, Any]],
    runtimes: Mapping[int, Mapping[str, Any]], events: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Summarize group members using board IDs, independent of delivery order."""
    dispatch = max((e["id"] for e in events if e["kind"] == "dispatch"), default=0)
    latest = {}
    handed_off = set()
    handoffs = 0
    for event in events:
        sid = event.get("session_id")
        if event["kind"] == "handoff" and event["id"] > dispatch:
            handoffs += 1
            handed_off.add(sid)
        if sid is not None and (sid not in latest or event["id"] > latest[sid]["id"]):
            latest[sid] = event

    counts = {"total": len(sessions), "running": 0, "exited": 0, "error": 0,
              "workers": 0, "coordinators": 0}
    members = []
    pending = []
    for session in sessions:
        sid = session["id"]
        role, state = session["role"], session["state"]
        counts["workers"] += role == "worker"
        counts["coordinators"] += role == "coordinator"
        if state in _ACTIVE:
            counts["running"] += 1
            if dispatch and role == "worker" and sid not in handed_off:
                pending.append(sid)
        elif state in ("exited", "error"):
            counts[state] += 1

        runtime = runtimes.get(sid, {})
        last = latest.get(sid, {})
        members.append({
            "session_id": sid, "title": session["title"], "role": role,
            "harness": session["harness"], "mode": session["mode"], "state": state,
            "pid": runtime.get("pid"), "seq": runtime.get("seq"),
            "has_handoff_since_dispatch": sid in handed_off,
            "last_event_kind": last.get("kind"), "last_event_id": last.get("id"),
        })
    return {
        "group_id": group["id"], "group_name": group["name"], "status": group["status"],
        "counts": counts, "last_dispatch_id": dispatch, "handoffs_since_dispatch": handoffs,
        "pending_workers": sorted(pending), "sessions": members,
    }


def format_handoff_digest(
    events: Sequence[Mapping[str, Any]], *, since_id: int = 0, max_items: int = 20,
) -> str:
    selected = sorted(
        (e for e in events if e["id"] > since_id and e["kind"] in ("handoff", "summary", "error")),
        key=lambda e: e["id"],
    )
    if not selected or max_items <= 0:
        return "No new handoffs."
    lines = []
    for event in selected[-max_items:]:
        sid = event.get("session_id")
        author = f" s{sid}" if sid is not None else ""
        summary = " ".join(redact_summary(event["summary"]).splitlines())
        lines.append(f"[#{event['id']} {event['kind']}{author}] {summary}")
    return "\n".join(lines)


class _Task(NamedTuple):
    harness: str
    prompt: str
    cwd: str
    title: str
    options: dict[str, str]


def _prepare_task(task: Mapping[str, Any], root_path: str) -> _Task:
    if not isinstance(task, Mapping):
        raise ValueError("Each task must be a mapping.")
    harness = task.get("harness")
    if harness not in ("agy", "codex"):
        raise ValueError("Task harness must be agy or codex.")
    prompt = harnesses.validate_prompt(task.get("prompt"))
    cwd = harnesses.validate_cwd(task.get("cwd", root_path), must_exist=True)
    title = task.get("title", "")
    if not isinstance(title, str) or not title.isprintable():
        raise ValueError("Invalid task title.")
    title = redact_summary(title.strip())
    if len(title) > store.MAX_TITLE_LEN:
        raise ValueError("Task title is too long.")

    # Check the CLI options without resolving an executable or constructing argv.
    options = {key: task[key] for key in ("model", "effort") if key in task}
    if not all(isinstance(value, str) for value in options.values()):
        raise ValueError("Task model and effort must be strings.")
    if "model" in options and not harnesses.MODEL_RE.fullmatch(options["model"]):
        raise ValueError("Invalid task model.")
    efforts = harnesses.AGY_EFFORTS if harness == "agy" else harnesses.CODEX_EFFORTS
    if "effort" in options and options["effort"] not in efforts:
        raise ValueError("Invalid task effort.")
    return _Task(harness, prompt, cwd, title, options)


def dynamic_batch_limits(
    *, mem_available_mb: int | None = None, codex_shared: bool = True, active_workers: int = 0,
) -> dict[str, Any]:
    """Estimate batch concurrency from available RAM, using eight if RAM is unknown."""
    if mem_available_mb is None:
        mem_available_mb = shared.read_available_memory_mb()
    capacity = shared.estimate_worker_capacity(
        mem_available_mb=mem_available_mb, codex_shared=codex_shared, active_workers=active_workers,
    )
    headroom = capacity["headroom_workers"]
    recommended = 8 if mem_available_mb is None else max(1, min(MAX_CONCURRENCY, headroom))
    return {
        "recommended_concurrency": recommended,
        "max_concurrency": MAX_CONCURRENCY,
        "max_tasks": MAX_BATCH_TASKS,
        "mem_available_mb": mem_available_mb,
        "headroom_workers": headroom,
        "mode": capacity["mode"],
    }


async def run_structured_batch(
    exec_backend, db, group_id: int, tasks: Sequence[Mapping[str, Any]], *,
    max_concurrency: int | None = None, post_board: bool = True, env_factory=None,
    codex_shared: bool = True, active_workers: int = 0, on_worker_delta=None,
) -> list[dict[str, Any]]:
    """Validate the whole batch before reserving any sessions, then run in parallel."""
    group = store.get_group(db, group_id)
    if group is None:
        raise LookupError("Group not found.")
    if not isinstance(tasks, Sequence) or not 1 <= len(tasks) <= MAX_BATCH_TASKS:
        raise ValueError(f"Expected between 1 and {MAX_BATCH_TASKS} tasks.")
    if not isinstance(codex_shared, bool):
        raise ValueError("codex_shared must be a boolean.")
    if not isinstance(active_workers, int) or isinstance(active_workers, bool) or active_workers < 0:
        raise ValueError("active_workers must be a non-negative integer.")
    if max_concurrency is None:
        limits = dynamic_batch_limits(codex_shared=codex_shared, active_workers=active_workers)
        max_concurrency = min(len(tasks), limits["recommended_concurrency"])
    elif (not isinstance(max_concurrency, int) or isinstance(max_concurrency, bool)
          or not 1 <= max_concurrency <= MAX_CONCURRENCY):
        raise ValueError(f"max_concurrency must be an integer between 1 and {MAX_CONCURRENCY}.")
    if not isinstance(post_board, bool):
        raise ValueError("post_board must be a boolean.")
    project_id = group["project_id"]
    project = store.get_project(db, project_id)
    if project is None:
        raise LookupError("Project not found.")
    prepared = [_prepare_task(task, project["root_path"]) for task in tasks]
    slots = asyncio.Semaphore(max_concurrency)

    def finish(sid, done, summary):
        if sid is not None:
            store.update_session(db, sid, state="exited" if done else "error")
        if post_board:
            # Board summaries must be nonempty and fit the SQLite text limit.
            note = summary[:store.MAX_SUMMARY_LEN].strip()
            store.add_group_event(db, group_id, "handoff" if done else "error",
                                  note or ("Completed." if done else "Structured task failed."),
                                  session_id=sid)

    async def run_one(task: _Task) -> dict[str, Any]:
        async with slots:
            sid = None
            try:
                if on_worker_delta is not None:
                    on_worker_delta(1)
                session = store.create_session(
                    db, project_id, group_id=group_id, role="worker", harness=task.harness,
                    mode="structured", title=task.title, cwd=task.cwd,
                )
                sid = session["id"]
                env = env_factory(session) if env_factory is not None else None
                result = await exec_backend.run(
                    sid, task.harness, task.prompt, task.cwd, env=env, **task.options
                )
                done = result.get("state") == "done"
                code = result.get("exit_code")
                summary = redact_summary(strip_ansi(str(result.get("summary") or "")))
                finish(sid, done, summary)
            except (Exception, asyncio.CancelledError) as exc:
                # Backend and environment errors can include argv or private data.
                cancelled = isinstance(exc, asyncio.CancelledError)
                done, code = False, None
                summary = "Structured task cancelled." if cancelled else "Structured task failed."
                with suppress(LookupError, sqlite3.Error):  # Group or session may have been removed.
                    finish(sid, done, summary)
                if cancelled:
                    raise
            finally:
                if on_worker_delta is not None:
                    on_worker_delta(-1)
            return {"session_id": sid, "state": "done" if done else "error",
                    "exit_code": code, "summary": summary}

    return await asyncio.gather(*(run_one(task) for task in prepared))
