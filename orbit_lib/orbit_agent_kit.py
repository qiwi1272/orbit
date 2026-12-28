"""Build a coordinator briefing and install or verify Orbit's local agent kit."""
from __future__ import annotations

import argparse
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import stat
import sys


SCHEMA_VERSION = 1
DEFAULT_BIN_DIR = Path.home() / ".local" / "bin"
DEFAULT_SKILL_DIRS = (Path.home() / ".agents" / "skills" / "orbit",
                      Path.home() / ".codex" / "skills" / "orbit")
DEFAULT_AGENTS_MD = (Path.home() / ".codex" / "AGENTS.md",)
MARKER_START = "<!-- orbit:coordinator:start -->"
MARKER_END = "<!-- orbit:coordinator:end -->"
_BLOCK = "\n".join((
    MARKER_START,
    "When `ORBIT_DAEMON_URL` is set and coordinating workers or handing off across "
    "`local`/`dev`, load the `orbit` skill and run `orbit-ctl context`.",
    "Workers only post handoffs when instructed, always with explicit `--group` and "
    "`--session`. Never spawn or kill peers as a worker.",
    MARKER_END,
)).encode("utf-8")
_ROOT = Path(__file__).resolve().parent.parent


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


# Only project public fields. Also guard free text where diagnostics can echo
# the value of a credential without its key, or include a complete header.
_SECRET = re.compile(
    r"token|secret|password|passwd|passphrase|private[ _-]?key|api[ _-]?key|"
    r"authorization|bearer|cookie|credential|mnemonic|seed|access[ _-]?key", re.I,
)
_CREDENTIAL = re.compile(
    rf"(?:{_SECRET.pattern})[\w.-]*[\"']?\s*[:=]|ORBIT_TOKEN|\b(?:Bearer|Basic)\s+\S+"
    r"|--(?:token|secret|password|api-key)\s+|[0-9a-f]{64,}|\b(?:sk-|gh[pousr]_|github_pat_)\S+"
    r"|-----BEGIN [^-]*PRIVATE KEY|://[^/\s]*@|https?://\S*[?#]", re.I,
)
_REDACTED = "[redacted]"


def _redactor(*sources):
    values = set()

    def collect(obj):
        if isinstance(obj, Mapping):
            for key, value in obj.items():
                if isinstance(value, str) and value and _SECRET.search(str(key)):
                    values.add(value)
                elif isinstance(value, (dict, list)):
                    collect(value)
        elif isinstance(obj, list):
            for item in obj:
                collect(item)

    for source in sources:
        collect(source)

    def clean(text):
        if not isinstance(text, str):
            return None
        if not text.isprintable() or _CREDENTIAL.search(text) or any(v in text for v in values):
            return _REDACTED
        return text

    return clean


def _number(value, maximum=2**63 - 1):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
        value = int(value)
    return value if type(value) is int and 0 < value <= maximum else None


def _remote_rows(remotes, clean):
    if not remotes:
        return []
    service = sibling("orbit_remotes")
    rows = []
    for item in remotes:
        if not isinstance(item, dict):
            continue
        name = clean(item.get("name"))
        if not name or not service.PROFILE_NAME_RE.fullmatch(name):
            continue
        host = clean(item.get("ssh_host"))
        if host and not service.SSH_HOST_RE.fullmatch(host):
            host = None
        row = {"name": name, "url": clean(item.get("url")) or _REDACTED,
               "ssh_host": host, "local_port": _number(item.get("local_port"), 65535),
               "remote_port": _number(item.get("remote_port", 4780), 65535)}
        command = None
        if host and row["local_port"]:
            # Rebuild the preview from validated fields. Never relay a supplied command.
            try:
                argv = service.build_ssh_tunnel_argv(
                    dict(row, use_mullvad_exclude=item.get("use_mullvad_exclude", False)),
                    ssh_bin="ssh", mullvad_bin="mullvad-exclude",
                )
                command = shlex.join(argv)
            except ValueError:
                pass
        rows.append(dict(row, ssh_command=command))
    return rows


