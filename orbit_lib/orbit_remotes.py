"""Private remote bookmarks and SSH command previews. No connections are opened."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import errno
import importlib.util
import sys
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import tempfile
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


validate_base_url = sibling("orbit_forgejo").validate_base_url
DEFAULT_REMOTES_PATH = Path.home() / ".orbit-agy" / "remotes.json"
PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SSH_HOST_RE = re.compile(
    r"\A(?:[A-Za-z0-9_][A-Za-z0-9._-]*@)?"
    r"(?:[A-Za-z0-9_][A-Za-z0-9._-]*|(?:[0-9a-fA-F]*:){2}[0-9a-fA-F:.]*)\Z"
)
_FIELDS = {"name", "url", "ssh_host", "remote_port", "local_port", "use_mullvad_exclude", "notes"}
_CREDENTIAL = re.compile(
    r"(?:token|password|secret|private[ _-]?key|authorization|cookie|mnemonic|seed)[\"']?\s*[:=]"
    r"|\bBearer\s+\S+|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])", re.IGNORECASE,
)
_PERMISSIONS = "Use a regular remotes file without symlinks and chmod 600."


def _name(value: str) -> str:
    if not isinstance(value, str) or not PROFILE_NAME_RE.fullmatch(value):
        raise ValueError("Invalid remote profile name.")
    return value


def _port(value: int) -> int:
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError("Expected an integer port between 1 and 65535.")
    return value


def validate_profile(profile: Mapping[str, Any]) -> dict[str, Any]:
    """Return only the documented, observer-visible fields, with defaults filled in."""
    # A closed, scalar schema also rejects prefixed, mixed-case and nested secrets.
    if not isinstance(profile, Mapping) or profile.keys() - _FIELDS:
        raise ValueError("Unexpected remote profile fields. Credentials are not allowed.")
    name = _name(profile.get("name"))
    try:
        url = validate_base_url(profile.get("url"))
    except (TypeError, ValueError):
        raise ValueError("Expected a loopback or RFC1918 HTTP(S) remote URL.") from None
    host = profile.get("ssh_host")
    if host is not None:
        if not isinstance(host, str) or not SSH_HOST_RE.fullmatch(host):
            raise ValueError("Expected an SSH destination of the form [user@]host.")
        if ":" in host:
            try:
                ipaddress.IPv6Address(host.rpartition("@")[2])
            except ValueError:
                raise ValueError("Invalid IPv6 SSH host.") from None
    remote_port = _port(profile.get("remote_port", 4780))
    local_port = profile.get("local_port")
    if local_port is not None:
        local_port = _port(local_port)
    exclude = profile.get("use_mullvad_exclude", False)
    if type(exclude) is not bool:
        raise ValueError("use_mullvad_exclude must be a boolean.")
    notes = profile.get("notes", "")
    if not isinstance(notes, str) or len(notes) > 400 or not notes.isprintable():
        raise ValueError("Expected at most 400 printable characters in notes.")
    if _CREDENTIAL.search(notes) or _CREDENTIAL.search(url):
        raise ValueError("Keep credentials out of remote profiles.")
    return {"name": name, "url": url, "ssh_host": host, "remote_port": remote_port,
            "local_port": local_port, "use_mullvad_exclude": exclude, "notes": notes}


def _validated(profiles: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(profiles, Sequence) or isinstance(profiles, (str, bytes, bytearray)):
        raise ValueError("Expected a list of remote profiles.")
    rows = [validate_profile(profile) for profile in profiles]
    if len({row["name"] for row in rows}) != len(rows):
        raise ValueError("Duplicate remote profile name.")
    return rows


def load_profiles(path: Path | str | None = None) -> list[dict[str, Any]]:
    target = DEFAULT_REMOTES_PATH if path is None else Path(path)
    if target.parent.is_symlink():
        raise PermissionError(_PERMISSIONS)
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return []
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO):
            raise PermissionError(_PERMISSIONS) from None
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise PermissionError(_PERMISSIONS)
        with open(fd, encoding="utf-8", closefd=False) as stream:
            try:
                profiles = json.load(stream)
            except (ValueError, RecursionError):
                raise ValueError("Invalid remotes JSON.") from None
    finally:
        os.close(fd)
    return _validated(profiles)


def save_profiles(
    profiles: Sequence[Mapping[str, Any]], path: Path | str | None = None,
) -> Path:
    """Publish the complete validated list with a same-directory atomic rename."""
    rows = _validated(profiles)
    target = DEFAULT_REMOTES_PATH if path is None else Path(path)
    parent = target.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if parent.is_symlink():
        raise PermissionError(_PERMISSIONS)
    try:
        if not stat.S_ISREG(target.lstat().st_mode):
            raise PermissionError(_PERMISSIONS)
    except FileNotFoundError:
        pass
    if stat.S_IMODE(parent.stat().st_mode) != 0o700:
        # Do not silently change permissions on an unrelated shared directory.
        if parent != DEFAULT_REMOTES_PATH.parent and any(p != target for p in parent.iterdir()):
            raise PermissionError("Use a dedicated remotes directory with chmod 700.")
        os.chmod(parent, 0o700, follow_symlinks=False)
    temp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=parent, delete=False)
    try:
        with temp:
            os.fchmod(temp.fileno(), 0o600)
            json.dump(rows, temp, ensure_ascii=False, indent=2)
            temp.write("\n")
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, target)
    finally:
        Path(temp.name).unlink(missing_ok=True)
    return target


def upsert_profile(
    profile: Mapping[str, Any], path: Path | str | None = None,
) -> list[dict[str, Any]]:
    row = validate_profile(profile)
    rows = load_profiles(path)
    for index, current in enumerate(rows):
        if current["name"] == row["name"]:
            rows[index] = row
            break
    else:
        rows.append(row)
    save_profiles(rows, path)
    return rows


def delete_profile(name: str, path: Path | str | None = None) -> list[dict[str, Any]]:
    name = _name(name)
    rows = load_profiles(path)
    remaining = [row for row in rows if row["name"] != name]
    if len(rows) == len(remaining):
        raise LookupError("Remote profile not found.")
    save_profiles(remaining, path)
    return remaining


def resolve_profile(name: str, path: Path | str | None = None) -> dict[str, Any]:
    name = _name(name)
    for row in load_profiles(path):
        if row["name"] == name:
            return row
    raise LookupError("Remote profile not found.")


def _executable(value: str) -> str:
    if (not isinstance(value, str) or not value.strip() or not value.isprintable()
            or value.startswith("-")):
        raise ValueError("Invalid executable name.")
    return value


def build_ssh_tunnel_argv(
    profile: Mapping[str, Any], *, ssh_bin: str | None = None, mullvad_bin: str | None = None,
) -> list[str]:
    """Describe a loopback-to-loopback forward for the user to launch explicitly."""
    row = validate_profile(profile)
    if row["ssh_host"] is None or row["local_port"] is None:
        raise ValueError("An SSH tunnel requires ssh_host and local_port.")
    ssh = ssh_bin if ssh_bin is not None else shutil.which("ssh") or "ssh"
    forward = f"127.0.0.1:{row['local_port']}:127.0.0.1:{row['remote_port']}"
    argv = [_executable(ssh), "-N", "-o", "ExitOnForwardFailure=yes", "-L",
            forward, "--", row["ssh_host"]]
    if row["use_mullvad_exclude"]:
        wrapper = mullvad_bin if mullvad_bin is not None else shutil.which("mullvad-exclude")
        if wrapper is not None:
            argv.insert(0, _executable(wrapper))
    return argv


def format_ssh_tunnel_command(profile: Mapping[str, Any]) -> str:
    return shlex.join(build_ssh_tunnel_argv(profile))
