"""Validated argv builders for unmodified agy, codex, and shell CLIs.

Python 3.9+ stdlib only. Never invokes shells, never sets shell=True, and never
reads credentials or internal CLI transcript files.
"""
from __future__ import annotations

import os
import re
import shutil
from typing import Any, Sequence

HARNESSES: tuple[str, ...] = ("agy", "codex", "shell")
MODES: tuple[str, ...] = ("pty", "structured")

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
PROJECT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,127}$")
CODEX_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

AGY_EFFORTS: tuple[str, ...] = ("none", "low", "medium", "high", "xhigh", "max")
AGY_MODES: tuple[str, ...] = ("accept-edits", "auto", "plan")
CODEX_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max", "ultra")
CODEX_SANDBOXES: tuple[str, ...] = ("read-only", "workspace-write", "danger-full-access")

MAX_PROMPT_CHARS = 65536
MAX_PATH_CHARS = 1024


def validate_executable(path: str) -> str:
    if not isinstance(path, str) or not path or "\x00" in path or not path.isprintable():
        raise ValueError("Executable path must be a non-empty printable string.")
    if not os.path.isabs(path):
        raise ValueError("Executable path must be absolute.")
    if not os.path.isfile(path) or not os.access(path, os.X_OK):
        raise ValueError(f"Executable is not accessible: {path}")
    return path


def resolve_executable(harness: str, override: str | None = None) -> str:
    if not isinstance(harness, str) or harness not in HARNESSES:
        raise ValueError(f"Unknown harness: {harness!r}.")
    if override is not None:
        return validate_executable(override)
    if harness in ("agy", "codex"):
        found = shutil.which(harness)
        if not found:
            raise ValueError(f"{harness} executable not found on PATH.")
        return validate_executable(found)
    candidates: list[str] = []
    env_shell = os.environ.get("SHELL")
    if env_shell:
        candidates.append(env_shell)
    found_bash = shutil.which("bash")
    if found_bash:
        candidates.append(found_bash)
    candidates.extend(("/bin/bash", "/bin/sh"))
    for candidate in candidates:
        try:
            return validate_executable(candidate)
        except ValueError:
            continue
    raise ValueError("No usable shell executable found.")


def validate_session_id(session_id: str) -> str:
    if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id):
        raise ValueError("Invalid session_id.")
    return session_id


def validate_cwd(path: str, *, must_exist: bool = False) -> str:
    if not isinstance(path, str) or not path or len(path) > MAX_PATH_CHARS:
        raise ValueError("Directory path must be a non-empty string.")
    if "\x00" in path or not path.isprintable():
        raise ValueError("Directory path contains unsupported control characters.")
    if not os.path.isabs(path):
        raise ValueError("Directory path must be absolute.")
    if must_exist and not os.path.isdir(path):
        raise ValueError(f"Directory does not exist: {path}")
    return path


def validate_prompt(prompt: str) -> str:
    if not isinstance(prompt, str):
        raise ValueError("Prompt must be a string.")
    if "\x00" in prompt:
        raise ValueError("Prompt must not contain NUL bytes.")
    if not prompt.strip():
        raise ValueError("Prompt must not be empty.")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError(f"Prompt exceeds maximum length of {MAX_PROMPT_CHARS} characters.")
    return prompt


def _validate_model(model: str) -> str:
    if not isinstance(model, str) or not MODEL_RE.fullmatch(model):
        raise ValueError("Invalid model identifier.")
    return model


def _validate_project_ref(project: str) -> str:
    if not isinstance(project, str) or not PROJECT_REF_RE.fullmatch(project):
        raise ValueError("Invalid project reference.")
    return project


def _validate_choice(value: str, allowed: tuple[str, ...], field: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"Invalid {field}: expected one of {', '.join(allowed)}.")
    return value


def _validate_codex_profile(profile: str) -> str:
    if not isinstance(profile, str) or not CODEX_PROFILE_RE.fullmatch(profile):
        raise ValueError("Invalid Codex profile name.")
    return profile


def _validate_add_dirs(add_dirs: Sequence[str]) -> list[str]:
    if isinstance(add_dirs, (str, bytes)):
        raise ValueError("add_dirs must be a sequence of directory paths, not a string.")
    return [validate_cwd(item) for item in add_dirs]


def _append_agy_common(
    argv: list[str],
    *,
    resume_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    agent_mode: str | None = None,
    project: str | None = None,
    add_dirs: Sequence[str] = (),
) -> None:
    if resume_id is not None:
        argv.extend(("--resume", validate_session_id(resume_id)))
    if model is not None:
        argv.extend(("--model", _validate_model(model)))
    if effort is not None:
        argv.extend(("--effort", _validate_choice(effort, AGY_EFFORTS, "effort")))
    if agent_mode is not None:
        argv.extend(("--mode", _validate_choice(agent_mode, AGY_MODES, "agent_mode")))
    if project is not None:
        argv.extend(("--project", _validate_project_ref(project)))
    for directory in _validate_add_dirs(add_dirs):
        argv.extend(("--add-dir", directory))


def build_agy_pty(
    executable: str | None = None,
    *,
    resume_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    agent_mode: str | None = None,
    project: str | None = None,
    add_dirs: Sequence[str] = (),
) -> list[str]:
    exe = resolve_executable("agy", executable)
    argv = [exe]
    _append_agy_common(
        argv,
        resume_id=resume_id,
        model=model,
        effort=effort,
        agent_mode=agent_mode,
        project=project,
        add_dirs=add_dirs,
    )
    return argv


