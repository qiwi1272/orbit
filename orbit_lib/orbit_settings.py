"""Private, non-secret Orbit settings and read-only environment overrides."""
from __future__ import annotations

from collections.abc import Mapping
import errno
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from typing import Any
from urllib.parse import unquote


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


forgejo = sibling("orbit_forgejo")
harnesses = sibling("orbit_harnesses")
_CREDENTIAL = sibling("orbit_remotes")._CREDENTIAL
# Also reject bare Forgejo/Gitea access tokens and common prefixed tokens.
_TOKEN = re.compile(
    r"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])|\b(?:gh[pousr]_|github_pat_|glpat-|sk-)[\w-]{12,}",
    re.IGNORECASE,
)
DEFAULT_SETTINGS_PATH = Path.home() / ".orbit-agy" / "settings.json"
SCHEMA_VERSION = 1
PROVIDERS = ("auto", "forgejo", "gitea", "git")
_DEFAULTS = {
    "forgejo_url": "",
    "forgejo_repos": [],
    "forgejo_provider": "auto",
    "forgejo_token_path": "",
    "use_mullvad_exclude": False,
    "lan_viewer_url": "",
    "default_harness": "shell",
    "default_codex_profile": "",
}
_ENV_FIELDS = {
    "ORBIT_FORGEJO_URL": "forgejo_url",
    "ORBIT_FORGEJO_REPOS": "forgejo_repos",
    "ORBIT_FORGEJO_PROVIDER": "forgejo_provider",
    "ORBIT_FORGEJO_TOKEN_FILE": "forgejo_token_path",
    "ORBIT_MULLVAD_EXCLUDE": "use_mullvad_exclude",
    "ORBIT_LAN_VIEWER_URL": "lan_viewer_url",
}
_BOOLEANS = {"1": True, "true": True, "yes": True, "0": False, "false": False, "no": False}
_PERMISSIONS = "Use a regular settings file with mode 0600 and a non-symlink 0700 directory."


def _check_text(value: str) -> None:
    if not isinstance(value, str):
        raise ValueError("Expected a settings string.")
    if _CREDENTIAL.search(value) or _TOKEN.search(value):
        raise ValueError("Keep credentials out of Orbit settings.")


def validate_settings(data: Mapping[str, Any]) -> dict[str, Any]:
    """Fill defaults and return a detached, normalized copy of the eight settings."""
    if not isinstance(data, Mapping):
        raise ValueError("Expected a settings object.")
    settings = {**_DEFAULTS, **data}
    if settings.keys() - _DEFAULTS.keys():
        raise ValueError("Unexpected settings fields. Credentials are not allowed.")
    for key, default in _DEFAULTS.items():
        value = settings[key]
        if type(value) is not type(default):
            raise ValueError(f"Invalid type for {key}.")
        if isinstance(value, str):
            _check_text(value)

    for key in ("forgejo_url", "lan_viewer_url"):
        url = settings[key]
        if url:
            if "%" in url:
                _check_text(unquote(url))
            try:
                settings[key] = forgejo.validate_base_url(url)
            except ValueError:
                raise ValueError(f"Invalid local HTTP(S) base URL for {key}.") from None

    repos = settings["forgejo_repos"].copy()
    if len(repos) > 32:
        raise ValueError("Expected at most 32 Forgejo repositories.")
    for slug in repos:
        _check_text(slug)
        forgejo.validate_repo_slug(slug)
    settings["forgejo_repos"] = list(dict.fromkeys(repos))

    if settings["forgejo_provider"] not in PROVIDERS:
        raise ValueError("Invalid Forgejo provider.")
    path = settings["forgejo_token_path"]
    if path and (len(path) > 1024 or not path.isprintable() or not os.path.isabs(path)
                 or ".." in path):
        raise ValueError("Expected a safe absolute Forgejo token file path.")
    if settings["default_harness"] not in harnesses.HARNESSES:
        raise ValueError("Invalid default harness.")
    profile = settings["default_codex_profile"]
    if profile and not harnesses.CODEX_PROFILE_RE.fullmatch(profile):
        raise ValueError("Invalid default Codex profile name.")
    return settings


