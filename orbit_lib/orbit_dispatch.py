"""Plan and deliver terminal input for Orbit's interactive and structured sessions."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import importlib.util
import sys
from pathlib import Path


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
CODEX_SUBMIT_DELAY = 0.5
CODEX_MAX_SUBMIT_DELAY = 1.5
CODEX_CHUNK_DELAY = 0.02
AGY_SUBMIT_DELAY = 0.08
MAX_WRITE_CHUNK_BYTES = 16384


def codex_submit_delay(body_bytes: int, line_count: int = 1) -> float:
    """Give Codex time to process queued paste input before Enter."""
    # Allow up to one extra second for 8 KiB beyond 512 bytes or 50 line breaks.
    extra_bytes = max(0, body_bytes - 512)
    extra_lines = max(0, line_count - 1)
    return min(CODEX_MAX_SUBMIT_DELAY, CODEX_SUBMIT_DELAY + extra_bytes / 8192 + extra_lines / 50)


def _validate_input(text: str, submit: bool) -> None:
    if not isinstance(text, str) or "\x00" in text:
        raise ValueError("Input must be a string without NUL bytes.")
    if type(submit) is not bool:
        raise ValueError("submit must be a boolean.")


def _paste_closer(text: str, harness: str, submit: bool, bracketed_paste: bool) -> bytes:
    if submit and harness != "shell" and text and bracketed_paste and "\n" in text:
        return b"\x1b[201~"
    return b""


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
    body = text.encode("utf-8")
    closer = _paste_closer(text, harness, submit, bracketed_paste)
    if closer:
        body = b"\x1b[200~" + body + closer

    chunk_delay = 0.0
    if submit_delay is not None:
        delay = float(submit_delay)
    elif harness == "codex":
        delay = codex_submit_delay(len(body), text.count("\n") + 1)
        chunk_delay = CODEX_CHUNK_DELAY
    else:
        delay = AGY_SUBMIT_DELAY

    writes = []
    start = 0
    while start + MAX_WRITE_CHUNK_BYTES < len(body):
        end = start + MAX_WRITE_CHUNK_BYTES
        # Keep the closer detectable in a single successful write.
        if closer and end > len(body) - len(closer):
            end = len(body) - len(closer)
        # The next chunk cannot start on a UTF-8 continuation byte (10xxxxxx).
        while (body[end] & 0xC0) == 0x80:
            end -= 1
        writes.append((body[start:end], chunk_delay))
        start = end

    writes.append((body[start:], delay))
    writes.append((b"\r", 0.0))
    return writes


async def send_pty_input(
    writer, session_id: int, text: str, *, harness: str = "shell", mode: str = "pty",
    submit: bool = True, bracketed_paste: bool = False, submit_delay: float | None = None,
    sleep=asyncio.sleep, atomic_writer=None,
) -> int:
    """Write input in order, closing an interrupted paste without submitting it."""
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
    paste_closer = _paste_closer(text, harness, submit, bracketed_paste)
    if atomic_writer is not None:
        return await atomic_writer(session_id, writes, sleep=sleep, paste_closer=paste_closer)

    total = 0
    wrote_any = closer_sent = False
    try:
        for chunk, delay in writes:
            await writer(session_id, chunk)
            total += len(chunk)
            wrote_any = True
            if paste_closer and paste_closer in chunk:
                closer_sent = True
            if delay > 0:
                await sleep(delay)
    except BaseException:
        if paste_closer and wrote_any and not closer_sent:
            with suppress(Exception, asyncio.CancelledError):
                await writer(session_id, paste_closer)
        raise
    return total


def build_codex_effort_args(effort: str | None) -> list[str]:
    """Build the Codex config override for a supported reasoning effort."""
    if effort is None:
        return []
    if not isinstance(effort, str) or effort not in harnesses.CODEX_EFFORTS:
        raise ValueError("Invalid Codex reasoning effort.")
    return ["-c", f"model_reasoning_effort={effort}"]
