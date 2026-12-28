"""Inspect, verify and export standalone Orbit runtimes without importing them."""
from __future__ import annotations

import argparse
import ast
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
from typing import Any
import warnings


SCHEMA_VERSION = 1
RUNTIMES: tuple[str, ...] = ("daemon", "workspace", "hub", "accounts")
RUNTIME_SPECS = {
    "daemon": {
        "description": "Orbit session daemon and coordination CLI",
        "entrypoint": "orbitd.py",
        "include_web": True,
        "include_skills": True,
        "python_files": (
            "orbitd.py", "orbit_hub.py", "orbit_ctl.py", "orbit_lib/__init__.py",
            "orbit_lib/orbit_db.py", "orbit_lib/orbit_auth.py", "orbit_lib/orbit_ws.py",
            "orbit_lib/orbit_pty.py", "orbit_lib/orbit_exec.py", "orbit_lib/orbit_harnesses.py",
            "orbit_lib/orbit_groups.py", "orbit_lib/orbit_dispatch.py",
            "orbit_lib/orbit_worktrees.py", "orbit_lib/orbit_batch.py",
            "orbit_lib/orbit_cloud_batch.py",
            "orbit_lib/orbit_recovery.py", "orbit_lib/orbit_search.py",
            "orbit_lib/orbit_portable.py", "orbit_lib/orbit_remotes.py",
            "orbit_lib/orbit_settings.py", "orbit_lib/orbit_files.py",
            "orbit_lib/orbit_shared.py", "orbit_lib/orbit_forgejo.py",
            "orbit_lib/orbit_lan_viewer.py", "orbit_lib/orbit_waves.py",
            "orbit_lib/orbit_doctor.py", "orbit_lib/orbit_agent_kit.py",
        ),
        "forbidden_imports": (
            "tkinter", "orbit_chrome", "orbit_launch", "orbit_notify", "orbit_title",
            "orbit_checkin", "orbit_status",
        ),
    },
    "workspace": {
        "description": "Orbit loopback workspace for multiple daemons",
        "entrypoint": "orbit_workspace.py",
        "include_web": True,
        "include_skills": True,
        "python_files": (
            "orbit_workspace.py", "orbit_hub.py", "orbit_lib/__init__.py",
            "orbit_lib/orbit_remotes.py", "orbit_lib/orbit_forgejo.py",
            "orbit_lib/orbit_lan_viewer.py", "orbit_lib/orbit_ws.py",
        ),
        "forbidden_imports": (
            "tkinter", "sqlite3", "pty", "orbit_db", "orbit_pty", "orbit_exec", "orbit_auth",
            "orbit_chrome", "orbit_launch", "orbit_checkin", "orbit_settings", "orbit_files",
            "orbit_cloud_batch",
        ),
    },
    "hub": {
        "description": "Orbit read-only fleet hub",
        "entrypoint": "orbit_hub.py",
        "include_web": False,
        "include_skills": False,
        "python_files": (
            "orbit_hub.py", "orbit_lib/__init__.py", "orbit_lib/orbit_forgejo.py",
            "orbit_lib/orbit_lan_viewer.py", "orbit_lib/orbit_remotes.py",
        ),
        "forbidden_imports": (
            "tkinter", "sqlite3", "pty", "orbit_db", "orbit_pty", "orbit_exec", "orbit_auth",
            "orbit_ws", "orbit_chrome", "orbit_launch", "orbit_settings", "orbit_files",
            "orbit_cloud_batch",
        ),
    },
    "accounts": {
        "description": "Orbit desktop account panel",
        "entrypoint": "orbit.py",
        "include_web": False,
        "include_skills": False,
        "python_files": (
            "orbit.py", "orbit_status.py", "orbit_title.py", "orbit_notify.py",
            "orbit_lib/__init__.py", "orbit_lib/orbit_db.py", "orbit_lib/orbit_checkin.py",
            "orbit_lib/orbit_chrome.py", "orbit_lib/orbit_launch.py",
        ),
        "forbidden_imports": (
            "orbit_pty", "orbit_exec", "orbit_ws", "orbit_hub", "orbit_workspace",
            "orbit_settings", "orbit_files", "orbit_cloud_batch",
        ),
    },
}

_ROOT = Path(__file__).resolve().parent
_MANIFEST = "runtime-manifest.json"
_SERVICES = ("daemon", "workspace", "hub")