def build_agy_headless(
    prompt: str | None = None,
    executable: str | None = None,
    *,
    resume_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    agent_mode: str | None = None,
    project: str | None = None,
    add_dirs: Sequence[str] = (),
    stream_input: bool = False,
) -> list[str]:
    exe = resolve_executable("agy", executable)
    argv = [exe]
    if stream_input:
        if prompt is not None:
            raise ValueError("Cannot specify prompt when stream_input=True.")
        argv.extend(("--input-format", "stream-json", "--output-format", "stream-json"))
        _append_agy_common(
            argv,
            resume_id=resume_id,
            model=model,
            effort=effort,
            agent_mode=agent_mode,
            project=project,
            add_dirs=add_dirs,
        )
        return argv
    clean_prompt = validate_prompt(prompt)  # type: ignore[arg-type]
    argv.extend(("--output-format", "stream-json"))
    _append_agy_common(
        argv,
        resume_id=resume_id,
        model=model,
        effort=effort,
        agent_mode=agent_mode,
        project=project,
        add_dirs=add_dirs,
    )
    # agy parses -p with the following token unless attached with '=';
    # attaching '-p=' also safely preserves prompts that begin with '-'.
    argv.append(f"-p={clean_prompt}")
    return argv


def build_codex_pty(
    executable: str | None = None,
    *,
    resume_id: str | None = None,
    resume_last: bool = False,
    cwd: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    profile: str | None = None,
    sandbox: str | None = None,
    add_dirs: Sequence[str] = (),
) -> list[str]:
    if resume_id is not None and resume_last:
        raise ValueError("Cannot specify both resume_id and resume_last.")
    exe = resolve_executable("codex", executable)
    opts: list[str] = []
    if cwd is not None:
        opts.extend(("-C", validate_cwd(cwd)))
    if model is not None:
        opts.extend(("-m", _validate_model(model)))
    if profile is not None:
        opts.extend(("-p", _validate_codex_profile(profile)))
    if effort is not None:
        opts.extend(("-c", f"model_reasoning_effort={_validate_choice(effort, CODEX_EFFORTS, 'effort')}"))
    if sandbox is not None:
        opts.extend(("-s", _validate_choice(sandbox, CODEX_SANDBOXES, "sandbox")))
    for directory in _validate_add_dirs(add_dirs):
        opts.extend(("--add-dir", directory))
    if resume_id is not None:
        return [exe, "resume", *opts, validate_session_id(resume_id)]
    if resume_last:
        return [exe, "resume", "--last", *opts]
    return [exe, *opts]


def build_codex_exec(
    prompt: str,
    executable: str | None = None,
    *,
    resume_id: str | None = None,
    resume_last: bool = False,
    cwd: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    sandbox: str | None = None,
    add_dirs: Sequence[str] = (),
    json_output: bool = True,
    skip_git_repo_check: bool = False,
) -> list[str]:
    if resume_id is not None and resume_last:
        raise ValueError("Cannot specify both resume_id and resume_last.")
    clean_prompt = validate_prompt(prompt)
    exe = resolve_executable("codex", executable)
    resuming = resume_id is not None or resume_last

    if resuming:
        # `codex exec resume` does not accept -C, -s, or --add-dir; pass cwd to the
        # process working directory instead.
        if cwd is not None or sandbox is not None or add_dirs:
            raise ValueError("codex exec resume does not accept cwd, sandbox, or add_dirs flags.")
        argv = [exe, "exec", "resume"]
        if json_output:
            argv.append("--json")
        if model is not None:
            argv.extend(("-m", _validate_model(model)))
        if effort is not None:
            argv.extend(("--effort", _validate_choice(effort, CODEX_EFFORTS, "effort")))
        if skip_git_repo_check:
            argv.append("--skip-git-repo-check")
        if resume_last:
            argv.extend(("--last", "--", clean_prompt))
        else:
            argv.extend(("--", validate_session_id(resume_id), clean_prompt))  # type: ignore[arg-type]
        return argv

    argv = [exe, "exec"]
    if json_output:
        argv.append("--json")
    if cwd is not None:
        argv.extend(("-C", validate_cwd(cwd)))
    if model is not None:
        argv.extend(("-m", _validate_model(model)))
    if effort is not None:
        argv.extend(("--effort", _validate_choice(effort, CODEX_EFFORTS, "effort")))
    if sandbox is not None:
        argv.extend(("-s", _validate_choice(sandbox, CODEX_SANDBOXES, "sandbox")))
    for directory in _validate_add_dirs(add_dirs):
        argv.extend(("--add-dir", directory))
    if skip_git_repo_check:
        argv.append("--skip-git-repo-check")
    argv.extend(("--", clean_prompt))
    return argv


def build_shell_pty(executable: str | None = None, *, login: bool = False) -> list[str]:
    exe = resolve_executable("shell", executable)
    return [exe, "-l"] if login else [exe]


def build_command(harness: str, mode: str = "pty", **kwargs: Any) -> list[str]:
    if not isinstance(harness, str) or harness not in HARNESSES:
        raise ValueError(f"Unknown harness: {harness!r}.")
    if not isinstance(mode, str) or mode not in MODES:
        raise ValueError(f"Unknown mode: {mode!r}.")
    if harness == "agy":
        return build_agy_pty(**kwargs) if mode == "pty" else build_agy_headless(**kwargs)
    if harness == "codex":
        return build_codex_pty(**kwargs) if mode == "pty" else build_codex_exec(**kwargs)
    if mode == "structured":
        raise ValueError("shell harness only supports pty mode.")
    return build_shell_pty(**kwargs)


def probe_harnesses() -> dict[str, str | None]:
    result: dict[str, str | None] = {}
    for name in HARNESSES:
        try:
            result[name] = resolve_executable(name)
        except ValueError:
            result[name] = None
    return result