def _commands(target, session, remotes):
    base = ["orbit-ctl"]
    if target["profile"]:
        base += ["--profile", target["profile"]]
    elif target["url"] != "http://127.0.0.1:4780":
        base += ["--url", target["url"]]

    def hint(*args):
        return shlex.join([*base, *args])

    group, project, author = (session[key] for key in ("group_id", "project_id", "session_id"))
    scope = ["--group", str(group)] if group else (["--project", str(project)] if project else [])
    # Missing IDs must be filled in explicitly before a handoff can be posted.
    board = ["--group", str(group or "GROUP_ID"), "--session", str(author or "SESSION_ID")]
    wait_scope = ["--session", str(author)] if author and not group else board[:2]
    return {
        "status": hint("status", *scope),
        "shared": hint("shared"),
        "spawn_codex_shared": hint("spawn", "--harness", "codex", *scope, "--worktree"),
        "board_handoff": hint("board", *board, "--kind", "handoff", "--post", "Handoff summary"),
        "wait_handoffs": hint("wait", *wait_scope, "--kind", "handoff", "--distinct-sessions",
                              "--after-id", "0", "--count", "1"),
        "fleet": hint("fleet"),
        "remote_context": shlex.join(["orbit-ctl", "--profile", remotes[0]["name"], "context"])
                          if remotes else None,
    }


def build_context(
    *, url: str, profile: str | None = None, env: Mapping[str, str] | None = None,
    capabilities: dict | None = None, shared: dict | None = None, group: dict | None = None,
    remotes: list[dict] | None = None, reachable: bool = True, error: str | None = None,
) -> dict:
    """Project daemon responses and local session hints without contacting a daemon."""
    env = os.environ if env is None else env
    clean = _redactor(env, capabilities, shared, group, remotes)
    capabilities = capabilities or {}
    if shared is None:
        shared = capabilities.get("shared_servers")
    if not isinstance(shared, dict):
        shared = {}
    group = group or {}
    if isinstance(group.get("group"), dict):
        group = group["group"]

    def strings(items):
        return [clean(s) for s in items if isinstance(s, str)] if isinstance(items, list) else []

    def summary(row, keys):
        if not isinstance(row, dict):
            return None
        return {k: clean(v) if isinstance(v, str) else v for k, v in row.items()
                if k in keys and (v is None or type(v) in (str, int, bool))}

    target = {"url": clean(url), "profile": clean(profile),
              "features": strings(capabilities.get("features"))}
    for key in ("daemon_id", "version", "role", "bind_mode"):
        target[key] = clean(capabilities.get(key))
    session = {
        "project_id": _number(group.get("project_id")) or _number(env.get("ORBIT_PROJECT_ID")),
        "group_id": _number(group.get("group_id", group.get("id"))) or _number(env.get("ORBIT_GROUP_ID")),
        "group_name": clean(group.get("group_name", group.get("name"))),
        "session_id": _number(env.get("ORBIT_SESSION_ID")),
        "orbit_ctl": clean(env.get("ORBIT_CTL")),
    }
    server = ("available", "running", "status", "error")
    config = ("model", "model_reasoning_effort")
    capacity = ("mem_available_mb", "host_headroom_mb", "per_worker_mb", "recommended_max_workers",
                "active_workers", "headroom_workers", "mode")
    profiles = shared.get("profiles")
    servers = {
        "codex": summary(shared.get("codex"), server + ("cli_version", "app_server_version", "backend")),
        "agy": summary(shared.get("agy"), server),
        "capacity": summary(shared.get("capacity"), capacity),
        "default_config": summary(shared.get("default_config"), config),
        "profiles": [summary(p, ("name", *config)) for p in profiles
                     if isinstance(p, dict) and isinstance(p.get("name"), str) and p["name"]]
                    if isinstance(profiles, list) else [],
        "warnings": strings(shared.get("warnings")),
    }
    rows = _remote_rows(remotes, clean)
    return {"schema": SCHEMA_VERSION, "reachable": bool(reachable), "error": clean(error),
            "target": target, "session": session, "shared": servers, "remotes": rows,
            "commands": _commands(target, session, rows)}


