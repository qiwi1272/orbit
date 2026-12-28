"""Plan and deliver terminal input for Orbit's interactive and structured sessions."""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path


def sibling(name):
    path = Path(__file__).resolve().with_name(name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


harnesses = sibling("orbit_harnesses")
CODEX_SUBMIT_DELAY = 0.5
AGY_SUBMIT_DELAY = 0.08
MAX_WRITE_CHUNK_BYTES = 16384


def _validate_input(text: str, submit: bool) -> None:
    if not isinstance(text, str) or "\x00" in text:
        raise ValueError("Input must be a string without NUL bytes.")
    if type(submit) is not bool:
        raise ValueError("submit must be a boolean.")


def plan_pty_writes(
    text: str, *, harness: str = "shell", submit: bool = True,
    bracketed_paste: bool = False, submit_delay: float | None = None,
) -> list[tuple[bytes, float]]:
    """Return each write and the delay in seconds to wait after that write."""
    _validate_input(text, submit)
    if type(bracketed_paste) is not bool:
        raise ValueError("bracketed_paste must be a boolean.")
    if not isinstance(harness, str) or harness not in harnesses.HARNESSES:
        raise ValueError("Invalid input harness.")
    if submit_delay is not None:
        if (isinstance(submit_delay, bool) or not isinstance(submit_delay, (int, float))
                or not 0.0 <= submit_delay <= 5.0):
            raise ValueError("submit_delay must be a number between 0 and 5 seconds.")

    if not submit:
        return [(text.encode("utf-8"), 0.0)] if text else []
    if harness == "shell" or not text:
        return [((text + "\r").encode("utf-8"), 0.0)]

    text = text.replace("\r\n", "\n")
    if bracketed_paste and "\n" in text:
        text = "\x1b[200~" + text + "\x1b[201~"
    body = text.encode("utf-8")
    writes = []
    start = 0
    while start + MAX_WRITE_CHUNK_BYTES < len(body):
        end = start + MAX_WRITE_CHUNK_BYTES
        # The next chunk cannot start on a UTF-8 continuation byte (10xxxxxx).
        while (body[end] & 0xC0) == 0x80:
            end -= 1
        writes.append((body[start:end], 0.0))
        start = end

    # Give the CLI time to finish processing the paste before sending Enter.
    delay = CODEX_SUBMIT_DELAY if harness == "codex" else AGY_SUBMIT_DELAY
    writes.append((body[start:], delay if submit_delay is None else float(submit_delay)))
    writes.append((b"\r", 0.0))
    return writes


async def send_pty_input(
    writer, session_id: int, text: str, *, harness: str = "shell", mode: str = "pty",
    submit: bool = True, bracketed_paste: bool = False, submit_delay: float | None = None,
    sleep=asyncio.sleep,
) -> int:
    """Write input in order and stop immediately on failure or cancellation."""
    if not isinstance(mode, str) or mode not in harnesses.MODES:
        raise ValueError("Invalid input mode.")
    if mode == "structured":
        _validate_input(text, submit)
        if not text:
            return 0
        data = text.encode("utf-8")
        await writer(session_id, data)
        return len(data)

    writes = plan_pty_writes(text, harness=harness, submit=submit,
                             bracketed_paste=bracketed_paste, submit_delay=submit_delay)
    total = 0
    for chunk, delay in writes:
        await writer(session_id, chunk)
        total += len(chunk)
        if delay > 0:
            await sleep(delay)
    return total


def build_codex_effort_args(effort: str | None) -> list[str]:
    """Build the Codex config override for a supported reasoning effort."""
    if effort is None:
        return []
    if not isinstance(effort, str) or effort not in harnesses.CODEX_EFFORTS:
        raise ValueError("Invalid Codex reasoning effort.")
    return ["-c", f"model_reasoning_effort={effort}"]
