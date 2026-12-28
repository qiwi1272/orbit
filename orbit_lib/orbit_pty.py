"""Linux PTY sessions for orbitd. All mutable session state lives on its asyncio loop.

Pass argv from orbit_harnesses.build_command and the daemon's child environment.
Subscribe and snapshot on the same loop before awaiting network I/O. A gap in
output sequence numbers means a slow client should replay a fresh snapshot.
"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack, suppress
import fcntl
import importlib.util
import inspect
import math
import os
from pathlib import Path
import pty
import signal
import struct
import sys
import termios
from typing import Any, AsyncIterator, Callable
import weakref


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

DEFAULT_COLS, DEFAULT_ROWS = 120, 36
MIN_COLS, MAX_COLS = 20, 500
MIN_ROWS, MAX_ROWS = 5, 200
DEFAULT_RING_BYTES = 256 * 1024
_CHUNK_BYTES = 8192
_QUEUE_SIZE = DEFAULT_RING_BYTES // _CHUNK_BYTES


def _validate_dimensions(cols: int, rows: int) -> None:
    if type(cols) is not int or not MIN_COLS <= cols <= MAX_COLS:
        raise ValueError(f"cols must be between {MIN_COLS} and {MAX_COLS}.")
    if type(rows) is not int or not MIN_ROWS <= rows <= MAX_ROWS:
        raise ValueError(f"rows must be between {MIN_ROWS} and {MAX_ROWS}.")


def _winsize(fd: int, cols: int, rows: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


_TRACKED_DEC_MODES = (1, 1000, 1002, 1003, 1004, 1006, 1007, 2004)
_ALT_SCREEN_MODES = (47, 1047, 1049)
_ALT_CLEAR_MARKERS = (b"\x1b[2J", b"\x1b[1;1H\x1b[J", b"\x1b[?1049h", b"\x1b[?1047h", b"\x1b[?47h")
_OSC_DCS_PREFIXES = (b"\x1b]", b"\x1bP", b"\x1b_", b"\x1b^")


def _parse_int_list(raw: bytes) -> list[int]:
    if not raw:
        return []
    values: list[int] = []
    for part in raw.split(b";"):
        if not part:
            values.append(0)
        elif part.isdigit():
            values.append(int(part))
        else:
            return []
    return values


class _TerminalState:
    """Tracks persistent terminal modes so ring eviction never breaks scrolling or alt screen."""

    def __init__(self) -> None:
        self.alt_screen: int | None = None
        self.dec_modes: set[int] = set()
        self.cursor_hidden: bool = False
        self.autowrap_off: bool = False
        self.modify_other_keys: int | None = None
        self.kitty_kbd: list[int] = []
        self._tail: bytes = b""

    def reset(self) -> None:
        self.alt_screen = None
        self.dec_modes.clear()
        self.cursor_hidden = False
        self.autowrap_off = False
        self.modify_other_keys = None
        self.kitty_kbd.clear()

    def is_default(self) -> bool:
        return (
            self.alt_screen is None
            and not self.dec_modes
            and not self.cursor_hidden
            and not self.autowrap_off
            and self.modify_other_keys is None
            and not self.kitty_kbd
        )

    def feed(self, chunk: bytes) -> None:
        if not self._tail and b"\x1b" not in chunk:
            return
        data = self._tail + chunk
        self._tail = b""
        n = len(data)
        i = 0
        while i < n:
            esc = data.find(b"\x1b", i)
            if esc == -1:
                break
            if esc + 1 >= n:
                self._tail = data[esc:]
                break
            nxt = data[esc + 1]
            if nxt == 0x63:  # ESC c (RIS)
                self.reset()
                i = esc + 2
                continue
            if nxt == 0x5B:  # ESC [ (CSI)
                limit = min(n, esc + 66)
                j = esc + 2
                while j < limit and not (0x40 <= data[j] <= 0x7E):
                    j += 1
                if j >= n:
                    if n - esc <= 64:
                        self._tail = data[esc:]
                    break
                if j < limit:
                    self._apply_csi(data[esc + 2:j], data[j])
                    i = j + 1
                else:
                    i = esc + 2
                continue
            i = esc + 2

    def _apply_csi(self, params: bytes, final: int) -> None:
        if params.startswith(b"?") and final in (0x68, 0x6C):  # h / l
            enable = final == 0x68
            for code in _parse_int_list(params[1:]):
                if code in _ALT_SCREEN_MODES:
                    if enable:
                        self.alt_screen = code
                    elif self.alt_screen == code:
                        self.alt_screen = None
                elif code in _TRACKED_DEC_MODES:
                    if enable:
                        self.dec_modes.add(code)
                    else:
                        self.dec_modes.discard(code)
                elif code == 25:
                    self.cursor_hidden = not enable
                elif code == 7:
                    self.autowrap_off = not enable
        elif params.startswith(b">") and final == 0x6D:  # m (modifyOtherKeys)
            vals = _parse_int_list(params[1:])
            if vals and vals[0] == 4:
                val = vals[1] if len(vals) >= 2 else 0
                self.modify_other_keys = val if val > 0 else None
        elif params.startswith(b">") and final == 0x75:  # u (push kitty keyboard)
            vals = _parse_int_list(params[1:])
            flags = vals[0] if vals else 0
            self.kitty_kbd.append(flags)
            if len(self.kitty_kbd) > 8:
                del self.kitty_kbd[:-8]
        elif params.startswith(b"<") and final == 0x75:  # u (pop kitty keyboard)
            vals = _parse_int_list(params[1:])
            count = vals[0] if vals and vals[0] > 0 else 1
            if count >= len(self.kitty_kbd):
                self.kitty_kbd.clear()
            else:
                del self.kitty_kbd[-count:]

    def preamble(self, *, clear_screen: bool = False) -> bytes:
        if self.is_default():
            return b""
        parts: list[bytes] = []
        if self.alt_screen is not None:
            parts.append(f"\x1b[?{self.alt_screen}h".encode("ascii"))
        parts.append(b"\x1b[r\x1b[0m\x1b[H")
        if clear_screen:
            parts.append(b"\x1b[2J\x1b[H")
        for mode in sorted(self.dec_modes):
            parts.append(f"\x1b[?{mode}h".encode("ascii"))
        if self.autowrap_off:
            parts.append(b"\x1b[?7l")
        if self.modify_other_keys is not None:
            parts.append(f"\x1b[>4;{self.modify_other_keys}m".encode("ascii"))
        for flags in self.kitty_kbd:
            parts.append(f"\x1b[>{flags}u".encode("ascii"))
        if self.cursor_hidden:
            parts.append(b"\x1b[?25l")
        return b"".join(parts)


def _find_osc_end(buf: bytearray, limit: int) -> int | None:
    window = bytes(buf[:limit])
    bel = window.find(b"\x07")
    st = window.find(b"\x1b\\")
    if bel != -1 and (st == -1 or bel < st):
        return bel + 1
    if st != -1:
        return st + 2
    return None


def _trim_clean(buf: bytearray, max_bytes: int) -> bool:
    """Trim buf to <= max_bytes without splitting ANSI escape sequences or UTF-8 chars."""
    if len(buf) <= max_bytes:
        return False
    cut = len(buf) - max_bytes
    prefix = bytes(buf[max(0, cut - 128):cut])
    del buf[:cut]
    esc = prefix.rfind(b"\x1b")
    if esc != -1 and buf:
        tail = prefix[esc:]
        if tail == b"\x1b":
            b0 = buf[0]
            if b0 == 0x5B:  # CSI
                limit = min(len(buf), 128)
                for idx in range(1, limit):
                    if 0x40 <= buf[idx] <= 0x7E:
                        del buf[:idx + 1]
                        break
            elif b0 in (0x5D, 0x50, 0x5F, 0x5E):  # OSC/DCS/APC/PM
                end = _find_osc_end(buf, min(len(buf), 512))
                if end is not None:
                    del buf[:end]
            else:
                del buf[:1]
        elif tail.startswith(b"\x1b[") and not any(0x40 <= b <= 0x7E for b in tail[2:]):
            limit = min(len(buf), 128)
            for idx in range(limit):
                if 0x40 <= buf[idx] <= 0x7E:
                    del buf[:idx + 1]
                    break
        elif tail[:2] in _OSC_DCS_PREFIXES and b"\x07" not in tail[2:] and b"\x1b\\" not in tail[2:]:
            end = _find_osc_end(buf, min(len(buf), 512))
            if end is not None:
                del buf[:end]
    dropped = 0
    while buf and dropped < 3 and 0x80 <= buf[0] <= 0xBF:
        del buf[0]
        dropped += 1
    return True


class ProcessSession:
    """Shared non-blocking fd, process-group and event handling for both backends."""

    def __init__(self, session_id: int, cols: int, rows: int):
        self.session_id = session_id
        self.cols, self.rows = cols, rows
        self.state = "starting"
        self.process = None
        self.started = asyncio.Event()
        self.done = asyncio.Event()
        self.loop = asyncio.get_running_loop()
        self.resources = ExitStack()
        self.readers: dict[int, bool] = {}  # fd -> is stderr
        self.input_fd = None
        self._write_lock = asyncio.Lock()
        self._writable = None
        self._watcher = None
        self._escalation = None
        self._forced = False
        self._subscribers = weakref.WeakSet()
        self.buffer = bytearray()
        self._term_state = _TerminalState()
        self._trimmed = False
        self.seq = 0

    async def launch(self, argv, cwd, env):
        raise NotImplementedError

    async def start(self, argv, cwd, env) -> dict[str, Any]:
        try:
            await self.launch(argv, cwd, env)
            for fd in self.readers:
                os.set_blocking(fd, False)
                self.loop.add_reader(fd, self._read, fd)
            if self.input_fd is not None:
                os.set_blocking(self.input_fd, False)
            self.state = "running"
            self._watcher = self.loop.create_task(self._watch())
            return {"pid": self.process.pid, "state": self.state, "cols": self.cols, "rows": self.rows}
        except BaseException:
            if self.process is not None:
                self._signal(signal.SIGKILL)
                await self.process.wait()
            self._finish("error")
            raise
        finally:
            self.started.set()

    def _read(self, fd: int) -> bool:
        try:
            chunk = os.read(fd, _CHUNK_BYTES)
        except BlockingIOError:
            return False
        except OSError:
            # Linux returns EIO when the last slave fd is closed.
            chunk = b""
        if not chunk:
            self.loop.remove_reader(fd)
            del self.readers[fd]
            return False
        self.output(chunk, self.readers[fd])
        return True

    def output(self, chunk: bytes, stderr: bool) -> None:
        self._term_state.feed(chunk)
        self.buffer.extend(chunk)
        if _trim_clean(self.buffer, DEFAULT_RING_BYTES):
            self._trimmed = True
        self.seq += 1
        self._publish({"type": "output", "seq": self.seq, "data": chunk})

    def _publish(self, event: dict[str, Any]) -> None:
        for queue in self._subscribers:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(event.copy())

    def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        # Register synchronously, even if the first __anext__ happens after exit.
        queue = asyncio.Queue(maxsize=_QUEUE_SIZE)
        if self.done.is_set():
            queue.put_nowait(self._exit_event())
        else:
            self._subscribers.add(queue)

        async def events():
            try:
                while True:
                    event = await queue.get()
                    terminal = event["type"] == "exit"
                    yield event
                    if terminal:
                        return
            finally:
                self._subscribers.discard(queue)

        return events()

    def _exit_event(self):
        code = self.process.returncode if self.process else None
        if code is not None and code < 0:
            return {"type": "exit", "exit_code": None, "signal": -code}
        return {"type": "exit", "exit_code": code, "signal": None}

    def _snapshot_buffer(self) -> bytes:
        if not self._trimmed or self._term_state.is_default():
            return bytes(self.buffer)
        if self._term_state.alt_screen is not None:
            idx = max(self.buffer.rfind(marker) for marker in _ALT_CLEAR_MARKERS)
            if idx >= 0:
                preamble = self._term_state.preamble(clear_screen=False)
                body = bytearray(self.buffer[idx:])
            else:
                preamble = self._term_state.preamble(clear_screen=True)
                body = bytearray(self.buffer)
        else:
            preamble = self._term_state.preamble(clear_screen=False)
            body = bytearray(self.buffer)
        _trim_clean(body, max(0, DEFAULT_RING_BYTES - len(preamble)))
        return preamble + bytes(body)

    def snapshot(self):
        return {
            "session_id": self.session_id, "state": self.state,
            "pid": self.process.pid if self.process and not self.done.is_set() else None,
            "exit_code": self.process.returncode if self.process else None,
            "cols": self.cols, "rows": self.rows, "buffer": self._snapshot_buffer(), "seq": self.seq,
        }

    def _check_running(self):
        if self.state != "running" or self.process.returncode is not None:
            raise RuntimeError("Session is no longer running.")

    def _wake_writer(self):
        if self._writable is not None:
            self.loop.remove_writer(self.input_fd)
            if not self._writable.done():
                self._writable.set_result(None)
            self._writable = None

    async def _write_raw(self, data: bytes) -> None:
        """Write one chunk while the caller holds the session's write lock."""
        self._check_running()
        if self.input_fd is None:
            raise RuntimeError("One-shot session has no input stream.")
        view = memoryview(data)
        while view:
            try:
                view = view[os.write(self.input_fd, view):]
            except BlockingIOError:
                self._writable = self.loop.create_future()
                self.loop.add_writer(self.input_fd, self._wake_writer)
                try:
                    await self._writable
                finally:
                    self._wake_writer()
                self._check_running()
            except OSError as exc:
                raise RuntimeError("Session input closed.") from exc

    async def write(self, data: bytes) -> None:
        async with self._write_lock:
            await self._write_raw(data)

    def resize(self, cols, rows):
        self._check_running()
        _validate_dimensions(cols, rows)
        self.cols, self.rows = cols, rows

    def _signal(self, sig):
        try:
            os.killpg(self.process.pid, sig)
            return True
        except ProcessLookupError:
            return False

    def _force_kill(self):
        if self._forced:
            return
        self._forced = True
        self._signal(signal.SIGKILL)

    def _stop(self, sig, grace_seconds):
        if sig == signal.SIGKILL:
            self._force_kill()
        elif self._signal(sig) and self._escalation is None:
            self._escalation = self.loop.call_later(grace_seconds, self._force_kill)

    async def kill(self, sig=signal.SIGTERM, grace_seconds=3.0):
        await self.started.wait()
        if self.done.is_set():
            return
        if not math.isfinite(grace_seconds) or grace_seconds < 0:
            raise ValueError("Invalid grace period.")
        self._stop(sig, grace_seconds)
        # Cancelling a client request must not cancel escalation or child reaping.
        await self.done.wait()

    async def _watch(self):
        try:
            await self.process.wait()
            # A shell can exit before children in its group. Keep escalation
            # armed for those children, even when they closed all inherited fds.
            if not self._forced and self._signal(0):
                if self._escalation is None:
                    self._stop(signal.SIGTERM, 3.0)
                while not self._forced and self._signal(0):
                    await asyncio.sleep(0.025)
        except asyncio.CancelledError:
            self._force_kill()
            await self.process.wait()
            raise
        finally:
            if self._escalation is not None:
                self._escalation.cancel()
            # Child exit can race the last reader notification. Bound the
            # drain even if an unrelated descendant inherited a write end.
            state = "error"
            try:
                for fd in list(self.readers):
                    for _ in range(128):
                        if not self._read(fd):
                            break
                state = self.exit_state()
            finally:
                self._finish(state)

    def exit_state(self):
        return "exited" if self.process.returncode >= 0 else "error"

    def _finish(self, state):
        self._wake_writer()
        for fd in self.readers:
            self.loop.remove_reader(fd)
        self.readers.clear()
        self.resources.close()
        self.input_fd = None
        self.state = state
        self._publish({"type": "state", "state": state})
        self._publish(self._exit_event())
        self.done.set()