def _target(path: Path | str | None) -> Path:
    target = DEFAULT_SETTINGS_PATH if path is None else Path(path)
    if any(parent.is_symlink() for parent in target.parents):
        raise PermissionError(_PERMISSIONS)
    return target


def _check_file(mode: int) -> None:
    if not stat.S_ISREG(mode) or mode & 0o077:
        raise PermissionError(_PERMISSIONS)


def _unique_fields(pairs):
    # A duplicate key must not hide an invalid or secret value from validation.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate settings key.")
    return fields


def load_settings(path: Path | str | None = None) -> dict[str, Any]:
    """Read and validate the saved fields. A missing file has no side effects."""
    target = _target(path)
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return validate_settings({})
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO):
            raise PermissionError(_PERMISSIONS) from None
        raise
    try:
        _check_file(os.fstat(fd).st_mode)
        if stat.S_IMODE(target.parent.lstat().st_mode) != 0o700:
            raise PermissionError(_PERMISSIONS)
        with open(fd, encoding="utf-8", closefd=False) as stream:
            try:
                data = json.load(stream, object_pairs_hook=_unique_fields)
            except (ValueError, RecursionError):
                raise ValueError("Invalid settings JSON.") from None
    finally:
        os.close(fd)
    return validate_settings(data)


def _write_settings(settings: dict[str, Any], target: Path) -> None:
    parent = target.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        _check_file(target.lstat().st_mode)
    except FileNotFoundError:
        pass
    if stat.S_IMODE(parent.lstat().st_mode) != 0o700:
        # Never tighten permissions on an unrelated shared directory.
        if parent != DEFAULT_SETTINGS_PATH.parent and any(p != target for p in parent.iterdir()):
            raise PermissionError(_PERMISSIONS)
        os.chmod(parent, 0o700, follow_symlinks=False)
    temp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=parent, delete=False)
    try:
        with temp:
            os.fchmod(temp.fileno(), 0o600)
            json.dump(settings, temp, ensure_ascii=False, indent=2)
            temp.write("\n")
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, target)
    except BaseException:
        Path(temp.name).unlink(missing_ok=True)
        raise


def save_settings(data: Mapping[str, Any], path: Path | str | None = None) -> Path:
    """Replace the complete file atomically, resetting omitted fields to defaults."""
    settings = validate_settings(data)
    target = _target(path)
    _write_settings(settings, target)
    return target


def update_settings(patch: Mapping[str, Any], path: Path | str | None = None) -> dict[str, Any]:
    """Patch only saved values and return the complete settings written to disk."""
    if not isinstance(patch, Mapping):
        raise ValueError("Expected a settings object.")
    settings = validate_settings({**load_settings(path), **patch})
    _write_settings(settings, _target(path))
    return settings


def resolve_effective_settings(
    path: Path | str | None = None, env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Apply only the supported environment variables without writing them back."""
    target = DEFAULT_SETTINGS_PATH if path is None else Path(path)
    saved = load_settings(target)
    env = os.environ if env is None else env
    if not isinstance(env, Mapping):
        raise ValueError("Expected an environment mapping.")
    overrides = {}
    for name, key in _ENV_FIELDS.items():
        if name not in env:
            continue
        value = env[name]
        if not isinstance(value, str):
            raise ValueError(f"Expected a string for {name}.")
        if key == "forgejo_repos":
            value = [s.strip() for s in value.split(",")] if value.strip() else []
        elif key == "use_mullvad_exclude":
            value = value.strip().lower()
            if value not in _BOOLEANS:
                raise ValueError("Invalid ORBIT_MULLVAD_EXCLUDE boolean.")
            value = _BOOLEANS[value]
        overrides[key] = value
    return {"schema": SCHEMA_VERSION, "settings": saved,
            "effective": validate_settings({**saved, **overrides}),
            "overrides": sorted(overrides), "path": str(target)}
