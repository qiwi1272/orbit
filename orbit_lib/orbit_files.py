"""Read-only project and registered worktree browsing on Linux."""
from __future__ import annotations

import codecs
from contextlib import contextmanager
import errno
import heapq
import importlib.util
import os
from pathlib import Path, PureWindowsPath
import stat
import subprocess
import sys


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


worktrees = sibling("orbit_worktrees")
batch = sibling("orbit_batch")
DEFAULT_MAX_ENTRIES = 200
DEFAULT_MAX_PREVIEW_BYTES = 65536
DEFAULT_MAX_PREVIEW_LINES = 400
MAX_IMAGE_BYTES = 8 * 1024 * 1024
IMAGE_MEDIA_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif",
}
_IMAGE_HEADER_BYTES = 12  # WebP has the longest signature.
_SENSITIVE = {".env", "id_rsa", "id_ed25519", "credentials.json",
              "gcp-sa.json", "google.env", ".git-credentials"}
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".token")


def _limit(name: str, value: int) -> None:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer.")


@contextmanager
def _directory(path: Path, parent: int | None = None):
    """Pin every component, including ancestors of the absolute project root."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor or ".", flags, dir_fd=parent)
    try:
        for part in path.parts:
            if part == path.anchor:
                continue
            try:
                child = os.open(part, flags, dir_fd=fd)
            except NotADirectoryError:
                raise ValueError("Expected a directory without symlinks.") from None
            except FileNotFoundError:
                if parent is None:
                    raise ValueError("Expected an existing project root.") from None
                raise
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _project(root: Path | str):
    if not isinstance(root, (Path, str)) or "\0" in str(root):
        raise ValueError("Expected an absolute project root.")
    base = Path(root)
    if not base.is_absolute() or ".." in base.parts or ".git" in base.parts:
        raise ValueError("Expected an absolute project root outside Git metadata.")
    with _directory(base) as fd:
        yield base, fd


def resolve_scoped_root(project_root: Path | str, *, worktree: str | None = None) -> Path:
    """Choose the project itself or a registered, direct Orbit checkout."""
    with _project(project_root) as (base, _):
        if worktree is None:
            return base
        if not isinstance(worktree, str):
            raise ValueError("Expected a worktree name.")
        manager = worktrees._manager
        name = manager._key(worktree)
        try:
            return worktrees._checkout(base, base / manager.directory / name)
        except RuntimeError:
            raise ValueError("Expected a registered Orbit checkout.") from None


def _relative(rel_path: str) -> Path:
    if not isinstance(rel_path, str) or "\0" in rel_path or "\\" in rel_path:
        raise ValueError("Expected a relative POSIX path.")
    path = Path(rel_path)
    if (path.is_absolute() or PureWindowsPath(str(path)).is_absolute()
            or ".." in path.parts or ".git" in path.parts):
        raise ValueError("Invalid project path.")
    return path


@contextmanager
def _target(root: Path | str, path: Path):
    with _project(root) as (base, project), _directory(path.parent, project) as parent:
        info = os.stat(path.name or ".", dir_fd=parent, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("Symlinks cannot be followed.")
        yield base / path, parent, info


def resolve_scoped_path(root: Path | str, rel_path: str = "") -> Path:
    """Validate an existing path. Readers recheck it using pinned directories."""
    with _target(root, _relative(rel_path)) as (path, _, _):
        return path


def _git_status(project: int, path: str, entries: list[dict]) -> dict[str, str]:
    """Best-effort porcelain XY markers, keyed by visible project-relative path."""
    if not entries:
        return {}
    env = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
           "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1"}

    def git(*args):
        # Start in the pinned checkout and never search a parent repository.
        return subprocess.run(
            ["git", "--git-dir=.git", "--work-tree=.", "--literal-pathspecs",
             "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false", *args],
            cwd=f"/proc/self/fd/{project}", pass_fds=(project,), env=env, shell=False,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=3,
        )

    try:
        mode = os.stat(".git", dir_fd=project, follow_symlinks=False).st_mode
        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            return {}
        # Even status can run a repository's configured clean filters.
        filters = git("config", "--name-only", "--get-regexp", r"^filter\..*\.(clean|process)$")
        if filters.returncode != 1:
            return {}
        result = git("status", "--porcelain=v1", "-z", "--untracked-files=normal",
                     "--ignore-submodules=all", "--", *(row["path"] for row in entries))
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode:
        return {}

    markers = {}
    prefix = path + "/" if path else ""
    records = iter(os.fsdecode(result.stdout).split("\0"))
    for record in records:
        if not record:
            continue
        marker = record[:2].strip()
        if "R" in marker or "C" in marker:
            next(records, None)  # -z reports the original name after the destination.
        name = record[3:].removeprefix(prefix).partition("/")[0]
        markers.setdefault(prefix + name, marker)
    return markers


def _entries(directory: int, path: Path, include_hidden: bool):
    with os.scandir(directory) as children:
        for child in children:
            if not include_hidden and child.name.startswith("."):
                continue
            try:
                info = child.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode):
                kind = "dir"
            elif stat.S_ISREG(info.st_mode):
                kind = "file"
            elif stat.S_ISLNK(info.st_mode):
                kind = "symlink"
            else:
                continue
            yield {"name": child.name, "path": str(path / child.name), "kind": kind,
                   "size": info.st_size, "mtime": info.st_mtime, "git_status": None}


def list_directory(
    root: Path | str, rel_path: str = "", *, include_hidden: bool = False,
    limit: int = DEFAULT_MAX_ENTRIES,
) -> dict:
    """List a bounded, directories-first page without dereferencing any entry."""
    _limit("limit", limit)
    if type(include_hidden) is not bool:
        raise ValueError("include_hidden must be a boolean.")
    path = _relative(rel_path)
    normalized = "/".join(path.parts)
    with _project(root) as (base, project), _directory(path, project) as directory:
        rows = heapq.nsmallest(
            limit + 1, _entries(directory, path, include_hidden),
            key=lambda row: (row["kind"] != "dir", row["name"].casefold(), row["name"]),
        )
        truncated = len(rows) > limit
        if truncated:
            rows.pop()
        markers = _git_status(project, normalized, rows)
        for row in rows:
            row["git_status"] = markers.get(row["path"])
    return {"root": str(base), "path": normalized, "entries": rows, "truncated": truncated}


def _preview_path(rel_path: str) -> tuple[Path, str | None]:
    path = _relative(rel_path)
    name = path.name.casefold()
    media_type = IMAGE_MEDIA_TYPES.get(path.suffix.lower())
    # Block all .env* images while preserving text previews such as .environment.
    env_prefix = ".env" if media_type else ".env."
    if name in _SENSITIVE or name.startswith(env_prefix) or name.endswith(_SENSITIVE_SUFFIXES):
        raise PermissionError("Sensitive file preview blocked.")
    return path, media_type


@contextmanager
def _regular_file(root: Path | str, path: Path):
    """Open the inspected regular file relative to its pinned parent."""
    with _target(root, path) as (_, parent, before):
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("Expected a regular file.")
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError("Symlinks cannot be followed.") from None
            raise
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not os.path.samestat(before, info):
                raise ValueError("Expected an unchanged regular file.")
            yield fd, info
        finally:
            os.close(fd)


def _matches_image(data: bytes, media_type: str | None) -> bool:
    if media_type == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if media_type == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if media_type == "image/webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if media_type == "image/gif":
        return data[:6] in (b"GIF87a", b"GIF89a")
    return False


def read_file_image(
    root: Path | str, rel_path: str, *, max_bytes: int = MAX_IMAGE_BYTES,
) -> dict:
    """Read a bounded raster image whose signature matches its extension."""
    _limit("max_bytes", max_bytes)
    max_bytes = min(max_bytes, MAX_IMAGE_BYTES)
    path, media_type = _preview_path(rel_path)
    if media_type is None:
        raise ValueError("Unsupported or invalid image file.")
    with _regular_file(root, path) as (fd, info):
        if info.st_size > max_bytes:
            raise ValueError("Image exceeds the size limit.")
        chunks = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) != info.st_size:
            raise ValueError("Image size changed during read.")
    if not _matches_image(data, media_type):
        raise ValueError("Unsupported or invalid image file.")
    return {"path": str(path), "size": info.st_size, "media_type": media_type, "data": data}


def read_file_preview(
    root: Path | str, rel_path: str, *, max_bytes: int = DEFAULT_MAX_PREVIEW_BYTES,
    max_lines: int = DEFAULT_MAX_PREVIEW_LINES, redact: bool = True,
) -> dict:
    """Preview a regular file, bounding input before decoding and masking values."""
    _limit("max_bytes", max_bytes)
    _limit("max_lines", max_lines)
    if type(redact) is not bool:
        raise ValueError("redact must be a boolean.")
    path, media_type = _preview_path(rel_path)
    with _regular_file(root, path) as (fd, info):
        # A small text preview budget must not truncate the image signature.
        limit = max(max_bytes, _IMAGE_HEADER_BYTES) if media_type else max_bytes
        data = os.read(fd, min(limit, info.st_size))

    image = info.st_size <= MAX_IMAGE_BYTES and _matches_image(data, media_type)
    data = data[:max_bytes]
    truncated = len(data) < info.st_size
    binary = b"\0" in data
    content = None
    if not binary:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        lines = decoder.decode(data, final=not truncated).splitlines(keepends=True)
        truncated = truncated or len(lines) > max_lines
        content = "".join(lines[:max_lines])
        if redact:
            # Complete a dangling escape at the byte cutoff so a partial
            # quoted assignment still matches. Strip the pad if it survived.
            content = batch.redact_summary(content + " ").removesuffix(" ")
        # Invalid UTF-8 and redaction placeholders can expand a short prefix.
        encoded = content.encode("utf-8")
        if len(encoded) > max_bytes:
            content = encoded[:max_bytes].decode("utf-8", errors="ignore")
            truncated = True
    return {"path": str(path), "size": info.st_size, "binary": binary, "image": image,
            "truncated": truncated, "lines": len(content.splitlines()) if content else 0,
            "content": content}