# setsid alone does not acquire the already-open slave as controlling terminal.
# Use a tiny isolated exec trampoline, avoiding preexec_fn in a threaded daemon.
# The status pipe is close-on-exec, so the parent can report exec errors to spawn.
_ATTACH_TTY = """
import fcntl, os, signal, sys, termios
fd = int(sys.argv[1])
try:
    os.set_inheritable(fd, False)
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    os.execv(sys.argv[2], sys.argv[2:])
except OSError as exc:
    os.write(fd, str(exc.errno).encode('ascii'))
    os._exit(127)
"""


class PtySession(ProcessSession):
    async def write_all(
        self, writes, *, per_write_timeout: float | None = 10.0,
        sleep=asyncio.sleep, paste_closer: bytes = b"",
    ) -> int:
        """Keep keystrokes out of a paste, including the delays before Enter."""
        total = 0
        wrote_any = closer_sent = False
        async with self._write_lock:
            try:
                for chunk, delay in writes:
                    if per_write_timeout is None:
                        await self._write_raw(chunk)
                    else:
                        try:
                            await asyncio.wait_for(self._write_raw(chunk), per_write_timeout)
                        except asyncio.TimeoutError:
                            raise RuntimeError("Session input timed out.") from None
                    total += len(chunk)
                    wrote_any = True
                    if paste_closer and paste_closer in chunk:
                        closer_sent = True
                    if delay > 0:
                        await sleep(delay)
            except BaseException:
                if paste_closer and wrote_any and not closer_sent:
                    # Finish cleanup under the lock and preserve the original failure.
                    with suppress(Exception, asyncio.CancelledError):
                        await asyncio.wait_for(self._write_raw(paste_closer), 1.0)
                raise
        return total

    async def launch(self, argv, cwd, env):
        with ExitStack() as startup:
            with ExitStack() as child:
                master, slave = pty.openpty()
                self.resources.callback(os.close, master)
                child.callback(os.close, slave)
                _winsize(slave, self.cols, self.rows)
                status, notify = os.pipe()
                startup.callback(os.close, status)
                child.callback(os.close, notify)
                self.process = await asyncio.create_subprocess_exec(
                    sys.executable, "-I", "-B", "-S", "-c", _ATTACH_TTY, str(notify), *argv,
                    stdin=slave, stdout=slave, stderr=slave, cwd=cwd, env=env,
                    start_new_session=True, close_fds=True, pass_fds=(notify,),
                )
            ready = asyncio.Event()
            self.loop.add_reader(status, ready.set)
            startup.callback(self.loop.remove_reader, status)
            await ready.wait()
            error = os.read(status, 16)
            if error:
                code = int(error)
                raise OSError(code, os.strerror(code), argv[0])
        self.input_fd = master
        self.readers[master] = False

    def _send_winch(self):
        if self.input_fd is None or self.process is None:
            return
        try:
            pgid = os.tcgetpgrp(self.input_fd)
            if pgid > 0:
                os.killpg(pgid, signal.SIGWINCH)
                return
        except OSError:
            pass
        self._signal(signal.SIGWINCH)

    def resize(self, cols, rows):
        self._check_running()
        _validate_dimensions(cols, rows)
        same = cols == self.cols and rows == self.rows
        _winsize(self.input_fd, cols, rows)
        self.cols, self.rows = cols, rows
        if same:
            self._send_winch()


