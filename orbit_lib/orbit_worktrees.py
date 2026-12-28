"""Inspect local Orbit checkouts and remove inactive, clean worktrees."""
from __future__ import annotations

from collections.abc import Sequence
import importlib.util
import sys
import os
from pathlib import Path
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


_manager = sibling("orbit_groups").WorktreeManager()
_git = _manager._git
_ACTIVE = ("starting", "running", "waiting")
_DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-color")


def _checkout(root: Path, worktree_path: str | Path) -> Path:
    if _manager._path(worktree_path).parent != root / _manager.directory:
        raise ValueError("Worktree is outside this project.")
    path = _manager._checkout(worktree_path)
    # A registered directory can have a stale or replaced .git file. Check
    # the reverse link to the project before using that checkout's index.
    project = root / _git(root, "rev-parse", "--git-common-dir").strip()
    checkout = path / _git(path, "rev-parse", "--git-common-dir").strip()
    if checkout.resolve() != project.resolve():
        raise ValueError("Worktree belongs to another repository.")
    return path


def _checkouts(repo_root: str | Path) -> list[Path]:
    base = _manager._path(repo_root) / _manager.directory
    if base.is_symlink():
        raise ValueError("Invalid worktree directory.")
    if not base.exists():
        return []
    root = _manager._root(repo_root)
    paths = []
    for child in sorted(base.iterdir()):
        if child.is_symlink():
            continue
        try:
            paths.append(_checkout(root, child))
        except ValueError:
            # A directory alone does not establish Git registration.
            continue
    return paths


def _status(path: Path) -> str:
    # Include ignored files since even a non-forced Git removal can delete them.
    return _git(path, "status", "--porcelain", "--untracked-files=all",
                "--ignored", "--ignore-submodules=none")


def _masked_files(path: Path) -> bool:
    # Git status can hide local edits to assume-unchanged (lowercase) and
    # skip-worktree (S) entries. Treat these as unsafe for automatic removal.
    files = _git(path, "ls-files", "-v", "-z")
    return any(item and (item[0].islower() or item[0] == "S") for item in files.split("\0"))


def _identity(path: Path) -> dict[str, Any]:
    head = _git(path, "rev-parse", "HEAD").strip()
    return {
        "name": path.name, "path": str(path),
        "branch": _git(path, "branch", "--show-current").strip() or None,
        "head_sha": head, "short_sha": head[:7],
    }


def list_worktrees(
    repo_root: str | Path, *, sessions: list[dict] | None = None,
) -> list[dict[str, Any]]:
    """Compare registered checkouts to one snapshot of the project's HEAD."""
    paths = _checkouts(repo_root)
    if not paths:
        return []
    base_ref = _git(Path(repo_root), "rev-parse", "HEAD").strip()
    # The directory supplies newest sessions first. Prefer any live match
    # over history for the same checkout, even if the live row is older.
    by_path = {}
    for session in sessions or ():
        location = session.get("worktree_path") or session.get("cwd")
        if location:
            key = Path(location)
            if key not in by_path or (session.get("state") in _ACTIVE
                                      and by_path[key].get("state") not in _ACTIVE):
                by_path[key] = session

    rows = []
    for path in paths:
        info = _identity(path)
        behind, ahead = _git(path, "rev-list", "--left-right", "--count",
                             f"{base_ref}...{info['head_sha']}", "--").split()
        status = _status(path)
        lines = status.splitlines()
        session = by_path.get(path, {})
        rows.append({
            **info, "ahead": int(ahead), "behind": int(behind), "dirty": bool(status),
            "changed_files": sum(not line.startswith(("?? ", "!! ")) for line in lines),
            "untracked_files": sum(line.startswith("?? ") for line in lines),
            "session_id": session.get("id"), "session_state": session.get("state"),
            "orphaned": sessions is not None and session.get("state") not in _ACTIVE,
        })
    return rows


