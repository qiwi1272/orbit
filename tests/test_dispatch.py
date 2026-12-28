"""Offline dispatch tests with a local shell for the PTY roundtrip."""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import AsyncMock


def sibling(name):
    path = Path(__file__).resolve().parents[1] / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dispatch = sibling("orbit_dispatch")
orbit_pty = sibling("orbit_pty")


class WritePlanTests(unittest.TestCase):
    def test_shell_submit_writes_verbatim_text_and_enter_together(self):
        text = "a\r\nβ" * 5000
        self.assertEqual(dispatch.plan_pty_writes(text, bracketed_paste=True),
                         [(text.encode() + b"\r", 0.0)])

    def test_raw_writes_and_bare_enter(self):
        text = "a\r\nβ" * 5000
        for harness in ("shell", "codex", "agy"):
            with self.subTest(harness=harness):
                self.assertEqual(dispatch.plan_pty_writes("", harness=harness), [(b"\r", 0.0)])
                self.assertEqual(dispatch.plan_pty_writes("", harness=harness, submit=False), [])
                plan = dispatch.plan_pty_writes(text, harness=harness, submit=False, bracketed_paste=True)
                self.assertEqual(plan, [(text.encode(), 0.0)])

    def test_delayed_submit_and_single_line_paste(self):
        self.assertEqual((dispatch.CODEX_SUBMIT_DELAY, dispatch.AGY_SUBMIT_DELAY), (0.5, 0.08))
        for harness, default in (("codex", 0.5), ("agy", 0.08)):
            for delay in (None, 0, 0.37, 5):
                with self.subTest(harness=harness, delay=delay):
                    plan = dispatch.plan_pty_writes("go", harness=harness, bracketed_paste=True,
                                                    submit_delay=delay)
                    expected = default if delay is None else float(delay)
                    self.assertEqual(plan, [(b"go", expected), (b"\r", 0.0)])
                    self.assertIsInstance(plan[0][1], float)

    def test_multiline_normalizes_crlf_before_optional_wrapping(self):
        for harness in ("codex", "agy"):
            for paste in (True, False):
                with self.subTest(harness=harness, paste=paste):
                    plan = dispatch.plan_pty_writes("a\r\nb\rc", harness=harness,
                                                    bracketed_paste=paste, submit_delay=0.2)
                    body = b"\x1b[200~a\nb\rc\x1b[201~" if paste else b"a\nb\rc"
                    self.assertEqual(plan, [(body, 0.2), (b"\r", 0.0)])

    def test_utf8_boundaries_and_final_body_delay(self):
        limit = dispatch.MAX_WRITE_CHUNK_BYTES
        self.assertEqual(limit, 16384)
        for glyph in ("é", "界", "🚀"):
            with self.subTest(glyph=glyph):
                text = "a" * (limit - 1) + glyph * limit
                plan = dispatch.plan_pty_writes(text, harness="codex", submit_delay=0.4)
                self.assertEqual(plan[-1], (b"\r", 0.0))
                chunks, delays = zip(*plan[:-1])
                self.assertTrue(all(0 < len(chunk) <= limit for chunk in chunks))
                self.assertEqual("".join(chunk.decode() for chunk in chunks), text)
                self.assertEqual(delays, (0.0,) * (len(chunks) - 1) + (0.4,))

    def test_invalid_input_even_before_early_returns(self):
        for text in (None, b"", "bad\x00input"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                dispatch.plan_pty_writes(text)
        for kwargs in ({"harness": "unknown"}, {"harness": []},
                       {"submit": 1}, {"bracketed_paste": 0}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                dispatch.plan_pty_writes("", **kwargs)
        for delay in (True, False, "0.5", -0.1, 5.01, float("nan"), float("inf"), 10**400):
            with self.subTest(delay=delay), self.assertRaises(ValueError):
                dispatch.plan_pty_writes("", submit=False, submit_delay=delay)

    def test_codex_effort_args(self):
        self.assertEqual(dispatch.build_codex_effort_args(None), [])
        for effort in ("low", "medium", "high", "xhigh", "max", "ultra"):
            with self.subTest(effort=effort):
                self.assertEqual(dispatch.build_codex_effort_args(effort),
                                 ["-c", f"model_reasoning_effort={effort}"])
        for effort in ("", "HIGH", "unknown", " low", 1, []):
            with self.subTest(effort=effort), self.assertRaises(ValueError):
                dispatch.build_codex_effort_args(effort)


class SendInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_structured_writes_raw_text_once_or_nothing(self):
        writer, sleep = AsyncMock(), AsyncMock()
        text = "α\r\nβ"
        count = await dispatch.send_pty_input(writer, 9, text, mode="structured", harness="codex",
                                              bracketed_paste=True, sleep=sleep)
        self.assertEqual(count, len(text.encode()))
        self.assertEqual(await dispatch.send_pty_input(writer, 9, "", mode="structured"), 0)
        writer.assert_awaited_once_with(9, text.encode())
        sleep.assert_not_awaited()

    async def test_invalid_send_never_writes(self):
        writer = AsyncMock()
        for mode, text, submit in (("other", "go", True), ("pty", "x\0", True),
                                   ("structured", "x\0", True), ("structured", None, True),
                                   ("structured", "", 0)):
            with self.subTest(mode=mode, text=text, submit=submit), self.assertRaises(ValueError):
                await dispatch.send_pty_input(writer, 9, text, mode=mode, submit=submit)
        writer.assert_not_awaited()

    async def test_all_body_writes_then_delay_then_enter(self):
        events = []

        async def writer(session_id, chunk):
            events.append((session_id, chunk))

        async def sleep(delay):
            events.append(("sleep", delay))

        text = "界" * 6000 + "\r\nend"
        count = await dispatch.send_pty_input(writer, 7, text, harness="agy", bracketed_paste=True,
                                              submit_delay=0.25, sleep=sleep)
        body = b"\x1b[200~" + text.replace("\r\n", "\n").encode() + b"\x1b[201~"
        self.assertEqual(count, len(body) + 1)
        self.assertEqual(events[-2:], [("sleep", 0.25), (7, b"\r")])
        self.assertGreaterEqual(len(events[:-2]), 2)
        self.assertTrue(all(sid == 7 for sid, _ in events[:-2]))
        self.assertEqual(b"".join(chunk for _, chunk in events[:-2]), body)

    async def test_failed_body_write_stops_before_delay_and_enter(self):
        writer = AsyncMock(side_effect=BrokenPipeError)
        sleep = AsyncMock()
        with self.assertRaises(BrokenPipeError):
            await dispatch.send_pty_input(writer, 7, "go", harness="agy", sleep=sleep)
        writer.assert_awaited_once_with(7, b"go")
        sleep.assert_not_awaited()

    async def test_cancel_during_delay_does_not_submit(self):
        writer = AsyncMock()
        sleeping = asyncio.Event()

        async def sleep(delay):
            sleeping.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(
            dispatch.send_pty_input(writer, 7, "go", harness="codex", sleep=sleep)
        )
        await asyncio.wait_for(sleeping.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        writer.assert_awaited_once_with(7, b"go")

    async def test_live_shell_roundtrip(self):
        backend = orbit_pty.PtySessionBackend()
        self.addAsyncCleanup(backend.close_all)
        argv = ["/bin/sh", "-c", 'IFS= read -r line && printf "received=<%s>" "$line"']
        await backend.spawn(1, argv, "/", env={})

        async def wait_for_exit():
            async for event in backend.subscribe(1):
                if event["type"] == "exit":
                    return event["exit_code"]

        count = await dispatch.send_pty_input(backend.write, 1, "hello")
        self.assertEqual(count, len(b"hello\r"))
        self.assertEqual(await asyncio.wait_for(wait_for_exit(), 5), 0)
        self.assertIn(b"received=<hello>", backend.snapshot(1)["buffer"])


if __name__ == "__main__":
    unittest.main()
