"""Opt-in, capped cloud batches for the coordinator host.

The runner reads a schema-1 request on stdin and returns one JSON object with
state, usage and one result per task on stdout. Return task IDs or preserve
input order. The runner must enforce the supplied caps before spending.
Orbit never supplies credentials or forwards diagnostics.
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import ExitStack, suppress
from functools import partial
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time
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
batch = sibling("orbit_batch")
hub = sibling("orbit_hub")

SCHEMA_VERSION = 1
DEFAULT_BUDGET_USD = 0.05
HARD_MAX_BUDGET_USD = 1.0
DEFAULT_MAX_GB = 25.0
HARD_MAX_GB = 100.0
MAX_CLOUD_TASKS = 32
DEFAULT_WORKERS = 3
MAX_WORKERS = 8
MAX_BOARD_SUMMARY_CHARS = 1200
BUCKETS = ("free", "enterprise", "radar")
DEFAULT_CONFIG_PATH = Path.home() / ".orbit-agy" / "cloud-batch.json"
MAX_RUNNER_BYTES = 256 * 1024
RUNNER_TIMEOUT = 120.0
_DISABLED = "Cloud batch live execution is disabled on this host."
_CONFIG_PATHS = ("runner", "python", "snapshot_dir")
_FORBIDDEN = re.compile(
    r"private[\s_.-]*key|api[\s_.-]*key|secret|token|password|passwd|authorization|"
    r"cookie|mnemonic|\bseed\s*[:=]|\bbearer\s+|-----BEGIN |"
    r"google\.env|gcp-sa\.json|credentials\.json|\.git-credentials|id_rsa|id_ed25519|"
    r"\.(?:env|key|pem|p12|pfx)\b|AIza|gh[pousr]_|github_pat_|glpat-|"
    r"\bsk-[\w-]{20,}|[0-9a-f]{64,}|://[^/\s@]+@",
    re.IGNORECASE,
)
_PRIVATE = re.compile(
    r"/(?:home|Users|root)/|\b(?:\d{1,3}\.){3}\d{1,3}\b|::[\da-f]|(?:[\da-f]{1,4}:){3,}|"
    r"[\w.-]@[\w.-]|\.(?:local|lan)\b|\b(?:host(?:name)?|user(?:name)?)\s*[:=]",
    re.IGNORECASE,
)


def scan_forbidden_secrets(value: Any) -> None:
    """Reject forbidden markers in JSON keys and values without quoting the input."""
    def scan(node, depth):
        if depth > 32:
            raise ValueError("Cloud batch input is nested too deeply.")
        if isinstance(node, Mapping):
            for key, item in node.items():
                scan(key, depth + 1)
                scan(item, depth + 1)
        elif isinstance(node, (list, tuple)):
            for item in node:
                scan(item, depth + 1)
        elif isinstance(node, str):
            if _FORBIDDEN.search(node) or _FORBIDDEN.search(batch.strip_ansi(node)):
                raise ValueError("Keep secrets and credential filenames out of cloud batches.")

    scan(value, 0)


def redact_cloud_text(text: str) -> str:
    """Drop the whole field, including any continuation lines of a credential."""
    clean = batch.strip_ansi(text)
    if _FORBIDDEN.search(text) or _FORBIDDEN.search(clean) or _PRIVATE.search(clean):
        return "[redacted]"
    return clean


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field.")
    return fields


def _read_config(path: Path) -> dict:
    scan_forbidden_secrets(str(path))
    try:
        # The hub pins every directory component and uses O_NOFOLLOW even on
        # the final regular file. Check the directory on the same descriptor.
        with hub._directory(path.parent) as directory:
            info = os.fstat(directory)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                # A missing optional file still means off, even in a shared directory.
                os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                raise PermissionError
            data = hub._read_file(directory, path.name, 65536, private=True)
    except FileNotFoundError:
        return {}
    except OSError:
        raise PermissionError("Use a private 0700 directory and 0600 cloud batch file.") from None
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise ValueError("Invalid cloud batch configuration JSON.") from None


def _config(values: Mapping) -> dict:
    if not isinstance(values, Mapping) or values.keys() - {"schema", "enabled", *_CONFIG_PATHS}:
        raise ValueError("Expected only supported cloud batch configuration fields.")
    schema, enabled = values.get("schema", SCHEMA_VERSION), values.get("enabled", False)
    if type(schema) is not int or schema != SCHEMA_VERSION or type(enabled) is not bool:
        raise ValueError("Expected cloud batch schema 1 and a boolean enabled flag.")
    config = {"enabled": enabled}
    for key in _CONFIG_PATHS:
        path = values.get(key)
        if isinstance(path, Path):
            path = str(path)
        if path is not None and path != "":
            if (not isinstance(path, str) or not path.isprintable()
                    or not os.path.isabs(path) or ".." in Path(path).parts):
                raise ValueError(f"Expected an absolute cloud batch {key} path.")
            scan_forbidden_secrets(path)
        config[key] = path or None
    return config


def load_cloud_batch_config(path=None, env=None) -> dict:
    """Read private coordinator settings without creating a file or directory."""
    env = os.environ if env is None else env
    target = path if path is not None else env.get("ORBIT_CLOUD_BATCH_CONFIG") or DEFAULT_CONFIG_PATH
    config = _config(_read_config(Path(target)))
    for key in _CONFIG_PATHS:
        config[key] = env.get("ORBIT_CLOUD_BATCH_" + key.upper(), config[key])
    if "ORBIT_CLOUD_BATCH_ENABLED" in env:
        flag = env["ORBIT_CLOUD_BATCH_ENABLED"]
        flags = {"1": True, "true": True, "on": True, "yes": True,
                 "0": False, "false": False, "off": False, "no": False}
        if not isinstance(flag, str) or flag.strip().lower() not in flags:
            raise ValueError("Invalid ORBIT_CLOUD_BATCH_ENABLED boolean.")
        config["enabled"] = flags[flag.strip().lower()]
    return _config(config)


def cloud_batch_status(config=None) -> dict:
    cfg = load_cloud_batch_config() if config is None else _config(config)
    return {
        "schema": SCHEMA_VERSION, "enabled": cfg["enabled"],
        "runner_configured": bool(cfg["runner"]),
        "snapshot_dir_configured": bool(cfg["snapshot_dir"]),
        "runner_name": redact_cloud_text(Path(cfg["runner"]).name) if cfg["runner"] else None,
        "limits": {
            "default_budget_usd": DEFAULT_BUDGET_USD, "max_budget_usd": HARD_MAX_BUDGET_USD,
            "default_max_gb": DEFAULT_MAX_GB, "max_gb": HARD_MAX_GB,
            "max_tasks": MAX_CLOUD_TASKS, "default_workers": DEFAULT_WORKERS,
            "max_workers": MAX_WORKERS, "max_board_summary_chars": MAX_BOARD_SUMMARY_CHARS,
        },
    }


_DEFAULTS = {
    "schema": SCHEMA_VERSION, "provider": "cloud", "bucket": "free", "dry_run": True,
    "total_budget_usd": DEFAULT_BUDGET_USD, "max_gb": DEFAULT_MAX_GB, "workers": DEFAULT_WORKERS,
    "post_board": True, "publish_snapshot": False, "snapshot_name": "cloud_batch_telemetry",
}


def validate_cloud_batch_request(payload: Mapping) -> dict:
    """Validate the entire batch before making a plan or invoking a runner."""
    scan_forbidden_secrets(payload)
    if not isinstance(payload, Mapping) or payload.keys() - _DEFAULTS.keys() - {"tasks"}:
        raise ValueError("Expected a cloud batch request with supported fields.")
    request = {**_DEFAULTS, **payload}
    if (type(request["schema"]) is not int or request["schema"] != SCHEMA_VERSION
            or request["provider"] != "cloud" or request["bucket"] not in BUCKETS):
        raise ValueError("Invalid cloud batch schema, provider or bucket.")
    for key in ("dry_run", "post_board", "publish_snapshot"):
        if type(request[key]) is not bool:
            raise ValueError(f"{key} must be a boolean.")
    for key, limit in (("total_budget_usd", HARD_MAX_BUDGET_USD), ("max_gb", HARD_MAX_GB)):
        if type(request[key]) not in (float, int) or not 0 < request[key] <= limit:
            raise ValueError(f"{key} must be positive and at most {limit}.")
    if type(request["workers"]) is not int or not 1 <= request["workers"] <= MAX_WORKERS:
        raise ValueError(f"workers must be an integer between 1 and {MAX_WORKERS}.")
    name = request["snapshot_name"]
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name):
        raise ValueError("Invalid snapshot name.")

    tasks = request.get("tasks")
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= MAX_CLOUD_TASKS:
        raise ValueError(f"Expected between 1 and {MAX_CLOUD_TASKS} cloud tasks.")
    request["tasks"] = []
    ids = set()
    for index, item in enumerate(tasks, 1):
        if not isinstance(item, Mapping) or item.keys() - {"id", "prompt", "title", "model", "kind"}:
            raise ValueError("Invalid cloud task fields.")
        task = {"id": f"task-{index}", **item}
        if type(task["id"]) is int:
            task["id"] = str(task["id"])
        if any(not isinstance(v, str) or re.search(r"[\x00\ud800-\udfff]", v) for v in task.values()):
            raise ValueError("Expected text fields for each cloud task.")
        if not task.get("prompt", "").strip():
            raise ValueError("Each cloud task requires a nonempty prompt.")
        if not task["id"].strip() or task["id"] in ids or not task["id"].isprintable():
            raise ValueError("Expected unique nonempty cloud task IDs.")
        ids.add(task["id"])
        request["tasks"].append(task)
    return request


def _verified_runner(config, stack):
    """Pin the verified files through launch, including interpreted scripts."""
    fds = []

    def pin(path, executable, *, interpreter=False):
        with hub._directory(path.parent) as directory:
            fd = os.open(path.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=directory)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        pinned = f"/proc/self/fd/{fd}"
        trusted = info.st_uid in (0, os.geteuid()) or (
            interpreter and os.path.samefile(pinned, sys.executable))
        if (not trusted or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022
                or not os.access(pinned, os.X_OK if executable else os.R_OK)):
            raise PermissionError
        fds.append(fd)
        return pinned

    try:
        runner = Path(config["runner"])
        if config["python"] or runner.suffix == ".py":
            python = Path(config["python"] or sys.executable).resolve(strict=True)
            argv = [pin(python, True, interpreter=True), "-I", "-B", pin(runner, False)]
        else:
            argv = [pin(runner, True)]
    except (OSError, RuntimeError):
        raise PermissionError(_DISABLED) from None
    return partial(_external_runner, argv, tuple(fds))


def _read_stdout(process) -> bytes:
    """Bound both time and bytes even when the runner never closes stdout."""
    deadline = time.monotonic() + RUNNER_TIMEOUT
    output = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise TimeoutError
            chunk = os.read(process.stdout.fileno(), min(65536, MAX_RUNNER_BYTES + 1 - len(output)))
            if not chunk:
                break
            output.extend(chunk)
            if len(output) > MAX_RUNNER_BYTES:
                raise ValueError("Cloud batch output exceeds the size limit.")
    if process.wait(timeout=deadline - time.monotonic()):
        raise RuntimeError("Cloud batch runner failed.")
    return bytes(output)


def _external_runner(argv, fds, manifest):
    # Unnamed stdin avoids both a public manifest path and pipe write deadlocks.
    with tempfile.TemporaryFile() as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(json.dumps(manifest, ensure_ascii=False, allow_nan=False).encode("utf-8"))
        stream.seek(0)
        with subprocess.Popen(
            argv, shell=False, cwd="/", pass_fds=fds, start_new_session=True,
            env={"PATH": os.defpath, "LC_ALL": "C.UTF-8"},
            stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as process:
            try:
                data = _read_stdout(process)
            finally:
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
    return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)


def _parse_result(raw, request):
    """Use only known result fields, in request order, never runner-supplied caps."""
    if not isinstance(raw, Mapping) or not isinstance(raw.get("usage", {}), Mapping):
        raise ValueError("Invalid cloud batch output.")
    mode = "dry_run" if request["dry_run"] else "done"
    state = raw.get("state", mode)
    if state not in (mode, "error", "done"):
        raise ValueError("Unexpected cloud batch state.")
    usage = {}
    for key in ("estimated_usd", "spent_usd", "scanned_gb"):
        value = raw.get("usage", {}).get(key, 0.0)
        if type(value) not in (int, float) or value < 0 or not math.isfinite(value):
            raise ValueError("Invalid cloud batch usage.")
        usage[key] = value
    failed = (state == "error" or usage["spent_usd"] > request["total_budget_usd"]
              or usage["scanned_gb"] > request["max_gb"]
              or request["dry_run"] and usage["spent_usd"] > 0)
    items = raw.get("results")
    if not isinstance(items, list) or len(items) != len(request["tasks"]):
        raise ValueError("Expected one result per cloud task.")
    by_id = {}
    for task, item in zip(request["tasks"], items):
        if not isinstance(item, Mapping):
            raise ValueError("Invalid cloud task result.")
        key = str(item.get("id", task["id"]))
        task_state = item.get("state", state)
        summary = item.get("summary", "")
        if (key in by_id or task_state not in (mode, "done", "error")
                or not isinstance(summary, str)):
            raise ValueError("Invalid cloud task result.")
        failed = failed or task_state == "error"
        by_id[key] = {
            "id": redact_cloud_text(key), "state": "error" if task_state == "error" else mode,
            "summary": redact_cloud_text(summary)[:MAX_BOARD_SUMMARY_CHARS],
        }
    return ("error" if failed else mode), usage, [by_id[t["id"]] for t in request["tasks"]]


def _plan_or_run(request, runner_exec):
    usage = {"estimated_usd": 0.0, "spent_usd": 0.0, "scanned_gb": 0.0}
    if runner_exec is None:
        state, summary = "dry_run", "Planned offline."
    else:
        # No host settings, group metadata or board/snapshot controls leave Orbit.
        manifest = {k: request[k] for k in ("schema", "provider", "bucket", "dry_run",
                                             "total_budget_usd", "max_gb", "workers")}
        manifest["tasks"] = [task.copy() for task in request["tasks"]]
        try:
            return _parse_result(runner_exec(manifest), request)
        except Exception:
            # Neither child diagnostics nor injected exceptions are safe to echo.
            state, summary = "error", "Cloud batch runner failed."
    return state, usage, [{"id": redact_cloud_text(task["id"]), "state": state, "summary": summary}
                          for task in request["tasks"]]


def build_telemetry_snapshot(result, *, title="Cloud batch telemetry") -> dict:
    """Only publish aggregate metrics, never prompts, task IDs or runner output."""
    usage, caps = result["usage"], result["caps"]
    mode = "dry_run" if result["dry_run"] else "live"
    return {
        "schema": SCHEMA_VERSION, "kind": "telemetry", "title": redact_cloud_text(title),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "metrics": [
            {"label": "Spend", "value": usage["spent_usd"], "limit": caps["total_budget_usd"],
             "unit": "USD", "note": f"Estimated {usage['estimated_usd']:g} USD"},
            {"label": "Scan", "value": usage["scanned_gb"], "limit": caps["max_gb"], "unit": "GB"},
            {"label": "Tasks", "value": result["task_count"]},
            {"label": "Mode / Bucket", "value": f"{mode} / {result['bucket']}",
             "status": result["state"]},
        ],
    }


def _board_summary(result, warning=""):
    usage, caps = result["usage"], result["caps"]
    lines = [
        f"Cloud batch {result['state']} ({result['bucket']}) | {result['task_count']} tasks | "
        f"spent {usage['spent_usd']:g}/{caps['total_budget_usd']:g} USD | "
        f"scanned {usage['scanned_gb']:g}/{caps['max_gb']:g} GB{warning}"
    ]
    for item in result["results"]:
        summary = " ".join(item["summary"].split())
        lines.append(f"{item['id']} [{item['state']}] {summary}".rstrip())
    return "\n".join(lines)[:MAX_BOARD_SUMMARY_CHARS].rstrip()


def run_cloud_batch(db, group_id, payload, *, config=None, runner_exec=None) -> dict:
    """Run synchronously. An injected runner takes the same manifest as stdin."""
    if store.get_group(db, group_id) is None:
        raise LookupError("Group not found.")
    request = validate_cloud_batch_request(payload)
    cfg = load_cloud_batch_config() if config is None else _config(config)
    if runner_exec is not None and not callable(runner_exec):
        raise TypeError("Expected a callable cloud batch runner.")
    if not request["dry_run"] and not (cfg["enabled"] and (cfg["runner"] or runner_exec is not None)):
        raise PermissionError(_DISABLED)
    with ExitStack() as stack:
        if runner_exec is None and cfg["enabled"] and cfg["runner"]:
            runner_exec = _verified_runner(cfg, stack)
        state, usage, results = _plan_or_run(request, runner_exec)
    result = {
        "schema": SCHEMA_VERSION, "provider": "cloud", "group_id": group_id, "state": state,
        "dry_run": request["dry_run"], "bucket": request["bucket"], "workers": request["workers"],
        "caps": {"total_budget_usd": request["total_budget_usd"], "max_gb": request["max_gb"]},
        "usage": usage, "task_count": len(results), "results": results,
        "board_event_id": None, "snapshot_published": False,
    }
    result["telemetry"] = build_telemetry_snapshot(result)
    warning = ""
    if request["publish_snapshot"] and cfg["snapshot_dir"]:
        try:
            hub.write_snapshot_atomic(cfg["snapshot_dir"], request["snapshot_name"], result["telemetry"])
            result["snapshot_published"] = True
        except (OSError, ValueError):
            # Preserve actual spend and completion even when the optional hub write fails.
            warning = " | Telemetry publication failed."
    result["board_summary"] = _board_summary(result, warning)
    if request["post_board"]:
        kind = "error" if state == "error" else "summary"
        event = store.add_group_event(db, group_id, kind, result["board_summary"])
        result["board_event_id"] = event["id"]
    return result
