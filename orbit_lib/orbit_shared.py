"""Observer-safe summaries and explicit starts for shared Codex and AGY servers."""
from __future__ import annotations

import importlib.util
import sys
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from typing import Any

try:
    import tomllib
except ImportError:  # Python 3.9 and 3.10
    tomllib = None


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


harnesses = sibling("orbit_harnesses")
CODEX_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SHARED_WORKER_MB = 150
EMBEDDED_WORKER_MB = 380
HOST_HEADROOM_MB = 2048
MAX_RECOMMENDED_WORKERS = 32
MAX_CONFIG_BYTES = 64 * 1024

_CONFIG_KEYS = ("model", "model_reasoning_effort")
_PROFILE_SUFFIX = ".config.toml"
_ASSIGNMENT = re.compile(
    r"""(model|model_reasoning_effort)\s*=\s*("(?:[^"\\]|\\.)*"|'[^']*')\s*(?:#.*)?"""
)
_CREDENTIAL = re.compile(
    r"[0-9a-f]{64}|\bsk-\S+|\bBearer\s+|(?:token|secret|password|api[_-]?key|authorization)\s*[:=]",
    re.IGNORECASE,
)
_VERSION = re.compile(r"v?[0-9]{1,8}(?:\.[0-9]{1,8}){0,3}(?:[-+][a-zA-Z0-9.-]{1,32})?")
_BACKEND = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
_AGY_STATE = r"(inactive|stopped|not running|running|active)\b"


def validate_profile_name(name: str) -> str:
    if not isinstance(name, str) or not CODEX_PROFILE_RE.fullmatch(name):
        raise ValueError("Invalid Codex profile name.")
    return name


def _public_string(value: Any) -> str | None:
    """Keep credential-shaped or multiline text out of observer-visible fields."""
    if isinstance(value, str) and value.isprintable() and not _CREDENTIAL.search(value):
        return value
    return None


def _simple_config(text: str) -> dict[str, str]:
    """Recognize only single-line top-level strings on Python without tomllib."""
    values = {}
    for line in text.split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        # Never interpret assignments inside a table or multiline string.
        if line.startswith("[") or '"""' in line or "'''" in line:
            break
        match = _ASSIGNMENT.fullmatch(line)
        if match:
            key, value = match.groups()
            values[key] = value[1:-1] if value.startswith("'") else json.loads(value)
    return values


def read_codex_config_summary(path: Path) -> dict[str, str | None]:
    """Read bounded config metadata. A missing or unsafe config has no known values."""
    empty = dict.fromkeys(_CONFIG_KEYS)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CONFIG_BYTES:
                return empty
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(MAX_CONFIG_BYTES + 1)
        finally:
            os.close(fd)
        if len(data) > MAX_CONFIG_BYTES:
            return empty
        text = data.decode("utf-8")
        config = tomllib.loads(text) if tomllib is not None else _simple_config(text)
    except (OSError, ValueError, RecursionError):
        return empty
    return {key: _public_string(config.get(key)) for key in _CONFIG_KEYS}


def _codex_home(codex_home: Path | str | None) -> Path:
    if codex_home is None:
        codex_home = os.environ.get("CODEX_HOME") or Path.home() / ".codex"
    return Path(codex_home)


def list_codex_profiles(codex_home: Path | str | None = None) -> list[dict[str, Any]]:
    profiles = []
    try:
        with os.scandir(_codex_home(codex_home)) as entries:
            for entry in entries:
                if not entry.name.endswith(_PROFILE_SUFFIX):
                    continue
                name = entry.name.removesuffix(_PROFILE_SUFFIX)
                if not CODEX_PROFILE_RE.fullmatch(name) or not entry.is_file(follow_symlinks=False):
                    continue
                profiles.append({"name": name, **read_codex_config_summary(Path(entry.path))})
    except OSError:
        return []
    return sorted(profiles, key=lambda profile: profile["name"])


def _status(harness: str, status: str, error: str | None = None) -> dict[str, Any]:
    result = {"available": status != "unavailable", "running": status == "running",
              "status": status, "error": error}
    if harness == "codex":
        result.update(cli_version=None, app_server_version=None, backend=None)
    return result


def _run(harness: str, executable: str | None, action: str, timeout: float,
         runner) -> tuple[str, dict[str, Any] | None]:
    """Return stdout or a fixed error summary. Never forward child diagnostics."""
    if runner is None:
        try:
            executable = harnesses.resolve_executable(harness, executable)
        except (OSError, ValueError):
            return "", _status(harness, "unavailable", f"{harness} executable unavailable.")
        runner = subprocess.run

    args = ["app-server", "daemon"] if harness == "codex" else ["server"]
    # Only pass the paths and locale needed for the user's CLI installation.
    allowed = ("HOME", "PATH", "USER", "LANG", "LC_ALL", "CODEX_HOME", "XDG_CONFIG_HOME",
               "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR")
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    try:
        result = runner(
            [executable or harness, *args, action], shell=False, timeout=timeout,
            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL if action == "start" else subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=env,
        )
    except (FileNotFoundError, PermissionError):
        return "", _status(harness, "unavailable", f"{harness} executable unavailable.")
    except (subprocess.TimeoutExpired, TimeoutError):
        return "", _status(harness, "unknown", f"{harness} {action} timed out.")
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
        return "", _status(harness, "unknown", f"{harness} {action} failed.")
    if result.returncode:
        return "", _status(harness, "unknown", f"{harness} {action} failed.")
    if action == "start":
        return "", None
    output = result.stdout or ""
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    return output, None