def _patch(path: Path, base: str, limit: int) -> tuple[str, bool]:
    # WorktreeManager._git captures all stdout. Keep its isolation here while
    # reading only one byte beyond the requested preview, even for huge diffs.
    env = {"PATH": os.environ.get("PATH", os.defpath),
           "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    command = ["git", "-C", str(path), "-c", "core.hooksPath=" + os.devnull,
               *_DIFF, "--patch", base, "--"]
    with subprocess.Popen(command, env=env, shell=False, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as git:
        data = git.stdout.read(limit + 1)
        if len(data) > limit:
            git.kill()
        elif git.wait():
            raise RuntimeError("Git diff failed.")
    # Replace malformed input inside the preview. Only discard a partial
    # codepoint at its byte boundary, including after replacement expands it.
    data = data.decode("utf-8", errors="replace").encode("utf-8")
    return data[:limit].decode("utf-8", errors="ignore"), len(data) > limit


def inspect_worktree(
    repo_root: str | Path, worktree_path: str | Path, *, max_diff_bytes: int = 65536,
) -> dict[str, Any]:
    """Show worker commits and tracked edits since the common ancestor."""
    if type(max_diff_bytes) is not int or max_diff_bytes < 0:
        raise ValueError("max_diff_bytes must be a non-negative integer.")
    root = _manager._root(repo_root)
    path = _checkout(root, worktree_path)
    base_ref = _git(root, "rev-parse", "HEAD").strip()
    status = _status(path)
    info = _identity(path)
    head = info["head_sha"]
    base = _git(path, "merge-base", base_ref, head).strip()
    log = _git(path, "log", "--no-show-signature", "--format=%H%x00%cI%x00%s",
               f"{base_ref}..{head}", "--")
    commits = []
    for line in log.split("\n"):
        if line:
            sha, timestamp, subject = line.split("\0", 2)
            commits.append({"sha": sha, "short_sha": sha[:7],
                            "subject": subject, "timestamp": timestamp})
    stat = _git(path, *_DIFF, "--stat", base, "--")
    stat += "".join(line for line in status.splitlines(keepends=True) if line.startswith("?? "))
    patch, truncated = _patch(path, base, max_diff_bytes)
    return {
        **info, "base_ref": base_ref, "ahead": len(commits), "dirty": bool(status),
        "status_short": status, "diff_stat": stat,
        "commits": commits, "patch": patch, "patch_truncated": truncated,
    }


def remove_worktree(
    repo_root: str | Path, worktree_path: str | Path, *, force: bool = False,
) -> None:
    """Leave the branch intact, using Orbit's registration and dirty checks."""
    root = _manager._root(repo_root)
    path = _checkout(root, worktree_path)
    if force is False and _masked_files(path):
        raise RuntimeError("Git index flags can hide edits. Explicit force required for removal.")
    _manager.remove_worktree(root, path, force=force)


def prune_clean_orphans(
    repo_root: str | Path, *, active_paths: Sequence[str] = (), dry_run: bool = True,
) -> dict[str, Any]:
    """Report absolute paths and recheck cleanliness before each removal."""
    if type(dry_run) is not bool:
        raise ValueError("dry_run must be a boolean.")
    if isinstance(active_paths, (str, bytes)):
        raise ValueError("Expected a sequence of active paths.")
    active = {Path(p).resolve() for p in active_paths}
    candidates, removed, skipped_dirty = [], [], []
    for path in _checkouts(repo_root):
        if path in active:
            continue
        if _status(path) or _masked_files(path):
            skipped_dirty.append(str(path))
            continue
        if not dry_run:
            try:
                remove_worktree(repo_root, path)
            except RuntimeError:
                # A worker may write between discovery and the manager's guard.
                if not (_status(path) or _masked_files(path)):
                    raise
                skipped_dirty.append(str(path))
                continue
            removed.append(str(path))
        candidates.append(str(path))
    return {"dry_run": dry_run, "candidates": candidates,
            "removed": removed, "skipped_dirty": skipped_dirty}