def format_context(ctx: dict) -> str:
    """Render only the public briefing, including recovery hints while offline."""
    target, session, shared = ctx["target"], ctx["session"], ctx["shared"]
    state = "reachable" if ctx["reachable"] else "offline"
    lines = [f"Orbit {target['profile'] or 'local'}  {target['url']}  [{state}]"]
    if ctx["error"]:
        lines.append(f"  {ctx['error']}")
    lines.append("  " + "  ".join(f"{k}={target[k] or '?'}" for k in
                                  ("daemon_id", "version", "role", "bind_mode")))
    name = f" ({session['group_name']})" if session["group_name"] else ""
    lines.append(f"Project {session['project_id'] or '?'}  Group {session['group_id'] or '?'}{name}  "
                 f"Session {session['session_id'] or '?'}")
    if session["orbit_ctl"]:
        lines.append(f"  {session['orbit_ctl']}")
    capacity = shared["capacity"] or {}
    codex, agy = shared["codex"] or {}, shared["agy"] or {}
    lines.append(f"Shared  codex={codex.get('status', '?')}  agy={agy.get('status', '?')}  "
                 f"mode={capacity.get('mode', '?')}  active={capacity.get('active_workers', '?')}  "
                 f"headroom={capacity.get('headroom_workers', '?')}")
    config = shared["default_config"] or {}
    if config or shared["profiles"]:
        names = ", ".join(p["name"] for p in shared["profiles"] if p.get("name"))
        lines.append(f"  model={config.get('model') or '?'}  "
                     f"effort={config.get('model_reasoning_effort') or '?'}  profiles={names or '-'}")
    lines.extend(f"  Warning  {warning}" for warning in shared["warnings"])
    for row in ctx["remotes"]:
        lines.append(f"Remote {row['name']}  {row['url']}")
        if row["ssh_command"]:
            lines.append(f"  {row['ssh_command']}")
    lines.append("Commands")
    lines.extend("  " + cmd for cmd in ctx["commands"].values() if cmd)
    return "\n".join(lines)


def _path(value: Path | str) -> Path:
    try:
        path = Path(value).expanduser()
    except RuntimeError:
        raise ValueError("Unable to expand kit path.") from None
    if ".." in path.parts:
        raise ValueError("Parent traversal is not allowed in kit paths.")
    # Do not resolve links, even in an ancestor. Each component is checked on open.
    return Path("/", *path.absolute().parts[1:])


