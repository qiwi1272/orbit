"""Concurrent headless agy and Codex runs using orbitd's SessionBackend API.

Use spawn() with a validated argv, or await run() for a one-shot prompt.
Use asyncio.gather on distinct session IDs for parallel dispatch. snapshot()
and subscribe() retain the daemon's raw bytes and state vocabulary. result()
and wait() provide the structured running/done/error status and summary.
"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
import importlib.util
import sys
import json
import os
from pathlib import Path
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


runtime = sibling("orbit_pty")
harnesses = runtime.harnesses
MAX_LINE_BYTES = 64 * 1024
MAX_SUMMARY_CHARS = 1024


def _clean(text: str) -> str:
    # Group summaries must also be safe to store as orbit_db printable text.
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())[:MAX_SUMMARY_CHARS]


def _text(value) -> str:
    if isinstance(value, dict):
        value = value.get("content") or value.get("text") or value.get("message") or value.get("summary")
    if isinstance(value, list):
        value = " ".join(part["text"] for part in value if isinstance(part, dict)
                         and part.get("type", "text") == "text" and isinstance(part.get("text"), str))
    return value if isinstance(value, str) else ""


class _Lines:
    """Frame bytes before decoding. Discard an oversized line through its LF."""

    def __init__(self):
        self.pending = bytearray()
        self.overflow = False

    def feed(self, chunk: bytes):
        parts = chunk.split(b"\n")
        for i, part in enumerate(parts):
            if not self.overflow:
                room = MAX_LINE_BYTES - len(self.pending)
                self.pending.extend(part[:room])
                self.overflow = len(part) > room
            if i < len(parts) - 1:
                if self.pending:
                    yield self.pending.decode("utf-8", "replace"), self.overflow
                self.pending.clear()
                self.overflow = False


class ExecSession(runtime.ProcessSession):
    def __init__(self, session_id, cols, rows):
        super().__init__(session_id, cols, rows)
        self._lines = {False: _Lines(), True: _Lines()}
        self._answer = self._plain = self._diagnostic = self._failure = ""
        self._stdin = None

    async def launch(self, argv, cwd, env):
        # Only agy stream input needs a writable pipe. An open, unused stdin
        # can leave one-shot CLIs waiting for additional prompt data forever.
        with ExitStack() as child:
            stdin = asyncio.subprocess.DEVNULL
            if argv[1:3] == ["--input-format", "stream-json"]:
                stdin, self.input_fd = os.pipe()
                child.callback(os.close, stdin)
                self._stdin = self.resources.enter_context(os.fdopen(self.input_fd, "wb", buffering=0))
            outputs = []
            for stderr in (False, True):
                reader, writer = os.pipe()
                self.resources.callback(os.close, reader)
                child.callback(os.close, writer)
                self.readers[reader] = stderr
                outputs.append(writer)
            self.process = await asyncio.create_subprocess_exec(
                *argv, cwd=cwd, env=env, stdin=stdin, stdout=outputs[0], stderr=outputs[1],
                start_new_session=True, close_fds=True,
            )

    async def close_stdin(self):
        async with self._write_lock:
            if self._stdin is not None:
                self._stdin.close()
                self.input_fd = None

    def output(self, chunk, stderr):
        super().output(chunk, stderr)
        self._parse(chunk, stderr)

    def _parse(self, chunk, stderr):
        for line, oversized in self._lines[stderr].feed(chunk):
            if stderr:
                self._diagnostic = _clean(line) or self._diagnostic
            else:
                self._record(line, oversized)

    def _record(self, line, oversized):
        line = line.strip()
        if not line:
            return
        try:
            record = json.loads(line) if not oversized and line.startswith("{") else None
        except (ValueError, RecursionError):
            record = None
        if not isinstance(record, dict):
            self._plain = _clean(line) or self._plain
            return

        kind = record.get("type")
        if (kind in ("error", "turn.failed") or record.get("is_error") is True
                or record.get("status") in ("error", "failed")):
            reason = record.get("error") or record.get("message") or record.get("result")
            self._failure = _clean(_text(reason)) or "Structured CLI reported an error."
            return

        # Codex can emit a transient error, retry and then complete the turn.
        if kind == "turn.completed" or (kind == "result" and record.get("status") == "success"):
            self._failure = ""

        # Ignore tool calls, reasoning, usage and other metadata after the reply.
        if kind == "item.completed":
            item = record.get("item")
            if not isinstance(item, dict) or item.get("type") != "agent_message":
                return
            text = _text(item)
        elif kind == "result" or (kind is None and "result" in record):
            text = _text(record.get("result")) or _text(record)
        elif kind in ("assistant", "message") and record.get("role", "assistant") == "assistant":
            text = _text(record.get("message")) or _text(record)
        elif kind in ("text", "agent_message", None):
            text = _text(record)
        else:
            return
        if text:
            if record.get("delta") is True:
                text = self._answer + text
            self._answer = text[:MAX_SUMMARY_CHARS]

    def exit_state(self):
        # Finish the last unterminated record on each stream independently.
        for stderr in self._lines:
            self._parse(b"\n", stderr)
        return "error" if self.process.returncode or self._failure else "exited"

    def result(self) -> dict[str, Any]:
        code = self.process.returncode if self.process else None
        state = {"starting": "running", "exited": "done"}.get(self.state, self.state)
        summary = _clean(self._answer) or self._plain
        if state == "error":
            summary = self._failure or self._diagnostic or self._plain or (
                "Failed to start CLI." if code is None else f"CLI exited with code {code}."
            )
        elif state == "done" and not summary:
            summary = self._diagnostic or "Completed."
        return {"session_id": self.session_id, "state": state, "exit_code": code, "summary": summary}


class ExecSessionBackend(runtime.SessionBackend):
    """Headless sessions. Resize records client dimensions without a terminal."""

    session_class = ExecSession

    def result(self, session_id: int) -> dict[str, Any]:
        return self._session(session_id).result()

    async def wait(self, session_id: int) -> dict[str, Any]:
        session = self._session(session_id)
        await session.done.wait()
        return session.result()

    async def close_stdin(self, session_id: int) -> None:
        """Send EOF after the last agy stream-input message."""
        await self._session(session_id).close_stdin()

    async def run(
        self, session_id: int, harness: str, prompt: str, cwd: str,
        env: dict[str, str] | None = None, **options: Any,
    ) -> dict[str, Any]:
        """Build a one-shot CLI argv and wait. Cancellation terminates this run."""
        argv = harnesses.build_command(harness, "structured", prompt=prompt, **options)
        await self.spawn(session_id, argv, cwd, env)
        session = self._session(session_id)
        try:
            await session.done.wait()
        except asyncio.CancelledError:
            await session.kill()
            raise
        return session.result()


ExecRunner = ExecSessionBackend