def probe_codex_daemon(executable: str | None = None, *, timeout: float = 5.0,
                       runner=None) -> dict[str, Any]:
    output, error = _run("codex", executable, "version", timeout, runner)
    if error:
        return error
    try:
        data = json.loads(output)
    except (ValueError, RecursionError):
        return _status("codex", "unknown", "Invalid Codex daemon version JSON.")
    if not isinstance(data, dict):
        return _status("codex", "unknown", "Invalid Codex daemon version response.")

    status = data.get("status")
    if isinstance(status, str):
        status = status.lower()
    if status in ("notrunning", "not_running", "not-running", "not running"):
        status = "stopped"
    if status not in ("running", "stopped", "inactive", "starting", "stopping"):
        return _status("codex", "unknown", "Unrecognized Codex daemon status.")
    result = _status("codex", status)
    # The same JSON object contains managed binary and socket paths. Only
    # accept the expected identifiers even within the three public fields.
    for key, cli_key, pattern in (("cli_version", "cliVersion", _VERSION),
                                  ("app_server_version", "appServerVersion", _VERSION),
                                  ("backend", "backend", _BACKEND)):
        value = _public_string(data.get(cli_key, data.get(key)))
        if value is not None and pattern.fullmatch(value):
            result[key] = value
    return result


def start_codex_daemon(executable: str | None = None, *, timeout: float = 10.0,
                       runner=None) -> dict[str, Any]:
    _, error = _run("codex", executable, "start", timeout, runner)
    return error or probe_codex_daemon(executable, timeout=timeout, runner=runner)


def probe_agy_server(executable: str | None = None, *, timeout: float = 5.0,
                     runner=None) -> dict[str, Any]:
    output, error = _run("agy", executable, "status", timeout, runner)
    if error:
        return error
    # Prefer the explicit field over incidental words in diagnostic lines.
    label = re.search(r"\bstatus[ \t]*:[ \t]*(.*)", output, re.IGNORECASE)
    if label:
        match = re.match(_AGY_STATE, label.group(1), re.IGNORECASE)
    else:
        match = re.search(r"\bserver:?\s+(?:is\s+)?" + _AGY_STATE, output, re.IGNORECASE)
        if not match:
            match = re.fullmatch(_AGY_STATE + r"\.?", output.strip(), re.IGNORECASE)
    if not match:
        return _status("agy", "unknown", "Unrecognized AGY server status.")
    running = match.group(1).lower() in ("running", "active")
    return _status("agy", "running" if running else "inactive")


def start_agy_server(executable: str | None = None, *, timeout: float = 10.0,
                     runner=None) -> dict[str, Any]:
    _, error = _run("agy", executable, "start", timeout, runner)
    return error or probe_agy_server(executable, timeout=timeout, runner=runner)


def read_available_memory_mb(meminfo_path: Path | str = "/proc/meminfo") -> int | None:
    try:
        with open(meminfo_path, "rb") as stream:
            for line in stream:
                match = re.fullmatch(rb"MemAvailable:\s*([0-9]+)\s+kB\s*", line)
                if match:
                    return int(match.group(1)) // 1024
    except (OSError, ValueError):
        return None
    return None


def estimate_worker_capacity(*, mem_available_mb: int | None = None, codex_shared: bool = True,
                             active_workers: int = 0) -> dict[str, Any]:
    per_worker_mb = SHARED_WORKER_MB if codex_shared else EMBEDDED_WORKER_MB
    usable = max(0, mem_available_mb - HOST_HEADROOM_MB) if mem_available_mb is not None else 0
    recommended = min(MAX_RECOMMENDED_WORKERS, usable // per_worker_mb)
    active = max(0, int(active_workers))
    return {
        "mem_available_mb": mem_available_mb,
        "host_headroom_mb": HOST_HEADROOM_MB,
        "per_worker_mb": per_worker_mb,
        "recommended_max_workers": recommended,
        "active_workers": active,
        "headroom_workers": max(0, recommended - active),
        "mode": "shared" if codex_shared else "embedded",
    }


def shared_server_summary(*, codex_bin=None, agy_bin=None, codex_home=None, active_workers: int = 0,
                          mem_available_mb: int | None = None, runner=None) -> dict[str, Any]:
    codex = probe_codex_daemon(codex_bin, runner=runner)
    agy = probe_agy_server(agy_bin, runner=runner)
    home = _codex_home(codex_home)
    if mem_available_mb is None:
        mem_available_mb = read_available_memory_mb()
    capacity = estimate_worker_capacity(mem_available_mb=mem_available_mb,
                                        codex_shared=bool(codex.get("running")),
                                        active_workers=active_workers)
    warnings = []
    if codex["available"] and not codex["running"]:
        warnings.append("Start the Codex shared server with `codex app-server daemon start` "
                        "to reduce memory use per worker.")
    if capacity["headroom_workers"] == 0:
        if mem_available_mb is None:
            warnings.append("Memory headroom is unknown. Check available RAM before adding workers.")
        else:
            warnings.append("No worker headroom left. Stop idle workers or free RAM before adding more.")
    return {
        "checked_at": int(time.time()), "codex": codex, "agy": agy,
        "default_config": read_codex_config_summary(home / "config.toml"),
        "profiles": list_codex_profiles(home), "capacity": capacity, "warnings": warnings,
    }