class SessionBackend:
    """SessionBackend API shared by the PTY and structured session managers."""

    session_class = ProcessSession

    def __init__(self):
        self._sessions: dict[int, ProcessSession] = {}

    def _session(self, session_id: int) -> ProcessSession:
        if type(session_id) is not int or session_id not in self._sessions:
            raise LookupError("Session not managed by backend.")
        return self._sessions[session_id]

    async def spawn(
        self, session_id: int, argv: list[str], cwd: str,
        env: dict[str, str] | None = None, cols: int = DEFAULT_COLS, rows: int = DEFAULT_ROWS,
    ) -> dict[str, Any]:
        if type(session_id) is not int or session_id <= 0:
            raise ValueError("session_id must be a positive integer.")
        if session_id in self._sessions and not self._sessions[session_id].done.is_set():
            raise ValueError("Session already running.")
        if (not isinstance(argv, list) or not argv
                or any(not isinstance(s, str) or "\x00" in s for s in argv)
                or not os.path.isabs(argv[0]) or not argv[0].isprintable()):
            raise ValueError("Expected string argv with an absolute executable path.")
        harnesses.validate_cwd(cwd, must_exist=True)
        _validate_dimensions(cols, rows)
        child_env = dict(os.environ if env is None else env)
        child_env.setdefault("TERM", "xterm-256color")
        session = self.session_class(session_id, cols, rows)
        self._sessions[session_id] = session
        return await session.start(argv.copy(), cwd, child_env)

    async def write(self, session_id: int, data: bytes) -> None:
        await self._session(session_id).write(data)

    async def resize(self, session_id: int, cols: int, rows: int) -> None:
        self._session(session_id).resize(cols, rows)

    async def kill(
        self, session_id: int, sig: int = signal.SIGTERM, grace_seconds: float = 3.0,
    ) -> None:
        await self._session(session_id).kill(sig, grace_seconds)

    def snapshot(self, session_id: int) -> dict[str, Any]:
        return self._session(session_id).snapshot()

    def subscribe(self, session_id: int) -> AsyncIterator[dict[str, Any]]:
        return self._session(session_id).subscribe()

    async def kill_all(self) -> None:
        await asyncio.gather(*(s.kill() for s in self._sessions.values() if not s.done.is_set()))

    async def close_all(self) -> None:
        await self.kill_all()


class PtySessionBackend(SessionBackend):
    session_class = PtySession

    async def write_all(
        self, session_id: int, writes, *, per_write_timeout: float | None = 10.0,
        sleep=asyncio.sleep, paste_closer: bytes = b"",
    ) -> int:
        return await self._session(session_id).write_all(
            writes, per_write_timeout=per_write_timeout, sleep=sleep, paste_closer=paste_closer,
        )


class PtyManager(PtySessionBackend):
    """Optional callback adapter. A callback receives one event dict per call.

    Async callbacks run on the owner loop, synchronous callbacks in a worker
    thread. Cancel the returned task to unsubscribe.
    """

    def __init__(self):
        super().__init__()
        self._tasks = set()

    def subscribe(self, session_id: int, callback: Callable | None = None):
        events = super().subscribe(session_id)
        if callback is None:
            return events

        async def deliver():
            try:
                async for event in events:
                    if inspect.iscoroutinefunction(callback):
                        await callback(event)
                    else:
                        value = await asyncio.to_thread(callback, event)
                        if inspect.isawaitable(value):
                            await value
            finally:
                await events.aclose()

        task = asyncio.create_task(deliver())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def close_all(self):
        await super().close_all()
        tasks = self._tasks - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