def list_runtimes() -> list[dict[str, Any]]:
    """Return fresh descriptors. All spec values are immutable."""
    return [dict(name=name, **RUNTIME_SPECS[name]) for name in RUNTIMES]


def _spec(runtime: str) -> dict[str, Any]:
    if runtime not in RUNTIMES:
        raise ValueError("Unknown Orbit runtime.")
    return RUNTIME_SPECS[runtime]


@contextmanager
def _directory(path: Path, *, parent: int | None = None, create: bool = False) -> Iterator[int]:
    """Pin every component so neither source nor destination can redirect via a link."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor or ".", flags, dir_fd=parent)
    try:
        for part in path.parts:
            if part == path.anchor:
                continue
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o700, dir_fd=fd)
                child = os.open(part, flags, dir_fd=fd)
                os.fchmod(child, 0o700)
            except NotADirectoryError:
                raise PermissionError("Expected directories without symlinks.") from None
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _require_regular(directory: int, name: str) -> None:
    if not stat.S_ISREG(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
        raise PermissionError("Expected a regular file without symlinks.")


def _read_file(directory: int, name: str) -> bytes:
    _require_regular(directory, name)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise PermissionError("Expected a regular source file.")
        return stream.read()


def _imports(tree: ast.AST) -> Iterator[tuple[int, str]]:
    """Identify top-level and leaf module names, including Orbit's isolated sibling loader."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                for part in alias.name.split("."):
                    yield node.lineno, part
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                for part in node.module.split("."):
                    yield node.lineno, part
                for alias in node.names:
                    if alias.name != "*":
                        yield node.lineno, alias.name
            else:  # from . import orbit_db
                for alias in node.names:
                    yield node.lineno, alias.name
        elif isinstance(node, ast.Call):
            func = node.func
            if not ((isinstance(func, ast.Name) and func.id == "sibling")
                    or (isinstance(func, ast.Attribute) and func.attr == "sibling")):
                continue
            arg = node.args[0] if node.args else next(
                (kw.value for kw in node.keywords if kw.arg == "name"), None)
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                for part in arg.value.split("."):
                    yield node.lineno, part


def verify_runtime_boundaries(
    root: Path | str | None = None, *, runtime: str | None = None,
) -> dict[str, Any]:
    """Report missing or unsafe files and static import violations without running code."""
    base = _ROOT if root is None else Path(root)
    checked = list(RUNTIMES) if runtime is None else [runtime]
    missing, violations = [], []
    for name in checked:
        spec = _spec(name)
        for filename in spec["python_files"]:
            location = {"runtime": name, "file": filename}
            rel = Path(filename)
            try:
                with _directory(base) as directory:
                    with _directory(rel.parent, parent=directory) as folder:
                        source = _read_file(folder, rel.name)
                # Warnings may quote a line of the inspected source or a same-named local file.
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", SyntaxWarning)
                    tree = ast.parse(source)
            except OSError:
                missing.append(location)
                continue
            except (SyntaxError, ValueError, RecursionError) as exc:
                # SyntaxError text can contain arbitrary lines of source.
                violations.append(dict(location, line=getattr(exc, "lineno", None),
                                       reason="Invalid Python source"))
                continue
            for line, module in sorted(set(_imports(tree))):
                if module in spec["forbidden_imports"]:
                    violations.append({**location, "line": line, "import": module})
    return {"ok": not missing and not violations, "checked_runtimes": checked,
            "missing_files": missing, "violations": violations}


def _tree_files(parent: int, relative: Path) -> Iterator[Path]:
    with _directory(Path(relative.name), parent=parent) as directory:
        for name in sorted(os.listdir(directory)):
            if name.startswith("."):
                continue
            mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
            if stat.S_ISLNK(mode):
                raise PermissionError("Runtime assets must not contain symlinks.")
            if stat.S_ISDIR(mode):
                yield from _tree_files(directory, relative / name)
            elif stat.S_ISREG(mode):
                yield relative / name


def _check_target(directory: int, name: str) -> None:
    try:
        _require_regular(directory, name)
    except FileNotFoundError:
        pass


def _write_file(directory: int, name: str, data: bytes, mode: int) -> None:
    """Replace regular targets atomically, never truncating an existing hard link."""
    _check_target(directory, name)
    temporary = ".orbit-" + secrets.token_hex(12)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            os.fchmod(fd, mode)
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    except BaseException:
        os.unlink(temporary, dir_fd=directory)
        raise


