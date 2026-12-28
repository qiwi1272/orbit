"""Coordinator membership, PTY dispatch and local Git isolation for Orbit.

The caller owns the orbit_db connection and the session processes. In particular,
creating a worker here prepares a session row before the daemon launches its CLI.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import importlib.util
import sys
import inspect
import os
from pathlib import Path
import re
import sqlite3
import subprocess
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
Row = dict[str, Any]


class WorktreeManager:
    """Manage only direct children of a project's .orbit-worktrees directory.

    Branches survive removal so commits remain reachable. Never reset a branch
    or reuse an existing checkout, even if its directory appears empty.
    """

    directory = ".orbit-worktrees"

    @staticmethod
    def _git(root: Path, *args: str) -> str:
        # In particular, don't inherit a different GIT_DIR, index or Orbit token.
        env = {"PATH": os.environ.get("PATH", os.defpath),
               "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        result = subprocess.run(
            ["git", "-C", str(root), "-c", "core.hooksPath=" + os.devnull, *args],
            shell=False, env=env, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "Git command failed.")
        return result.stdout

    @staticmethod
    def _key(session_id: int | str) -> str:
        if type(session_id) is int and session_id > 0:
            session_id = str(session_id)
        key = harnesses.validate_session_id(session_id)
        if ".." in key or key.endswith((".", ".lock")):
            raise ValueError("Invalid worktree branch name.")
        return key

    @staticmethod
    def _path(value: str | Path) -> Path:
        if not isinstance(value, (str, os.PathLike)):
            raise ValueError("Expected an absolute Git path.")
        raw = os.fspath(value)
        if (not isinstance(raw, str) or not re.fullmatch(r"/[A-Za-z0-9._/-]+", raw)
                or ".." in raw or len(raw) > store.MAX_PATH_LEN):
            raise ValueError("Expected a safe absolute Git path.")
        path = Path(raw)
        if path == Path("/") or path.resolve() != path or not path.is_dir():
            raise ValueError("Expected an existing directory without symlinks.")
        return path

    def _root(self, repo_root: str | Path) -> Path:
        root = self._path(repo_root)
        if (not (root / ".git").exists()
                or self._git(root, "rev-parse", "--show-toplevel").strip() != str(root)):
            raise ValueError("Expected the top-level Git working directory.")
        return root

    def _checkout(self, worktree_path: str | Path) -> Path:
        path = self._path(worktree_path)
        self._key(path.name)
        marker = path / ".git"
        if path.parent.name != self.directory or marker.is_symlink() or not marker.is_file():
            raise ValueError("Expected an Orbit worktree.")
        root = self._root(path.parent.parent)
        if f"worktree {path}" not in self._git(root, "worktree", "list", "--porcelain").splitlines():
            raise ValueError("Checkout is not registered with this project.")
        return self._root(path)

    def create_worktree(self, repo_root: str | Path, session_id: int | str) -> str:
        key = self._key(session_id)
        root = self._root(repo_root)
        base = root / self.directory
        path = base / key
        if len(str(path)) > store.MAX_PATH_LEN or base.is_symlink():
            raise ValueError("Invalid worktree directory.")
        base.mkdir(mode=0o700, exist_ok=True)
        if path.exists() or path.is_symlink():
            raise FileExistsError(f"Worktree path already exists: {path}")
        self._git(root, "worktree", "add", "-b", f"orbit/{key}", "--", str(path), "HEAD")
        return str(path)

    def diff_stat(self, worktree_path: str | Path) -> str:
        path = self._checkout(worktree_path)
        stat = self._git(path, "diff", "--no-ext-diff", "--no-textconv", "--stat", "HEAD", "--")
        untracked = self._git(path, "ls-files", "--others", "--exclude-standard")
        return stat + "".join(f"?? {name}\n" for name in untracked.splitlines())

    def remove_worktree(
        self, repo_root: str | Path, worktree_path: str | Path, force: bool = False
    ) -> None:
        if type(force) is not bool:
            raise ValueError("force must be a boolean.")
        root = self._root(repo_root)
        path = self._checkout(worktree_path)
        if path.parent != root / self.directory:
            raise ValueError("Worktree is outside this project.")
        # Git can remove ignored files even without --force.
        if not force and self._git(path, "status", "--porcelain", "--ignored",
                                   "--untracked-files=normal", "--ignore-submodules=none"):
            raise RuntimeError("Worktree is dirty. Explicit force required for removal.")
        flags = ["--force"] if force else []
        self._git(root, "worktree", "remove", *flags, "--", str(path))


def _group(db: sqlite3.Connection, group_id: int) -> Row:
    group = store.get_group(db, group_id)
    if group is None:
        raise LookupError(f"Chat group {group_id} not found.")
    return group


def _session(db: sqlite3.Connection, session_id: int) -> Row:
    session = store.get_session(db, session_id)
    if session is None:
        raise LookupError(f"Session {session_id} not found.")
    return session


def _member(db: sqlite3.Connection, group_id: int, session_id: int) -> Row:
    session = _session(db, session_id)
    if session["group_id"] != group_id:
        raise ValueError("Session must belong to this group.")
    return session


def create_group(
    db: sqlite3.Connection, project_id: int, name: str, coordinator_session_id: int | None = None,
    *, use_worktrees: bool = False, status: str = "active",
) -> Row:
    """Link an existing coordinator in both directions, or start an empty group."""
    if coordinator_session_id is not None:
        if _session(db, coordinator_session_id)["group_id"] is not None:
            raise ValueError("Coordinator already belongs to a group.")
    group = store.create_group(db, project_id, name, coordinator_session_id=coordinator_session_id,
                               use_worktrees=use_worktrees, status=status)
    if coordinator_session_id is not None:
        try:
            store.update_session(db, coordinator_session_id, group_id=group["id"], role="coordinator")
        except Exception:
            # orbit_db commits each mutation separately.
            store.delete_group(db, group["id"])
            raise
    return group


def attach_session(
    db: sqlite3.Connection, group_id: int, session_id: int, *, role: str = "worker",
) -> Row:
    """Attach an existing session without changing its process or working directory."""
    group = _group(db, group_id)
    session = _session(db, session_id)
    if session["project_id"] != group["project_id"] or session["group_id"] not in (None, group_id):
        raise ValueError("Cannot attach a session from another project or group.")
    if role not in ("worker", "coordinator"):
        raise ValueError("Expected worker or coordinator.")
    coordinator = group["coordinator_session_id"]
    if role == "worker" and session_id == coordinator:
        raise ValueError("Detach the coordinator before reassigning it.")
    if role == "coordinator" and coordinator not in (None, session_id):
        raise ValueError("Group already has a coordinator.")
    attached = store.update_session(db, session_id, group_id=group_id, role=role)
    if role == "coordinator" and coordinator is None:
        try:
            store.update_group(db, group_id, coordinator_session_id=session_id)
        except Exception:
            store.update_session(db, session_id, group_id=session["group_id"], role=session["role"])
            raise
    return attached


def detach_session(db: sqlite3.Connection, group_id: int, session_id: int) -> Row:
    """Leave the process, worktree and past board events intact."""
    group = _group(db, group_id)
    _member(db, group_id, session_id)
    coordinator = group["coordinator_session_id"] == session_id
    if coordinator:
        store.update_group(db, group_id, coordinator_session_id=None)
    try:
        return store.update_session(db, session_id, group_id=None, role="standalone")
    except Exception:
        if coordinator:
            store.update_group(db, group_id, coordinator_session_id=session_id)
        raise


def create_worker(
    db: sqlite3.Connection, group_id: int, harness: str, *, title: str = "", mode: str = "pty",
    worktree: bool | None = None,
) -> Row:
    """Prepare a new worker, optionally checking out HEAD before process launch."""
    group = _group(db, group_id)
    if harness not in ("agy", "codex"):
        raise ValueError("Worker harness must be agy or codex.")
    if worktree is None:
        worktree = group["use_worktrees"]
    if type(worktree) is not bool:
        raise ValueError("worktree must be a boolean.")
    worker = store.create_session(db, group["project_id"], group_id=group_id, role="worker",
                                  harness=harness, title=title, mode=mode)
    if not worktree:
        return worker
    manager = WorktreeManager()
    path = None
    try:
        path = manager.create_worktree(worker["cwd"], worker["id"])
        return store.update_session(db, worker["id"], cwd=path, worktree_path=path)
    except Exception:
        store.delete_session(db, worker["id"])
        if path is not None:
            manager.remove_worktree(worker["cwd"], path)
        raise


def post_board(
    db: sqlite3.Connection, group_id: int, summary: str, *, session_id: int | None = None,
    kind: str = "board",
) -> Row:
    _group(db, group_id)
    if session_id is not None:
        _member(db, group_id, session_id)
    return store.add_group_event(db, group_id, kind, summary, session_id=session_id)


def list_board(
    db: sqlite3.Connection, group_id: int, *, after_id: int | None = None, limit: int = 100,
) -> list[Row]:
    _group(db, group_id)
    return store.list_group_events(db, group_id, after_id=after_id, limit=limit)


def collect_handoffs(db: sqlite3.Connection, group_id: int, *, after_id: int = 0) -> str:
    """Render handoff and summary posts in event order, including older pages."""
    group = _group(db, group_id)
    labels = {s["id"]: s["harness"] for s in store.list_sessions(db, group_id=group_id)}
    blocks = [f"## Handoffs — {group['name']}"]
    while True:
        events = store.list_group_events(db, group_id, after_id=after_id, limit=1000)
        for event in events:
            if event["kind"] in ("handoff", "summary"):
                sid = event["session_id"]
                author = f"{labels.get(sid, 'session')} #{sid}" if sid else "Group"
                blocks.append(f"### {author} · {event['kind']} (event {event['id']})\n\n"
                              + event["summary"])
        if len(events) < 1000:
            break
        after_id = events[-1]["id"]
    if len(blocks) == 1:
        blocks.append("_No handoffs yet._")
    return "\n\n".join(blocks)


async def dispatch(
    db: sqlite3.Connection, group_id: int, prompt: str | Mapping[int, str],
    runner: Callable[[int, bytes], Any], *, target: str | list[int] = "all_workers",
    submit: bool = True, kind: str = "dispatch", sender_session_id: int | None = None,
) -> Row:
    """Fan out to a SessionBackend.write-compatible callable or a synchronous stub.

    A mapping addresses only the specified workers. Validate the entire batch
    before logging or writing, then report delivery errors per session.
    """
    group = _group(db, group_id)
    if group["status"] != "active":
        raise ValueError("Dispatch requires an active group.")
    if type(submit) is not bool or not callable(runner):
        raise ValueError("Expected boolean submit and a callable runner.")
    members = {s["id"]: s for s in store.list_sessions(db, group_id=group_id)}
    if isinstance(prompt, Mapping):
        if target != "all_workers" or not prompt:
            raise ValueError("Per-worker prompts must specify their own targets.")
        ids = list(prompt)
    elif target == "all_workers":
        ids = sorted(sid for sid, s in members.items() if s["role"] == "worker")
    elif target == "coordinator":
        if group["coordinator_session_id"] is None:
            raise LookupError("Group has no coordinator.")
        ids = [group["coordinator_session_id"]]
    elif isinstance(target, list) and target:
        ids = target
    else:
        raise ValueError("Invalid dispatch target.")

    # Encode a broadcast once, even if many subscribers are attached.
    suffix = b"\r" if submit else b""
    if isinstance(prompt, Mapping):
        summary = f"Individual prompts for {len(ids)} workers."
    else:
        broadcast = harnesses.validate_prompt(prompt).encode("utf-8") + suffix
        summary = prompt.strip().replace("\r\n", "\n")[:store.MAX_SUMMARY_LEN]
    payloads = {}
    for sid in ids:
        if type(sid) is not int or sid not in members or sid in payloads:
            raise ValueError("Targets must be distinct members of this group.")
        if isinstance(prompt, Mapping):
            if members[sid]["role"] != "worker":
                raise ValueError("Per-worker prompts require workers.")
            payloads[sid] = harnesses.validate_prompt(prompt[sid]).encode("utf-8") + suffix
        else:
            payloads[sid] = broadcast
    event = post_board(db, group_id, summary, kind=kind, session_id=sender_session_id)

    async def deliver(sid: int, payload: bytes) -> Row:
        try:
            result = runner(sid, payload)
            if inspect.isawaitable(result):
                result = await result
            written = result if isinstance(result, int) and not isinstance(result, bool) else len(payload)
            return {"session_id": sid, "status": "delivered", "bytes_written": written}
        except Exception:
            # Internal runner exceptions may contain host paths or credentials.
            return {"session_id": sid, "status": "error", "error": "Session delivery failed."}

    results = await asyncio.gather(*(deliver(sid, data) for sid, data in payloads.items()))
    return {"group_id": group_id, "event": event, "results": results}
