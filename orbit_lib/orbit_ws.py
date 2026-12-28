"""RFC 6455 transport for one authenticated Orbit PTY subscription."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import struct


_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_MESSAGE = 1024 * 1024
_CONT, _TEXT, _BINARY, _CLOSE, _PING, _PONG = 0, 1, 2, 8, 9, 10


def handshake(headers: dict[str, str]) -> bytes:
    """Validate the upgrade after HTTP authentication and origin checks."""
    connection = headers.get("connection", "").lower().split(",")
    if ("upgrade" not in map(str.strip, connection)
            or headers.get("upgrade", "").lower() != "websocket"
            or headers.get("sec-websocket-version") != "13"):
        raise ValueError("Expected a WebSocket version 13 upgrade.")
    key = headers.get("sec-websocket-key", "")
    try:
        if len(key) != 24 or len(base64.b64decode(key, validate=True)) != 16:
            raise ValueError
    except ValueError:
        raise ValueError("Invalid Sec-WebSocket-Key.") from None
    digest = hashlib.sha1(key.encode("ascii") + _GUID, usedforsecurity=False).digest()
    return (b"HTTP/1.1 101 Switching Protocols\r\n"
            b"Upgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Accept: " + base64.b64encode(digest) + b"\r\n\r\n")


def validate_size(cols: int, rows: int) -> None:
    if type(cols) is not int or not 20 <= cols <= 500:
        raise ValueError("cols must be an integer between 20 and 500.")
    if type(rows) is not int or not 5 <= rows <= 200:
        raise ValueError("rows must be an integer between 5 and 200.")


class _ProtocolError(Exception):
    """The argument is an RFC 6455 close status."""


def _frame(opcode: int, data: bytes) -> bytes:
    size = len(data)
    if size < 126:
        length = bytes([size])
    elif size <= 65535:
        length = struct.pack("!BH", 126, size)
    else:
        length = struct.pack("!BQ", 127, size)
    return bytes([0x80 | opcode]) + length + data


def _json(**fields) -> bytes:
    return _frame(_TEXT, json.dumps(fields, separators=(",", ":")).encode())


async def _read_frame(reader, remaining: int) -> tuple[bool, int, bytes]:
    first, second = await reader.readexactly(2)
    final, opcode, size = bool(first & 128), first & 15, second & 127
    if first & 0x70 or not second & 128:  # No extensions, client masking required.
        raise _ProtocolError(1002)
    if opcode in (_CLOSE, _PING, _PONG):
        if not final or size > 125:
            raise _ProtocolError(1002)
    elif opcode in (_CONT, _TEXT, _BINARY):
        if size in (126, 127):
            width, minimum = (2, 126) if size == 126 else (8, 65536)
            size = int.from_bytes(await reader.readexactly(width), "big")
            if size < minimum or size >= 1 << 63:
                raise _ProtocolError(1002)
        if size > remaining:
            raise _ProtocolError(1009)
    else:
        raise _ProtocolError(1002)
    mask = await reader.readexactly(4)
    data = await reader.readexactly(size)
    return final, opcode, bytes(b ^ mask[i % 4] for i, b in enumerate(data))


def _close_reply(data: bytes) -> bytes:
    if data:
        code = int.from_bytes(data[:2], "big")
        if not (1000 <= code <= 1003 or 1007 <= code <= 1014 or 3000 <= code <= 4999):
            raise _ProtocolError(1002)
        data[2:].decode("utf-8")
    return data


class _Connection:
    def __init__(self, writer, backend, session_id, role):
        self.writer = writer
        self.backend = backend
        self.sid = session_id
        self.role = role
        self.send_lock = asyncio.Lock()
        self.closing = False

    async def send(self, frame: bytes) -> None:
        async with self.send_lock:
            if self.closing:
                return
            self.closing = frame[0] == (0x80 | _CLOSE)
            self.writer.write(frame)
            await self.writer.drain()

    def state(self, snapshot, state) -> bytes:
        return _json(type="state", session_id=self.sid, role=self.role, state=state,
                     cols=snapshot["cols"], rows=snapshot["rows"], seq=snapshot["seq"])

    async def output(self) -> None:
        snapshot = self.backend.snapshot(self.sid)
        # Queue both frames and enter the subscription without yielding. This
        # also covers backends that register only on the first __anext__().
        self.writer.write(_frame(_BINARY, snapshot["buffer"]))
        self.writer.write(self.state(snapshot, snapshot["state"]))
        if snapshot["state"] in ("exited", "error"):
            # The Linux backend stores the subprocess returncode in snapshots.
            # Match its live exit events when a signal terminated the child.
            code = snapshot["exit_code"]
            sig = -code if code is not None and code < 0 else None
            await self.send(_json(type="exit", session_id=self.sid,
                                  exit_code=None if sig else code, signal=sig))
            return
        events = self.backend.subscribe(self.sid)
        try:
            async for event in events:
                if event["type"] == "output":
                    await self.send(_frame(_BINARY, event["data"]))
                elif event["type"] == "state":
                    await self.send(self.state(self.backend.snapshot(self.sid), event["state"]))
                elif event["type"] == "exit":
                    await self.send(_json(type="exit", session_id=self.sid,
                                          exit_code=event["exit_code"], signal=event["signal"]))
                    break
        finally:
            if hasattr(events, "aclose"):
                await events.aclose()

    async def message(self, opcode: int, data: bytes) -> None:
        if opcode == _TEXT:
            text = data.decode("utf-8")
            try:
                obj = json.loads(text)
            except (ValueError, RecursionError):
                obj = None
            kind = obj.get("type") if isinstance(obj, dict) else None
            if kind == "ping":
                await self.send(_json(type="pong"))
                return
            if kind != "resize":
                await self.send(_json(type="error", code="invalid_request",
                                      message="Expected a ping or resize object."))
                return
        if self.role != "controller":
            await self.send(_json(type="error", code="read_only",
                                  message="Observer connections cannot send input or resize."))
            return
        try:
            if opcode == _BINARY:
                await self.backend.write(self.sid, data)
            else:
                cols, rows = obj.get("cols"), obj.get("rows")
                validate_size(cols, rows)
                await self.backend.resize(self.sid, cols, rows)
        except ValueError as exc:
            await self.send(_json(type="error", code="invalid_request", message=str(exc)))
        except (LookupError, RuntimeError, OSError):
            await self.send(_json(type="error", code="conflict", message="Session is unavailable."))

    async def receive(self, reader) -> bytes:
        fragments = bytearray()
        kind = None
        while True:
            final, opcode, data = await _read_frame(reader, _MAX_MESSAGE - len(fragments))
            if opcode == _CLOSE:
                return _close_reply(data)
            if self.closing:
                continue
            if opcode == _PING:
                await self.send(_frame(_PONG, data))
                continue
            if opcode == _PONG:
                continue
            if opcode == _CONT:
                if kind is None:
                    raise _ProtocolError(1002)
            elif kind is not None:
                raise _ProtocolError(1002)
            else:
                kind = opcode
            fragments.extend(data)
            if final:
                await self.message(kind, bytes(fragments))
                fragments.clear()
                kind = None


async def serve(reader, writer, backend, session_id: int, role: str) -> None:
    """Run after writing the 101 response. The caller owns transport shutdown."""
    conn = _Connection(writer, backend, session_id, role)
    output = asyncio.create_task(conn.output())
    incoming = asyncio.create_task(conn.receive(reader))
    tasks = (output, incoming)
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if incoming in done:
            reply = incoming.result()
        else:
            output.result()
            # The PTY exited. Give the peer time to acknowledge our Close
            # without forwarding further keystrokes or blocking teardown.
            await conn.send(_frame(_CLOSE, struct.pack("!H", 1000)))
            await asyncio.wait([incoming], timeout=1)
            return
    except _ProtocolError as exc:
        reply = struct.pack("!H", exc.args[0])
    except UnicodeDecodeError:
        reply = struct.pack("!H", 1007)
    except (asyncio.IncompleteReadError, ConnectionError):
        return
    except (LookupError, RuntimeError, OSError):
        reply = struct.pack("!H", 1011)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    await conn.send(_frame(_CLOSE, reply))