def export_runtime_bundle(
    runtime: str, dest: Path | str, *, root: Path | str | None = None,
    include_manifest: bool = True,
) -> dict[str, Any]:
    """Export the selected source files and hash the exact bytes being published."""
    spec = _spec(runtime)
    base = _ROOT if root is None else Path(root)
    target = Path(dest)
    # Keep previous bundles out of both trees scanned by subsequent exports.
    relative = Path(os.path.relpath(target, start=base))
    for tree in ("web", "skills", "orbit_lib"):
        if relative.is_relative_to(tree):
            raise ValueError(f"Choose a destination outside the source {tree} directory.")
    files = [Path(name) for name in spec["python_files"]]
    hashes = {}
    with _directory(base) as source:
        for path in files:
            with _directory(path.parent, parent=source) as folder:
                _require_regular(folder, path.name)
        if spec["include_web"]:
            files.extend(_tree_files(source, Path("web")))
        if spec.get("include_skills"):
            # Only the root is optional. A missing entry during traversal is an error.
            try:
                os.stat("skills", dir_fd=source, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                files.extend(_tree_files(source, Path("skills")))
        with _directory(target, create=True) as output:
            if os.path.samestat(os.fstat(source), os.fstat(output)):
                raise ValueError("Choose a destination separate from the source directory.")
            # Detect unsafe targets before updating any part of a previous bundle.
            if include_manifest:
                _check_target(output, _MANIFEST)
            for path in files:
                with _directory(path.parent, parent=output, create=True) as folder:
                    _check_target(folder, path.name)
            for path in files:
                with _directory(path.parent, parent=source) as folder:
                    data = _read_file(folder, path.name)
                with _directory(path.parent, parent=output) as folder:
                    mode = 0o644 if path.parts[0] == "web" else 0o600
                    _write_file(folder, path.name, data, mode)
                hashes[path.as_posix()] = hashlib.sha256(data).hexdigest()
            if include_manifest:
                manifest = {"schema": SCHEMA_VERSION, "runtime": runtime,
                            "entrypoint": spec["entrypoint"], "files": hashes}
                data = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
                _write_file(output, _MANIFEST, data, 0o600)
    return {"runtime": runtime, "dest": str(target), "files_copied": len(hashes),
            "manifest_path": str(target / _MANIFEST) if include_manifest else None}


def _unit_value(value: str) -> str:
    # systemd expands % specifiers, $ variables and backslash escapes even without a shell.
    if (not isinstance(value, str) or not value.isprintable() or value != value.strip()
            or not re.fullmatch(r"[\w./=:+,\[\] -]+", value)):
        raise ValueError("Expected a printable, literal systemd argument.")
    return value


def _unit_path(value: str) -> str:
    if not _unit_value(value).startswith("/") or ".." in Path(value).parts:
        raise ValueError("Expected an absolute path without parent traversal.")
    return value


def _quote(value: str) -> str:
    return f'"{value}"' if " " in value else value


def _valid_host(host: str) -> bool:
    if not isinstance(host, str) or not host or len(host) > 253 or "%" in host:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return not re.fullmatch(r"[0-9.]+", host) and all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in host.split(".")
        )


