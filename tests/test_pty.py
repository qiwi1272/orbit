"""Linux PTY contract tests with local children only."""
from __future__ import annotations

import asyncio
import importlib.util
import os
from pathlib import Path
import signal
import sys
import unittest
from unittest.mock import patch


_path = Path(__file__).resolve().parents[1] / "orbit_lib" / "orbit_pty.py"
_spec = importlib.util.spec_from_file_location("orbit_pty", _path)
orbit_pty = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(orbit_pty)


def python(code):
    return [sys.executable, "-I", "-B", "-u", "-c", code]


async def collect(stream):
    async def drain():
        return [event async for event in stream]

    return await asyncio.wait_for(drain(), 5)


class PtyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.backend = orbit_pty.PtySessionBackend()
        self.addAsyncCleanup(self.backend.close_all)

    async def wait_for_output(self, marker):
        async def wait():
            while marker not in (snapshot := self.backend.snapshot(1))["buffer"]:
                self.assertEqual(snapshot["state"], "running", snapshot["buffer"][-200:])
                await asyncio.sleep(0.005)

        await asyncio.wait_for(wait(), 5)

    def assert_reaped(self, pid):
        with self.assertRaises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)

    async def test_controlling_terminal_env_resize_and_input(self):
        argv = python("""
import os
assert all(os.isatty(i) for i in range(3))
assert os.tcgetpgrp(0) == os.getpgrp()
with open('/dev/tty', 'wb', buffering=0) as tty:
    tty.write(b'console ')
print(os.getcwd(), os.environ['TERM'], os.environ['ORBIT_SESSION_ID'], *os.get_terminal_size())
line = input()
print('answer', line, *os.get_terminal_size())
""")
        env = {"ORBIT_SESSION_ID": "1"}
        with patch.dict(os.environ):
            os.environ.pop("TERM", None)
            info = await self.backend.spawn(1, argv, "/tmp", env, 81, 26)
        self.assertEqual(info, {"pid": info["pid"], "state": "running", "cols": 81, "rows": 26})
        self.assertEqual(env, {"ORBIT_SESSION_ID": "1"})
        await self.wait_for_output(b"console /tmp xterm-256color 1 81 26")
        await self.backend.resize(1, 500, 200)
        stream = self.backend.subscribe(1)
        await self.backend.write(1, b"hello\r")
        await collect(stream)
        snap = self.backend.snapshot(1)
        self.assertEqual((snap["cols"], snap["rows"]), (500, 200))
        self.assertIn(b"answer hello 500 200", snap["buffer"])
        self.assert_reaped(info["pid"])

    async def test_fanout_exit_and_reuse(self):
        argv = ["/bin/sh", "-c", 'read line; printf "got=%s %s" "$line" "$TERM"; exit 7']
        info = await self.backend.spawn(1, argv, "/", {"TERM": "vt100"})
        self.assertEqual((info["cols"], info["rows"]), (120, 36))
        left, right = self.backend.subscribe(1), self.backend.subscribe(1)
        await self.backend.write(1, b"one\r")
        events = await collect(left)
        self.assertEqual(events, await collect(right))
        self.assertEqual(events[-2:], [
            {"type": "state", "state": "exited"},
            {"type": "exit", "exit_code": 7, "signal": None},
        ])
        out = [e for e in events if e["type"] == "output"]
        snap = self.backend.snapshot(1)
        self.assertEqual((snap["session_id"], snap["state"], snap["exit_code"]), (1, "exited", 7))
        self.assertEqual([e["seq"] for e in out], list(range(1, snap["seq"] + 1)))
        self.assertEqual(b"".join(e["data"] for e in out), snap["buffer"])
        self.assertIn(b"got=one vt100", snap["buffer"])
        self.assertEqual((await collect(self.backend.subscribe(1)))[-1], events[-1])
        await self.backend.kill(1)
        self.assertEqual(self.backend.snapshot(1), snap)
        with self.assertRaises(RuntimeError):
            await self.backend.write(1, b"x")
        with self.assertRaises(RuntimeError):
            await self.backend.resize(1, 80, 24)
        await self.backend.spawn(1, ["/bin/sh", "-c", "printf fresh"], "/")
        await collect(self.backend.subscribe(1))
        self.assertEqual(self.backend.snapshot(1)["buffer"], b"fresh")

    async def test_large_write_handles_partial_writes(self):
        argv = python("""
import sys, tty
tty.setraw(0)
print("ready")
data = sys.stdin.buffer.read(131072)
print("complete" if data == bytes(range(256)) * 512 else "corrupt")
""")
        await self.backend.spawn(1, argv, "/")
        await self.wait_for_output(b"ready")
        stream = self.backend.subscribe(1)
        await asyncio.wait_for(self.backend.write(1, bytes(range(256)) * 512), 5)
        await collect(stream)
        self.assertIn(b"complete", self.backend.snapshot(1)["buffer"])

    async def start_raw_echo(self):
        argv = python("""
import os, tty
tty.setraw(0)
print("ready")
while True:
    os.write(1, os.read(0, 4096))
""")
        await self.backend.spawn(1, argv, "/")
        await self.wait_for_output(b"ready\n")

    async def test_write_all_keeps_keystrokes_after_paste_and_enter(self):
        await self.start_raw_echo()
        sleeping = asyncio.Event()
        closer = b"\x1b[201~"
        writes = [(b"\x1b[200~first\n", 0.02), (b"second" + closer, 0.02), (b"\r", 0)]

        async def sleep(delay):
            sleeping.set()
            await asyncio.sleep(delay)

        async def type_key():
            await sleeping.wait()
            await self.backend.write(1, b"X")

        count, _ = await asyncio.wait_for(asyncio.gather(
            self.backend.write_all(1, writes, sleep=sleep, paste_closer=closer), type_key(),
        ), 5)
        expected = b"\x1b[200~first\nsecond\x1b[201~\r"
        self.assertEqual(count, len(expected))
        await self.wait_for_output(b"X")
        self.assertEqual(self.backend.snapshot(1)["buffer"], b"ready\n" + expected + b"X")

    async def test_write_all_cancellation_closes_paste_without_enter(self):
        await self.start_raw_echo()
        sleeping = asyncio.Event()

        async def sleep(delay):
            sleeping.set()
            await asyncio.Event().wait()

        writes = [(b"\x1b[200~first\n", 0.02), (b"second\x1b[201~", 0), (b"\r", 0)]
        task = asyncio.create_task(self.backend.write_all(
            1, writes, sleep=sleep, paste_closer=b"\x1b[201~",
        ))
        await asyncio.wait_for(sleeping.wait(), 5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(self.backend.write(1, b"X"), 5)
        await self.wait_for_output(b"X")
        self.assertEqual(self.backend.snapshot(1)["buffer"], b"ready\n\x1b[200~first\n\x1b[201~X")

    async def test_write_all_preserves_timeout_when_closing_paste_fails(self):
        session = orbit_pty.PtySession(1, 80, 24)
        attempts = []
        closer = b"\x1b[201~"

        async def write(chunk):
            attempts.append(chunk)
            if chunk == closer:
                raise BrokenPipeError()
            if chunk == b"blocked":
                await asyncio.Event().wait()

        writes = [(b"\x1b[200~", 0), (b"blocked", 0), (closer, 0), (b"\r", 0)]
        with patch.object(session, "_write_raw", write):
            with self.assertRaisesRegex(RuntimeError, "Session input timed out"):
                await session.write_all(writes, per_write_timeout=0.02, paste_closer=closer)
        self.assertEqual(attempts, [b"\x1b[200~", b"blocked", closer])

    async def test_ring_tail_and_slow_subscriber(self):
        argv = python("import sys; input(); sys.stdout.buffer.write(b'0123456789' * 200000 + b'end')")
        await self.backend.spawn(1, argv, "/")
        slow, fast = self.backend.subscribe(1), self.backend.subscribe(1)
        await self.backend.write(1, b"\r")
        events = await collect(fast)
        snap = self.backend.snapshot(1)
        self.assertEqual(orbit_pty.DEFAULT_RING_BYTES, 262144)
        self.assertEqual(snap["buffer"], (b"0123456789" * 26215 + b"end")[-262144:])
        delayed = await collect(slow)
        self.assertEqual(delayed[-1], {"type": "exit", "exit_code": 0, "signal": None})
        self.assertLess(sum(len(e.get("data", b"")) for e in delayed), 2000000)
        for stream in (events, delayed):
            chunks = [e for e in stream if e["type"] == "output"]
            self.assertEqual(chunks[-1]["seq"], snap["seq"])
            self.assertTrue(b"".join(e["data"] for e in chunks).endswith(b"end"))

    async def test_kill_wakes_blocked_writer(self):
        argv = python("import signal, tty; tty.setraw(0); print('ready'); signal.pause()")
        await self.backend.spawn(1, argv, "/")
        await self.wait_for_output(b"ready")
        writer = asyncio.create_task(self.backend.write(1, b"x" * 131072))
        await asyncio.sleep(0)
        self.assertFalse(writer.done())
        await asyncio.wait_for(self.backend.kill(1), 5)
        with self.assertRaises(RuntimeError):
            await asyncio.wait_for(writer, 5)

    async def test_manager_callback_adapter(self):
        manager = orbit_pty.PtyManager()
        self.addAsyncCleanup(manager.close_all)
        await manager.spawn(1, ["/bin/sh", "-c", "read line; printf done"], "/")
        left, right = [], []

        async def receive(event):
            right.append(event)

        sync = manager.subscribe(1, left.append)
        asynchronous = manager.subscribe(1, receive)
        stream = manager.subscribe(1)
        await manager.write(1, b"start\r")
        expected = await collect(stream)
        await asyncio.wait_for(asyncio.gather(sync, asynchronous), 5)
        self.assertEqual(left, expected)
        self.assertEqual(right, expected)

    async def test_kill_group_escalation_and_reaping(self):
        argv = python("""
import signal
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print('ready')
signal.pause()
""")
        info = await self.backend.spawn(1, argv, "/")
        await self.wait_for_output(b"ready")
        pid = info["pid"]
        self.assertEqual(os.getsid(pid), pid)
        self.assertEqual(os.getpgid(pid), pid)
        stream = self.backend.subscribe(1)
        with patch.object(os, "killpg", wraps=os.killpg) as send:
            await asyncio.wait_for(self.backend.kill(1, grace_seconds=0.05), 5)
            send.assert_any_call(pid, signal.SIGTERM)
            send.assert_any_call(pid, signal.SIGKILL)
        self.assert_reaped(pid)
        self.assertEqual(self.backend.snapshot(1)["state"], "error")
        self.assertEqual((await collect(stream))[-1]["signal"], signal.SIGKILL)
        await self.backend.kill(1)

    async def test_group_signal_reaches_child_and_parent_reaps_it(self):
        argv = python("""
import os, signal
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = os.fork()
if child == 0:
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.alarm(2)
    print("child ready")
    signal.pause()
    os._exit(1)
_, status = os.waitpid(child, 0)
print("child signal", os.WTERMSIG(status))
""")
        await self.backend.spawn(1, argv, "/")
        await self.wait_for_output(b"child ready")
        await asyncio.wait_for(self.backend.kill(1), 5)
        snap = self.backend.snapshot(1)
        self.assertEqual(snap["exit_code"], 0)
        self.assertIn(b"child signal 15", snap["buffer"])

    async def test_cancelled_kill_still_escalates(self):
        argv = python("""
import signal
signal.signal(signal.SIGTERM, lambda *_: print("stopping"))
print("ready")
while True:
    signal.pause()
""")
        info = await self.backend.spawn(1, argv, "/")
        await self.wait_for_output(b"ready")
        stream = self.backend.subscribe(1)
        stop = asyncio.create_task(self.backend.kill(1, grace_seconds=0.3))
        await self.wait_for_output(b"stopping")
        stop.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await stop
        self.assertEqual((await collect(stream))[-1]["signal"], signal.SIGKILL)
        self.assert_reaped(info["pid"])

    async def test_failed_exec_and_shutdown_close_fds(self):
        before = len(os.listdir("/proc/self/fd"))
        with self.assertRaises(OSError):
            await self.backend.spawn(1, ["/dev/null/missing"], "/")
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)
        children = [await self.backend.spawn(i, python("input()"), "/") for i in (1, 2)]
        await asyncio.wait_for(self.backend.kill_all(), 5)
        for child in children:
            self.assert_reaped(child["pid"])
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)

    async def test_validation_and_unknown_session(self):
        for argv in ([], "/bin/sh", ["/bin/sh", "bad\0arg"], ["/bin/sh", 1]):
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                await self.backend.spawn(1, argv, "/")
        cmd = python("input()")
        with self.assertRaises(ValueError):
            await self.backend.spawn(1, cmd, "relative")
        for cols, rows in ((19, 5), (501, 5), (20, 4), (20, 201)):
            with self.subTest(cols=cols, rows=rows), self.assertRaises(ValueError):
                await self.backend.spawn(1, cmd, "/", cols=cols, rows=rows)
        await self.backend.spawn(1, cmd, "/", cols=20, rows=5)
        with self.assertRaises(ValueError):
            await self.backend.spawn(1, cmd, "/")
        with self.assertRaises(ValueError):
            await self.backend.resize(1, 99, 201)
        with self.assertRaises(LookupError):
            self.backend.snapshot(2)
        with self.assertRaises(LookupError):
            self.backend.subscribe(2)
        with self.assertRaises(LookupError):
            await self.backend.write(2, b"")
        with self.assertRaises(LookupError):
            await self.backend.resize(2, 80, 24)
        with self.assertRaises(LookupError):
            await self.backend.kill(2)

    async def test_ring_trim_preserves_utf8_and_escape_boundaries(self):
        # Craft output exceeding 256 KiB where naive slicing lands inside a CSI sequence and a UTF-8 glyph.
        buf = bytearray(b"a" * 20 + b"\x1b[38;2;200;100;50m" + b"x" * orbit_pty.DEFAULT_RING_BYTES)
        self.assertTrue(orbit_pty._trim_clean(buf, orbit_pty.DEFAULT_RING_BYTES))
        self.assertLessEqual(len(buf), orbit_pty.DEFAULT_RING_BYTES)
        # Force cut strictly inside CSI
        csi = b"\x1b[38;2;181;137;0m"
        target = b"Z" * (orbit_pty.DEFAULT_RING_BYTES - 5)
        buf2 = bytearray(b"Q" * 100 + csi + target)
        # cut will be len(buf2) - DEFAULT_RING_BYTES = 100 + len(csi) - 5 (inside CSI)
        self.assertTrue(orbit_pty._trim_clean(buf2, orbit_pty.DEFAULT_RING_BYTES))
        self.assertTrue(buf2.startswith(b"ZZZ"), buf2[:20])
        buf2.decode("utf-8")
        # Force cut strictly inside a 3-byte UTF-8 box-drawing char (\xe2\x94\x80)
        glyph = "─".encode("utf-8")
        buf3 = bytearray(b"A" + glyph * 20 + b"B" * (orbit_pty.DEFAULT_RING_BYTES - 1))
        self.assertTrue(orbit_pty._trim_clean(buf3, orbit_pty.DEFAULT_RING_BYTES))
        self.assertFalse(0x80 <= buf3[0] <= 0xBF)
        buf3.decode("utf-8")

    async def test_alt_screen_and_mouse_modes_restored_after_ring_eviction(self):
        session = orbit_pty.ProcessSession(99, 80, 24)
        # Emit startup modes once (split across chunks), then flood past DEFAULT_RING_BYTES
        session.output(b"\x1b[?1049h\x1b[?1002h\x1b[?1003h\x1b[?10", False)
        session.output(b"06h\x1b[?2004h\x1b[?1004h\x1b[>4;2m\x1b[>5u\x1b[?25l", False)
        session.output(b"\x1b[2J\x1b[Hframe1\n" + (b"line\n" * 60000), False)
        snap = session.snapshot()
        buf = snap["buffer"]
        self.assertLessEqual(len(buf), orbit_pty.DEFAULT_RING_BYTES)
        for seq in (b"\x1b[?1049h", b"\x1b[?1002h", b"\x1b[?1003h", b"\x1b[?1004h",
                    b"\x1b[?1006h", b"\x1b[?2004h", b"\x1b[>4;2m", b"\x1b[>5u", b"\x1b[?25l"):
            self.assertIn(seq, buf, f"Missing restored mode sequence {seq!r}")
        # Resetting alt screen & mouse modes clears them from the preamble
        session.output(b"\x1b[?1049l\x1b[?1002l\x1b[?1003l\x1b[?1004l\x1b[?1006l\x1b[?2004l", False)
        session.output(b"\x1b[>4m\x1b[<1u\x1b[?25h" + (b"plain\n" * 50000), False)
        snap2 = session.snapshot()
        self.assertNotIn(b"\x1b[?1049h", snap2["buffer"])
        self.assertNotIn(b"\x1b[?1006h", snap2["buffer"])
        self.assertNotIn(b"\x1b[?2004h", snap2["buffer"])

    async def test_codex_clear_home_j_preserved_after_ring_overflow(self):
        session = orbit_pty.PtySession(2, 80, 24)
        session.output(
            b"\x1b[?1049h\x1b[?1000h\x1b[?1002h\x1b[?1003h\x1b[?1004h\x1b[?1006h\x1b[?2004h",
            False,
        )
        session.output(b"STALE_BEFORE_CLEAR\n" * 10000, False)
        session.output(b"\x1b[1;1H\x1b[JFRAME_MARKER\n" + (b"x" * 200000), False)
        buf = session.snapshot()["buffer"]
        self.assertLessEqual(len(buf), orbit_pty.DEFAULT_RING_BYTES)
        for seq in (b"\x1b[?1049h", b"\x1b[?1000h", b"\x1b[?1006h"):
            self.assertIn(seq, buf, f"Missing restored mode sequence {seq!r}")
        self.assertIn(b"\x1b[1;1H\x1b[JFRAME_MARKER", buf)
        self.assertNotIn(b"STALE_BEFORE_CLEAR", buf)

    async def test_same_size_resize_sends_sigwinch(self):
        argv = python("""
import signal, sys
hits = []
signal.signal(signal.SIGWINCH, lambda *_: hits.append(1))
print("ready")
line = sys.stdin.readline()
print(f"winch={len(hits)}")
""")
        await self.backend.spawn(1, argv, "/", cols=80, rows=24)
        await self.wait_for_output(b"ready")
        await self.backend.resize(1, 80, 24)
        await asyncio.sleep(0.1)
        stream = self.backend.subscribe(1)
        await self.backend.write(1, b"\r")
        await collect(stream)
        buf = self.backend.snapshot(1)["buffer"]
        self.assertIn(b"winch=1", buf, buf)


if __name__ == "__main__":
    unittest.main()