@contextmanager
def _directory(path: Path, *, parent: int | None = None, create: bool = False,
               private: bool = False) -> Iterator[int]:
    """Walk from the root or a pinned directory. Never chmod existing ancestors."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor or ".", flags, dir_fd=parent)
    try:
        for index, part in enumerate(path.parts):
            if part == path.anchor:
                continue
            managed = private and (parent is not None or index == len(path.parts) - 1)
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o700, dir_fd=fd)
                child = os.open(part, flags, dir_fd=fd)
                managed = True
            except NotADirectoryError:
                raise PermissionError("Expected a directory without symlinks.") from None
            os.close(fd)
            fd = child
            if managed and stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
                os.fchmod(fd, 0o700)
        yield fd
    finally:
        os.close(fd)


def _regular(directory: int, name: str) -> None:
    if not stat.S_ISREG(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
        raise PermissionError("Expected a regular file without symlinks.")


def _read(directory: int, name: str) -> tuple[bytes, int]:
    _regular(directory, name)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            raise PermissionError("Expected a regular file.")
        return stream.read(), stat.S_IMODE(mode)


def _existing(path: Path) -> tuple[bytes | None, int | None]:
    try:
        with _directory(path.parent) as directory:
            return _read(directory, path.name)
    except FileNotFoundError:
        return None, None


def _write(directory: int, name: str, data: bytes, mode: int) -> None:
    """Publish through the same directory descriptor without truncating hard links."""
    temp = ".orbit-" + secrets.token_hex(12)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(temp, flags, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(fd, mode)
            os.fsync(fd)
        try:
            _regular(directory, name)
        except FileNotFoundError:
            pass
        os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
    except BaseException:
        os.unlink(temp, dir_fd=directory)
        raise


def _launcher(source_dir, bin_dir):
    ctl = _path(source_dir) / "orbit_ctl.py"
    with _directory(ctl.parent) as parent:
        _regular(parent, ctl.name)
    path = _path(DEFAULT_BIN_DIR if bin_dir is None else bin_dir) / "orbit-ctl"
    data = f'#!/usr/bin/env sh\nexec python3 -I {shlex.quote(str(ctl))} "$@"\n'.encode("utf-8")
    current, mode = _existing(path)
    status = "missing" if current is None else "ok" if (current, mode) == (data, 0o700) else "outdated"
    return path, ctl, data, status


def install_launcher(
    source_dir: Path | str, *, bin_dir: Path | str | None = None, dry_run: bool = False,
) -> dict:
    path, ctl, data, state = _launcher(source_dir, bin_dir)
    status = "unchanged"
    if state != "ok":
        status = "would_install" if dry_run else "installed"
        if not dry_run:
            with _directory(path.parent, create=True) as directory:
                _write(directory, path.name, data, 0o700)
    return {"path": str(path), "target": str(ctl), "sha256": hashlib.sha256(data).hexdigest(),
            "status": status}


def _walk(directory: int, prefix: Path = Path(), private: bool = True):
    """Yield relative paths and live parent descriptors without following any links."""
    private = private and stat.S_IMODE(os.fstat(directory).st_mode) == 0o700
    for name in sorted(os.listdir(directory)):
        path = prefix / name
        mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
        if stat.S_ISDIR(mode):
            with _directory(Path(name), parent=directory) as child:
                yield from _walk(child, path, private)
        elif stat.S_ISREG(mode):
            yield path, directory, private
        else:
            raise PermissionError("Skill trees must contain only directories and regular files.")


def _skill_source(source_dir):
    source = _path(source_dir) / "skills" / "orbit"
    with _directory(source) as directory:
        files = {path.as_posix(): _read(parent, path.name)[0]
                 for path, parent, _ in _walk(directory) if path.suffix == ".md"}
    # An incomplete source must never be interpreted as a request to empty a target.
    if "SKILL.md" not in files:
        raise FileNotFoundError("Orbit skill source is missing SKILL.md.")
    return source, files


def _check_disjoint(paths):
    for i, path in enumerate(paths):
        for other in paths[:i]:
            if path.is_relative_to(other) or other.is_relative_to(path):
                raise ValueError("Agent kit sources and destinations must not overlap.")


def _skill_targets(source, skill_dirs):
    targets = [_path(p) for p in (DEFAULT_SKILL_DIRS if skill_dirs is None else skill_dirs)]
    _check_disjoint([source, *targets])
    return targets


def _skill_state(target, files):
    missing, outdated, extra = set(files), [], []
    status = "missing"
    try:
        with _directory(target) as root:
            status = "ok"
            for path, parent, private in _walk(root):
                key = path.as_posix()
                if key not in files:
                    extra.append(key)
                    continue
                missing.remove(key)
                if not private or _read(parent, path.name) != (files[key], 0o600):
                    outdated.append(key)
            # A directory in place of a file, or vice versa, is unsafe to prune.
            for name in missing:
                _existing(target / name)
            if missing or outdated or extra:
                status = "outdated"
    except FileNotFoundError:
        if status != "missing":
            raise  # A partial scan is not a safe basis for pruning.
    return {"path": str(target), "status": status, "missing": sorted(missing),
            "outdated": sorted(outdated), "extra": sorted(extra)}


def install_skill(
    source_dir: Path | str, skill_dirs: Sequence[Path | str] | None = None, *, dry_run: bool = False,
) -> dict:
    source, files = _skill_source(source_dir)
    # Inspect all destinations, including stale files, before changing any of them.
    plans = [_skill_state(p, files) for p in _skill_targets(source, skill_dirs)]
    targets = []
    for plan in plans:
        written = sorted(plan["missing"] + plan["outdated"])
        removed = plan["extra"]
        status = "unchanged"
        if written or removed:
            status = "would_install" if dry_run else "installed"
            if not dry_run:
                with _directory(Path(plan["path"]), create=True, private=True) as root:
                    for key in written:
                        path = Path(key)
                        with _directory(path.parent, parent=root, create=True, private=True) as parent:
                            _write(parent, path.name, files[key], 0o600)
                    for key in removed:
                        path = Path(key)
                        with _directory(path.parent, parent=root) as parent:
                            _regular(parent, path.name)
                            os.unlink(path.name, dir_fd=parent)
        targets.append({"path": plan["path"], "status": status, "written": written, "removed": removed})
    return {"source": str(source), "files": {k: hashlib.sha256(v).hexdigest() for k, v in files.items()},
            "targets": targets}


def _with_trigger(data: bytes) -> bytes:
    start, end = MARKER_START.encode(), MARKER_END.encode()
    if start not in data and end not in data:
        separator = b"" if not data or data.endswith(b"\n") else b"\n"
        return data + separator + _BLOCK + b"\n"
    if data.count(start) != 1 or data.count(end) != 1 or data.index(start) > data.index(end):
        raise ValueError("Ambiguous Orbit coordinator markers in AGENTS.md.")
    return data[:data.index(start)] + _BLOCK + data[data.index(end) + len(end):]


def _agents_paths(paths):
    return [_path(p) for p in (DEFAULT_AGENTS_MD if paths is None else paths)]


def sync_agents_md(
    paths: Sequence[Path | str] | None = None, *, dry_run: bool = False,
) -> dict:
    paths = _agents_paths(paths)
    _check_disjoint(paths)
    plans = []
    for path in paths:
        current, _ = _existing(path)
        plans.append((path, current, _with_trigger(current or b"")))
    targets = []
    for path, current, updated in plans:
        status = "unchanged"
        if current != updated:
            if dry_run:
                status = "would_install" if current is None else "would_update"
            else:
                with _directory(path.parent, create=True) as parent:
                    _write(parent, path.name, updated, 0o600)
                status = "installed" if current is None else "updated"
        targets.append({"path": str(path), "status": status})
    return {"targets": targets}


def install_agent_kit(
    *, source_dir: Path | str | None = None, bin_dir: Path | str | None = None,
    skill_dirs: Sequence[Path | str] | None = None,
    agents_md_paths: Sequence[Path | str] | None = None,
    update_agents_md: bool = True, dry_run: bool = False,
) -> dict:
    source = _ROOT if source_dir is None else _path(source_dir)
    launcher = _path(DEFAULT_BIN_DIR if bin_dir is None else bin_dir) / "orbit-ctl"
    paths = _agents_paths(agents_md_paths) if update_agents_md else []
    skill_source = source / "skills" / "orbit"
    targets = _skill_targets(skill_source, skill_dirs)
    _check_disjoint([source / "orbit_ctl.py", skill_source, launcher, *paths, *targets])

    def install(preview):
        return {
            "schema": SCHEMA_VERSION, "dry_run": preview, "source_dir": str(source),
            "launcher": install_launcher(source, bin_dir=bin_dir, dry_run=preview),
            "skills": install_skill(source, targets, dry_run=preview),
            "agents_md": sync_agents_md(paths, dry_run=preview) if update_agents_md else None,
        }

    # Preflight the whole kit before publishing the first file. Each publisher
    # still checks the live target using no-follow directory descriptors.
    plan = install(True)
    return plan if dry_run else install(False)


def verify_agent_kit(
    *, source_dir: Path | str | None = None, bin_dir: Path | str | None = None,
    skill_dirs: Sequence[Path | str] | None = None,
    agents_md_paths: Sequence[Path | str] | None = None,
) -> dict:
    source = _ROOT if source_dir is None else _path(source_dir)
    path, _, _, status = _launcher(source, bin_dir)
    launcher = {"path": str(path), "status": status}
    root, files = _skill_source(source)
    skills = [_skill_state(p, files) for p in _skill_targets(root, skill_dirs)]
    agents = []
    for path in _agents_paths(agents_md_paths):
        current, _ = _existing(path)
        if current is None:
            status = "missing"
        else:
            try:
                status = "ok" if current == _with_trigger(current) else "outdated"
            except ValueError:
                status = "outdated"
        agents.append({"path": str(path), "status": status})
    return {"ok": all(row["status"] == "ok" for row in [launcher, *skills, *agents]),
            "launcher": launcher, "skills": skills, "agents_md": agents}


def _display(result):
    if "ok" in result:
        rows = [result["launcher"], *result["skills"], *result["agents_md"]]
    else:
        rows = [result["launcher"], *result["skills"]["targets"]]
        if result["agents_md"]:
            rows.extend(result["agents_md"]["targets"])
    return "\n".join(f"{row['status']:14} {row['path']}" for row in rows)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("command", nargs="?", choices=("status", "install"), default="status")
    parser.add_argument("--source-dir", type=Path)
    parser.add_argument("--bin-dir", type=Path)
    parser.add_argument("--skill-dir", type=Path, action="append", help="dedicated Orbit skill directory")
    parser.add_argument("--agents-md", type=Path, action="append")
    parser.add_argument("--no-agents-md", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    options = dict(source_dir=args.source_dir, bin_dir=args.bin_dir, skill_dirs=args.skill_dir,
                   agents_md_paths=[] if args.no_agents_md else args.agents_md)
    try:
        if args.command == "install":
            result = install_agent_kit(**options, update_agents_md=not args.no_agents_md,
                                       dry_run=args.dry_run)
        else:
            result = verify_agent_kit(**options)
    except (OSError, ValueError) as exc:
        # File errors may contain private paths. Only expose fixed diagnostics.
        message = "Cannot access agent kit files or directories."
        if isinstance(exc, FileNotFoundError):
            message = "Missing agent kit source. Check orbit_ctl.py and skills/orbit/SKILL.md."
        elif isinstance(exc, PermissionError):
            message = "Check permissions and remove symlinks or special files from kit paths."
        elif isinstance(exc, ValueError):
            message = "Check for overlapping kit paths, parent traversal or ambiguous AGENTS.md markers."
        if args.json:
            print(json.dumps({"error": message}))
        else:
            print(message, file=sys.stderr)
        return 1
    print(json.dumps(result) if args.json else _display(result))
    return int(not result.get("ok", True))


if __name__ == "__main__":
    sys.exit(main())