def render_systemd_unit(
    runtime: str, *, workdir: str, python_bin: str = "/usr/bin/python3",
    host: str = "127.0.0.1", port: int | None = None, extra_args: Sequence[str] = (),
    path_prefix: str | None = None,
) -> str:
    """Render a service unit only. Leave the runtime's default port intact if omitted."""
    if runtime not in _SERVICES:
        raise ValueError("Expected a daemon, workspace or hub service.")
    spec = _spec(runtime)
    directory = _unit_path(workdir)
    script = str(Path(directory) / spec["entrypoint"])
    if not _valid_host(host):
        raise ValueError("Expected an IP address or hostname.")
    if runtime == "workspace" and host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("The workspace requires a loopback host.")
    command = [_unit_path(python_bin), "-I", script, "--host", host]
    if port is not None:
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Expected an integer port between 1 and 65535.")
        command.extend(("--port", str(port)))
    if not isinstance(extra_args, Sequence) or isinstance(extra_args, (str, bytes, bytearray)):
        raise ValueError("Expected a sequence of arguments.")
    for arg in extra_args:
        _unit_value(arg)
        if re.fullmatch(r"--(?:ho|hos|host|p|po|por|port)(?:=.*)?", arg):
            raise ValueError("Set the service host and port through their dedicated options.")
        if arg != "--observer-token" and re.search(
            r"(?i)\b(token|password|secret|cookie|authorization|api[-_]?key|private[-_]?key)\b"
            r"|\bbearer +|\b[0-9a-f]{64}\b", arg,
        ):
            raise ValueError("Keep credentials out of service arguments.")
        command.append(arg)
    lines = [
        "[Unit]", "Description=" + spec["description"], "After=network.target", "",
        "[Service]", "Type=simple", "WorkingDirectory=" + directory,
    ]
    if path_prefix is not None:
        prefix = _unit_path(path_prefix)
        if ":" in prefix:
            raise ValueError("Expected one PATH directory.")
        lines.append("Environment=" + _quote(f"PATH={prefix}:/usr/local/bin:/usr/bin:/bin"))
    lines.extend([
        "ExecStart=" + " ".join(map(_quote, command)), "Restart=on-failure", "UMask=0077",
        "NoNewPrivileges=true", "PrivateTmp=true", "", "[Install]", "WantedBy=multi-user.target",
    ])
    return "\n".join(lines) + "\n"


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", help="write JSON to stdout")
    parser = argparse.ArgumentParser(description=__doc__, parents=[common], allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, help_text):
        return commands.add_parser(name, help=help_text, parents=[common], allow_abbrev=False)

    command("list", "list available runtimes")
    verify = command("verify", "check source files and import boundaries")
    verify.add_argument("--runtime", choices=RUNTIMES)
    verify.add_argument("--root", type=Path)
    export = command("export", "copy a runtime and its assets to a directory")
    export.add_argument("--runtime", required=True, choices=RUNTIMES)
    export.add_argument("--dest", required=True, type=Path)
    export.add_argument("--no-manifest", action="store_true")
    unit = command("systemd", "print a systemd service unit")
    unit.add_argument("--runtime", required=True, choices=_SERVICES)
    unit.add_argument("--workdir", required=True)
    unit.add_argument("--python-bin", default="/usr/bin/python3")
    unit.add_argument("--host", default="127.0.0.1")
    unit.add_argument("--port", type=int)
    unit.add_argument("--path-prefix", help="absolute directory to prepend to PATH")
    return parser


def _display(command: str, result: Any) -> str:
    if command == "list":
        return "\n".join(f"{row['name']:10} {row['entrypoint']:20} {row['description']}"
                         for row in result)
    if command == "verify":
        status = "OK" if result["ok"] else "FAIL"
        lines = [f"[{status}] " + ", ".join(result["checked_runtimes"])]
        for item in result["missing_files"]:
            lines.append(f"{item['runtime']} {item['file']} missing or unsafe")
        for item in result["violations"]:
            detail = item.get("reason") or "forbidden import " + item["import"]
            lines.append(f"{item['runtime']} {item['file']}:{item['line']} {detail}")
        return "\n".join(lines)
    if command == "export":
        return f"Exported {result['runtime']} ({result['files_copied']} files) to {result['dest']}"
    return result["unit"].rstrip("\n")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    as_json = getattr(args, "json", False)
    try:
        if args.command == "list":
            result = list_runtimes()
        elif args.command == "verify":
            result = verify_runtime_boundaries(args.root, runtime=args.runtime)
        elif args.command == "export":
            result = export_runtime_bundle(args.runtime, args.dest, include_manifest=not args.no_manifest)
        else:
            unit = render_systemd_unit(args.runtime, workdir=args.workdir, python_bin=args.python_bin,
                                       host=args.host, port=args.port, path_prefix=args.path_prefix)
            result = {"runtime": args.runtime, "unit": unit}
    except (OSError, ValueError) as exc:
        message = "Cannot access runtime files or directories." if isinstance(exc, OSError) else str(exc)
        if as_json:
            print(json.dumps({"error": message}))
        else:
            print(message, file=sys.stderr)
        return 1
    print(json.dumps(result) if as_json else _display(args.command, result))
    return int(args.command == "verify" and not result["ok"])


if __name__ == "__main__":
    sys.exit(main())
