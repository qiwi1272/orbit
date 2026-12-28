"""Parse wave ownership, prepare worker checkouts and land audited commits."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import suppress
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from typing import Any


def _owned_path(value: str) -> str:
    if not isinstance(value, str) or "\0" in value:
        raise ValueError("Expected a relative file path.")
    name = value.strip().replace("\\", "/")
    path = PurePosixPath(name)
    if not path.parts or path.is_absolute() or ".." in path.parts or re.match(r"^[A-Za-z]:", name):
        raise ValueError("Owned files must be non-empty relative paths without traversal.")
    return path.as_posix()


def _cell(text: str) -> str:
    text = re.sub(r"^__(.+)__$", r"\1", text.strip())
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    return text.replace("`", "").strip()


def parse_contract_ownership(markdown_text: str) -> list[dict[str, Any]]:
    """Read ownership rows by column name, allowing contracts without sessions."""
    required = {"worker", "title", "branch", "owned files"}
    assignments = []
    columns = None
    for line in markdown_text.splitlines():
        if "|" not in line:
            columns = None
            continue
        content = line.strip().removeprefix("|").removesuffix("|")
        cells = [_cell(c.replace(r"\|", "|")) for c in re.split(r"(?<!\\)\|", content)]
        if columns is None:
            names = [c.lower() for c in cells]
            if required.issubset(names):
                columns = names
            continue
        if all(re.fullmatch(r":?-+:?", c) for c in cells):
            continue
        if len(cells) != len(columns):
            raise ValueError("Malformed ownership table row.")
        row = dict(zip(columns, cells))
        session = re.fullmatch(r"#?([0-9]+)", row.get("session", ""))
        assignments.append({
            "worker": row["worker"], "title": row["title"],
            "session_id": int(session[1]) if session else None, "branch": row["branch"],
            "owned_files": [_owned_path(name) for name in row["owned files"].split(",")],
        })
    return assignments


def _check_branch(branch: str) -> None:
    if (not isinstance(branch, str) or not branch or branch in ("HEAD", "@")
            or branch.startswith("-") or branch.endswith(".") or ".." in branch or "@{" in branch
            or any(not ch.isprintable() or ch in " ~^:?*[\\" for ch in branch)
            or any(not part or part.startswith(".") or part.endswith(".lock")
                   for part in branch.split("/"))):
        raise ValueError("Invalid worker branch name.")


def validate_assignments(assignments: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Copy and normalize assignments before invoking Git."""
    if not isinstance(assignments, Sequence) or isinstance(assignments, (str, bytes)):
        raise ValueError("Expected a sequence of worker assignments.")
    result = []
    branches = set()
    owned = set()
    for assignment in assignments:
        if not isinstance(assignment, Mapping):
            raise ValueError("Expected a worker assignment.")
        row = dict(assignment)
        for key in ("worker", "title"):
            if not isinstance(row.get(key), str) or not row[key].strip():
                raise ValueError(f"Expected a non-empty {key}.")
            row[key] = row[key].strip()
        branch = row.get("branch")
        _check_branch(branch)
        if branch in branches:
            raise ValueError("Duplicate worker branch.")
        branches.add(branch)
        files = row.get("owned_files")
        if not isinstance(files, Sequence) or isinstance(files, (str, bytes)) or not files:
            raise ValueError("Expected a non-empty sequence of owned files.")
        paths = list(dict.fromkeys(_owned_path(name) for name in files))
        if not owned.isdisjoint(paths):
            raise ValueError("Owned files overlap between workers.")
        owned.update(paths)
        row["owned_files"] = paths
        result.append(row)
    return result


def _git(root: Path, *args: str) -> str:
    # Keep Git identity and signing paths for cherry-picks, without inheriting Orbit
    # credentials, GIT_DIR, GIT_INDEX_FILE or an alternate working tree.
    allowed = ("PATH", "HOME", "XDG_CONFIG_HOME", "SSH_AUTH_SOCK", "GNUPGHOME")
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env.update(LC_ALL="C", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    result = subprocess.run(
        ["git", "-C", str(root), "-c", "core.hooksPath=" + os.devnull, *args],
        shell=False, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode:
        raise RuntimeError(f"Git {args[0]} failed.")
    return os.fsdecode(result.stdout)


def _commit(root: Path, ref: str) -> str:
    if not isinstance(ref, str) or not ref.strip() or ref.startswith("-") or "\0" in ref:
        raise ValueError("Invalid Git reference.")
    return _git(root, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").strip()


def _checkout(location: str | Path) -> Path:
    if not isinstance(location, (str, Path)) or not location:
        raise ValueError("Expected a worktree path.")
    path = Path(location).resolve()
    # Git -C would otherwise silently operate on a parent checkout.
    if not path.is_dir() or not (path / ".git").exists():
        raise ValueError("Expected an existing Git worktree directory.")
    return path


def _common_dir(path: Path) -> Path:
    return (path / _git(path, "rev-parse", "--git-common-dir").rstrip("\n")).resolve()


def _dirty(path: Path) -> bool:
    return bool(_git(path, "status", "--porcelain", "--untracked-files=normal"))


def prepare_wave_branches(
    repo_root: str | Path, assignments: Sequence[Mapping[str, Any]], *,
    base_ref: str = "HEAD", dry_run: bool = False,
) -> dict[str, Any]:
    """Preflight all checkouts before switching any of them to the common base."""
    if type(dry_run) is not bool:
        raise ValueError("dry_run must be a boolean.")
    rows = validate_assignments(assignments)
    root = _checkout(repo_root)
    base_sha = _commit(root, base_ref)
    project = _common_dir(root)
    seen = set()
    prepared = []
    for row in rows:
        path = _checkout(row.get("worktree_path"))
        if _common_dir(path) != project:
            raise ValueError("Worktree belongs to another repository.")
        if path in seen:
            raise ValueError("Duplicate worktree path.")
        seen.add(path)
        if _dirty(path):
            raise ValueError("Worker worktree is dirty.")
        prepared.append({"worker": row["worker"], "branch": row["branch"],
                         "worktree_path": str(path), "switched": False})
    if not dry_run:
        for item in prepared:
            # HEAD in a worker can differ from HEAD in the coordinator checkout.
            _git(Path(item["worktree_path"]), "switch", "-C", item["branch"], base_sha)
            item["switched"] = True
    return {"base_ref": base_ref, "base_sha": base_sha, "dry_run": dry_run, "prepared": prepared}


def audit_wave_commits(
    repo_root: str | Path, assignments: Sequence[Mapping[str, Any]], *, base_ref: str = "HEAD",
) -> dict[str, Any]:
    """Report newest-first commits and net file changes since each merge base."""
    rows = validate_assignments(assignments)
    root = _checkout(repo_root)
    base_sha = _commit(root, base_ref)
    workers = []
    for row in rows:
        # Pin the tip so the plan and the ownership check cover the same tree.
        tip = _commit(root, "refs/heads/" + row["branch"])
        commits = _git(root, "log", "--no-show-signature", "--format=%H",
                       f"{base_sha}..{tip}", "--").splitlines()
        # A rename must account for both paths. NUL framing keeps names literal.
        names = _git(root, "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff",
                     "--no-textconv", f"{base_sha}...{tip}", "--")
        changed = [name for name in names.split("\0") if name]
        owned = set(row["owned_files"])
        location = row.get("worktree_path")
        dirty = bool(location and Path(location).exists() and _dirty(_checkout(location)))
        workers.append({
            "worker": row["worker"], "branch": row["branch"], "commits": commits,
            "changed_files": changed, "violations": [name for name in changed if name not in owned],
            "empty": not commits, "dirty": dirty,
        })
    ok = not any(w["violations"] or w["empty"] or w["dirty"] for w in workers)
    return {"ok": ok, "base_ref": base_ref, "base_sha": base_sha, "workers": workers}


def cherry_pick_wave(
    repo_root: str | Path, assignments: Sequence[Mapping[str, Any]], *,
    base_ref: str = "HEAD", dry_run: bool = True, no_gpg_sign: bool = False,
) -> dict[str, Any]:
    """Apply the audited SHAs in worker order or roll the entire wave back."""
    if type(dry_run) is not bool:
        raise ValueError("dry_run must be a boolean.")
    if type(no_gpg_sign) is not bool:
        raise ValueError("no_gpg_sign must be a boolean.")
    audit = audit_wave_commits(repo_root, assignments, base_ref=base_ref)
    if not audit["ok"]:
        flags = [flag for flag in ("violations", "empty", "dirty")
                 if any(worker[flag] for worker in audit["workers"])]
        raise ValueError("Wave audit failed (" + ", ".join(flags) + ").")
    root = _checkout(repo_root)
    if not dry_run:
        if _dirty(root):
            raise ValueError("Repository worktree is dirty.")
        # A paused sequence can have a clean index. Never abort someone else's work.
        git_dir = Path(_git(root, "rev-parse", "--absolute-git-dir").rstrip("\n"))
        markers = ("CHERRY_PICK_HEAD", "MERGE_HEAD", "REVERT_HEAD", "sequencer",
                   "rebase-apply", "rebase-merge")
        if any((git_dir / marker).exists() for marker in markers):
            raise ValueError("Another Git operation is in progress.")
    orig_head = _commit(root, "HEAD")
    planned = [sha for worker in audit["workers"] for sha in reversed(worker["commits"])]
    result = {
        "ok": True, "dry_run": dry_run, "orig_head": orig_head, "planned": planned,
        "landed": [], "aborted": False, "rolled_back_to": None, "failed_commit": None,
    }
    if dry_run:
        return result
    signing_config = ("-c", "commit.gpgsign=false") if no_gpg_sign else ()
    for sha in planned:
        try:
            _git(root, *signing_config, "cherry-pick", sha)
        except (RuntimeError, OSError):
            with suppress(RuntimeError, OSError):
                _git(root, "cherry-pick", "--abort")
            _git(root, "reset", "--hard", orig_head)
            result.update(ok=False, aborted=True, rolled_back_to=orig_head, failed_commit=sha)
            return result
    result["landed"] = planned.copy()
    return result


def format_wave_audit(audit: Mapping[str, Any]) -> str:
    """Render concise worker counts and actionable audit failures."""
    status = "OK" if audit["ok"] else "FAIL"
    lines = [f"Wave audit [{status}] {audit['base_ref']} ({audit['base_sha'][:12]})"]
    for worker in audit["workers"]:
        count = len(worker["commits"])
        line = f"{worker['worker']} ({worker['branch']}) {count} commit{'s' if count != 1 else ''}"
        for flag in ("empty", "dirty"):
            if worker[flag]:
                line += f" [{flag}]"
        if worker["violations"]:
            names = (name if name.isprintable() else repr(name) for name in worker["violations"])
            line += " [violations] " + ", ".join(names)
        lines.append(line)
    return "\n".join(lines)
