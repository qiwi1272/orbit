"""Exercise the daemon over real loopback sockets, without external harnesses."""
from __future__ import annotations

import asyncio
import gc
import hashlib
from http.client import HTTPConnection
import importlib.util
import json
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

_path = Path(__file__).resolve().parents[1] / "orbitd.py"
_spec = importlib.util.spec_from_file_location("orbitd", _path)
orbitd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(orbitd)


def setUpModule():
    gc.collect()


class EchoBackend:
    """A PTY stand-in with separate subscriptions for lifecycle and WS clients."""

    def __init__(self):
        self.sessions = {}
        self.subscribers = {}
        self.spawns = {}
        self.writes = []
        self.kills = []

    async def spawn(self, session_id, argv, cwd, env=None, cols=120, rows=36):
        self.spawns[session_id] = (argv, cwd, env)
        runtime = dict(pid=1234, state="running", cols=cols, rows=rows)
        self.sessions[session_id] = dict(runtime, session_id=session_id, exit_code=None,
                                         buffer=b"{terminal}", seq=1)
        self.subscribers[session_id] = set()
        return runtime

    def snapshot(self, session_id):
        return self.sessions[session_id].copy()

    async def subscribe(self, session_id):
        queue = asyncio.Queue()
        self.subscribers[session_id].add(queue)
        try:
            while True:
                event = await queue.get()
                yield event
                if event["type"] == "exit":
                    return
        finally:
            self.subscribers[session_id].remove(queue)

    def emit(self, session_id, **event):
        for queue in self.subscribers[session_id]:
            queue.put_nowait(event)

    async def write(self, session_id, data):
        session = self.sessions[session_id]
        if session["state"] != "running":
            raise RuntimeError("Session is not running.")
        self.writes.append((session_id, data))
        session["seq"] += 1
        session["buffer"] += data
        self.emit(session_id, type="output", seq=session["seq"], data=data)

    async def resize(self, session_id, cols, rows):
        self.sessions[session_id].update(cols=cols, rows=rows)

    async def kill(self, session_id, sig=signal.SIGTERM, grace_seconds=3.0):
        if self.sessions[session_id]["state"] == "running":
            self.kills.append((session_id, sig))
            self.sessions[session_id].update(state="exited", exit_code=0)
            self.emit(session_id, type="exit", exit_code=0, signal=None)

    async def kill_all(self):
        for session_id in self.sessions:
            await self.kill(session_id)


def frame(opcode, data, final=True):
    mask = b"abcd"
    head = bytes([opcode | (0x80 if final else 0)])
    size = len(data)
    if size < 126:
        head += bytes([0x80 | size])
    elif size < 65536:
        head += struct.pack("!BH", 0xfe, size)
    else:
        head += struct.pack("!BQ", 0xff, size)
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data))


class OrbitDaemonTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db_path = self.root / "accounts.sqlite3"
        self.web = self.root / "web"
        self.web.mkdir()
        self.backend = EchoBackend()
        self.project = {"name": "Orbit", "root_path": str(self.root), "default_harness": "shell"}

    async def start(self, **options):
        self.daemon = orbitd.OrbitDaemon(port=0, db_path=self.db_path, web_root=self.web,
                                         backend=self.backend, **options)
        await self.daemon.start()
        self.addAsyncCleanup(self.daemon.close)
        self.host = f"127.0.0.1:{self.daemon.port}"
        self.origin = "http://" + self.host

    async def request(self, method, path, data=None, status=200, **headers):
        def exchange():
            conn = HTTPConnection(self.host, timeout=3)
            try:
                body = None
                if data is not None:
                    headers["Content-Type"] = "application/json; charset=utf-8"
                    body = json.dumps(data).encode()
                conn.request(method, path, body, headers)
                response = conn.getresponse()
                return response.status, response.headers, response.read()
            finally:
                conn.close()

        code, self.headers, content = await asyncio.to_thread(exchange)
        self.assertIn(code, status if isinstance(status, tuple) else (status,), (method, path))
        if code == 204:
            self.assertEqual(content, b"")
            return None
        if path.startswith("/api/") and self.headers.get_content_type() == "application/json":
            return json.loads(content)
        return content

    async def spawn(self, headers=None, **options):
        headers = headers or {}
        project = await self.request("POST", "/api/projects", self.project, 201, **headers)
        data = {"project_id": project["project"]["id"], "harness": "shell", **options}
        result = await self.request("POST", "/api/sessions", data, 201, **headers)
        self.assertEqual(result["runtime"]["state"], "running")
        return result["session"]

    async def pair(self, role):
        token = getattr(self.daemon.auth, role + "_token")
        result = await self.request("POST", "/api/auth/pair", {"token": token})
        self.assertEqual(result["role"], role)
        self.assertTrue(result["authenticated"])
        self.assertIsInstance(result["expires_at"], int)
        cookie = self.headers["Set-Cookie"]
        for flag in ("HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(flag, cookie)
        self.assertTrue(cookie.startswith("orbit_session="))
        self.assertFalse(token in cookie)
        return cookie.split(";", 1)[0]

    async def websocket(self, sid, status=101, **headers):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.daemon.port)
        self.addAsyncCleanup(writer.wait_closed)
        self.addCleanup(writer.close)
        request = (
            f"GET /ws/sessions/{sid} HTTP/1.1\r\nHost: {self.host}\r\n"
            "Connection: keep-alive, Upgrade\r\nUpgrade: websocket\r\n"
            "Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
        )
        request += "".join(f"{name}: {value}\r\n" for name, value in headers.items())
        writer.write((request + "\r\n").encode())
        reply = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        self.assertEqual(int(reply.split()[1]), status)
        if status == 101:
            self.assertIn(b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=", reply)
        return reader, writer

    async def receive(self, reader, opcode):
        first, size = await asyncio.wait_for(reader.readexactly(2), 3)
        self.assertEqual(first, 0x80 | opcode)
        self.assertLess(size, 128)  # server frames are unmasked
        if size >= 126:
            raw = await asyncio.wait_for(reader.readexactly(2 if size == 126 else 8), 3)
            size = int.from_bytes(raw, "big")
        data = await asyncio.wait_for(reader.readexactly(size), 3)
        return json.loads(data) if opcode == 1 else data

    async def test_loopback_projects_and_validation(self):
        await self.start()
        self.assertEqual(self.daemon.server.sockets[0].getsockname()[0], "127.0.0.1")
        health = await self.request("GET", "/api/health")
        self.assertEqual(health["bind_mode"], "loopback")
        self.assertFalse(health["auth_required"])
        self.assertEqual(await self.request("GET", "/api/auth/me"),
                         dict(authenticated=True, role="controller", loopback=True, expires_at=None))
        self.assertEqual(await self.request("GET", "/api/accounts"), {"accounts": []})
        await self.request("GET", "/api/projects", status=403, Host="attacker.invalid")
        await self.request("POST", "/api/projects", self.project, 403, Origin="http://attacker.invalid")
        error = await self.request("POST", "/api/projects", {"name": "x", "root_path": "rel"}, 400)
        self.assertEqual(error["error"]["code"], "invalid_request")
        await self.request("POST", "/api/projects", [], 400)
        await self.request("POST", "/api/projects", status=(400, 413),
                           **{"Content-Length": "1048577", "Content-Type": "application/json"})
        created = await self.request("POST", "/api/projects", self.project, 201)
        path = "/api/projects/" + str(created["project"]["id"])
        self.assertEqual(await self.request("GET", path), created)
        updated = await self.request("PATCH", path, {"archived": True})
        self.assertTrue(updated["project"]["archived"])
        self.assertEqual(await self.request("GET", "/api/projects"), {"projects": []})
        listed = await self.request("GET", "/api/projects?include_archived=1")
        self.assertEqual(listed["projects"], [updated["project"]])
        await self.request("DELETE", path, status=204)
        self.assertEqual((await self.request("GET", path, status=404))["error"]["code"], "not_found")

    async def test_sessions_and_project_delete(self):
        await self.start()
        session = await self.spawn()
        sid = session["id"]
        path = f"/api/sessions/{sid}"
        detail = await self.request("GET", path)
        self.assertEqual(detail["session"], session)
        self.assertNotIn("buffer", detail["runtime"])
        self.assertEqual(detail["runtime"]["seq"], 1)
        changed = await self.request("PATCH", path, {"title": "Main"})
        self.assertEqual(changed["session"]["title"], "Main")
        result = await self.request("POST", path + "/input", {"text": "hé", "submit": True})
        self.assertEqual(result, {"session_id": sid, "bytes_written": 4})
        self.assertEqual(self.backend.writes, [(sid, "hé\r".encode())])
        await self.request("POST", path + "/resize", {"cols": 80, "rows": 20})
        self.assertEqual(self.backend.snapshot(sid)["cols"], 80)
        await self.request("POST", path + "/resize", {"cols": True, "rows": 20}, 400)
        await self.request("POST", path + "/input", {"text": "x", "submit": "false"}, 400)
        self.assertEqual(len(self.backend.writes), 1)
        await self.request("POST", path + "/kill", {"signal": "SIGSTOP"}, 400)
        killed = await self.request("POST", path + "/kill", {"signal": "SIGINT"})
        self.assertEqual(killed, {"session_id": sid, "state": "exited"})
        self.assertEqual(self.backend.kills, [(sid, signal.SIGINT)])
        await self.request("DELETE", path, status=204)
        await self.request("GET", path, status=404)
        active = await self.spawn()
        await self.request("DELETE", f"/api/projects/{active['project_id']}", status=204)
        self.assertEqual(self.backend.snapshot(active["id"])["state"], "exited")
        self.assertEqual(await self.request("GET", "/api/sessions"), {"sessions": []})

    async def test_codex_structured_resume_keeps_process_cwd(self):
        structured = EchoBackend()
        await self.start(exec_backend=structured)
        harnesses = orbitd.harnesses
        with patch.object(harnesses, "resolve_executable", return_value="/bin/codex"), \
                patch.object(harnesses, "build_codex_exec", wraps=harnesses.build_codex_exec) as build:
            session = await self.spawn(harness="codex", mode="structured", external_id="abc-123",
                                       cwd=str(self.web), sandbox="read-only", prompt="--start")
        self.assertTrue({"cwd", "sandbox", "add_dirs"}.isdisjoint(build.call_args.kwargs))
        self.assertFalse(self.backend.spawns)
        argv, cwd, env = structured.spawns[session["id"]]
        self.assertEqual(argv, ["/bin/codex", "exec", "resume", "--json", "--", "abc-123", "--start"])
        self.assertEqual(cwd, str(self.web))
        self.assertEqual(env["ORBIT_DAEMON_URL"], self.origin)
        self.assertEqual(env["ORBIT_SESSION_ID"], str(session["id"]))
        self.assertEqual(env["ORBIT_PROJECT_ID"], str(session["project_id"]))
        self.assertNotIn("ORBIT_GROUP_ID", env)

    async def test_injected_group_dispatch(self):
        groups = Mock(create_group=orbitd.store.create_group, dispatch=AsyncMock())
        await self.start(groups=groups)
        s = await self.spawn()
        group = await self.request("POST", "/api/groups", dict(name="G", project_id=s["project_id"]), 201)
        gid = group["group"]["id"]
        groups.dispatch.return_value = dict(group_id=gid, results=[], event={"id": 123})
        data = dict(prompt="prompt", target="all_workers", submit=True)
        result = await self.request("POST", f"/api/groups/{gid}/dispatch", data)
        self.assertEqual(result, groups.dispatch.return_value)
        groups.dispatch.assert_awaited_once()
        args, kwargs = groups.dispatch.await_args
        self.assertEqual(args, (self.daemon.db, gid))
        self.assertTrue(callable(kwargs["runner"]))
        self.assertEqual({k: v for k, v in kwargs.items() if k != "runner"}, data)
        await kwargs["runner"](s["id"], b"hi\r")
        self.assertEqual(self.backend.writes[-1], (s["id"], b"hi\r"))

    def coordinator_request(self):
        db = self.daemon.db
        pid = orbitd.store.create_project(db, **self.project)["id"]
        gid = orbitd.store.create_group(db, pid, "Wave")["id"]
        return dict(project_id=pid, group_id=gid, role="coordinator", harness="shell")

    @unittest.skipUnless((Path(orbitd.__file__).parent / "orbit_lib" / "orbit_groups.py").is_file(),
                         "Real group-service integration requires Worker C")
    async def test_coordinator_dispatch_before_legacy_patch(self):
        await self.start()
        data = self.coordinator_request()
        path = f"/api/groups/{data['group_id']}"
        result = await self.request("POST", "/api/sessions", data, 201)
        sid = result["session"]["id"]
        self.assertEqual(self.backend.spawns[sid][2]["ORBIT_GROUP_ID"], str(data["group_id"]))
        sent = await self.request("POST", path + "/dispatch", dict(target="coordinator", prompt="go"))
        self.assertEqual(sent["results"], [dict(session_id=sid, status="delivered", bytes_written=3)])
        before = await self.request("GET", path)
        self.assertEqual(before["group"]["coordinator_session_id"], sid)
        self.assertEqual(before["sessions"], [result["session"]])
        patched = await self.request("PATCH", path, {"coordinator_session_id": sid})
        self.assertEqual(patched["group"], before["group"])

    async def test_concurrent_coordinator_spawns_have_one_winner(self):
        await self.start()
        data = self.coordinator_request()
        results = await asyncio.gather(*(self.request("POST", "/api/sessions", data, (201, 409))
                                         for _ in range(2)))
        winner, = [result["session"] for result in results if "session" in result]
        self.assertEqual([r["error"]["code"] for r in results if "error" in r], ["conflict"])
        self.assertEqual(list(self.backend.spawns), [winner["id"]])
        detail = await self.request("GET", f"/api/groups/{data['group_id']}")
        self.assertEqual(detail["group"]["coordinator_session_id"], winner["id"])
        self.assertEqual(detail["sessions"], [winner])

    async def test_failed_coordinator_activation_rolls_back_both_links(self):
        await self.start()
        data = self.coordinator_request()
        update = orbitd.store.update_group

        def fail_after_update(db, gid, **kwargs):
            update(db, gid, **kwargs)
            raise RuntimeError("Simulated failure before commit")

        with patch.object(self.backend, "spawn", side_effect=ValueError("Launch failed")):
            await self.request("POST", "/api/sessions", data, 400)
        with patch.object(self.backend, "write", side_effect=RuntimeError("Input failed")):
            await self.request("POST", "/api/sessions", dict(data, prompt="start"), 409)
        with patch.object(orbitd.store, "update_group", side_effect=fail_after_update):
            await self.request("POST", "/api/sessions", data, 409)
        detail = await self.request("GET", f"/api/groups/{data['group_id']}")
        self.assertIsNone(detail["group"]["coordinator_session_id"])
        self.assertEqual(detail["sessions"], [])
        self.assertEqual(len(self.backend.kills), 2)
        sessions = (await self.request("GET", "/api/sessions"))["sessions"]
        self.assertEqual([s["state"] for s in sessions], ["error"] * 3)
        await self.request("POST", "/api/sessions", data, 201)

    async def test_external_coordinator_claim_during_spawn_is_preserved(self):
        await self.start()
        data = self.coordinator_request()
        gid = data["group_id"]
        spawn = self.backend.spawn

        async def competing_spawn(*args, **kwargs):
            result = await spawn(*args, **kwargs)
            with orbitd.store.open_directory(self.db_path) as db:
                other = orbitd.store.create_session(db, **data)
                orbitd.store.update_group(db, gid, coordinator_session_id=other["id"])
            return result

        with patch.object(self.backend, "spawn", side_effect=competing_spawn):
            await self.request("POST", "/api/sessions", data, 409)
        detail = await self.request("GET", f"/api/groups/{gid}")
        other, = detail["sessions"]
        self.assertEqual(detail["group"]["coordinator_session_id"], other["id"])
        self.assertNotIn(other["id"], self.backend.spawns)
        self.assertEqual(len(self.backend.kills), 1)

    @unittest.skipUnless((Path(orbitd.__file__).parent / "orbit_lib" / "orbit_groups.py").is_file(),
                         "Real group-service integration requires Worker C")
    async def test_group_dispatch_membership_and_events(self):
        await self.start()
        coord = await self.spawn(role="coordinator")
        pid = coord["project_id"]
        created = await self.request("POST", "/api/groups", {"name": "Wave", "project_id": pid}, 201)
        gid = created["group"]["id"]
        path = f"/api/groups/{gid}"
        data = {"project_id": pid, "harness": "shell", "group_id": gid, "role": "worker"}
        worker = (await self.request("POST", "/api/sessions", data, 201))["session"]
        sid = worker["id"]
        self.assertEqual(self.backend.spawns[sid][2]["ORBIT_GROUP_ID"], str(gid))
        listed = await self.request("GET", f"/api/sessions?group_id={gid}&role=worker&state=running")
        self.assertEqual(listed["sessions"], [worker])
        payload = {"target": [sid, coord["id"]], "prompt": "run", "submit": True}
        await self.request("POST", path + "/dispatch", payload, 400)
        self.assertFalse(self.backend.writes)
        await self.request("PATCH", f"/api/sessions/{coord['id']}", {"group_id": gid})
        group = await self.request("PATCH", path, {"coordinator_session_id": coord["id"]})
        groups = await self.request("GET", f"/api/groups?project_id={pid}&status=active")
        self.assertEqual(groups["groups"], [group["group"]])
        for target, expected in (("all_workers", sid), ("coordinator", coord["id"]), ([sid], sid)):
            payload["target"] = target
            sent = await self.request("POST", path + "/dispatch", payload)
            self.assertEqual(sent["results"], [dict(session_id=expected, status="delivered", bytes_written=4)])
            self.assertEqual(self.backend.writes[-1], (expected, b"run\r"))
        event = await self.request("POST", path + "/events", {"kind": "board", "summary": "ready"}, 201)
        events = await self.request("GET", path + f"/events?after_id={sent['event']['id']}&limit=1")
        self.assertEqual(events["events"], [event["event"]])
        detail = await self.request("GET", path)
        self.assertEqual(len(detail["sessions"]), 2)
        self.assertEqual(len(detail["events"]), 4)
        await self.request("DELETE", path, status=204)
        self.assertIsNone((await self.request("GET", f"/api/sessions/{sid}"))["session"]["group_id"])

    async def test_static_containment(self):
        await self.start()
        (self.web / "index.html").write_bytes(b"Orbit")
        (self.web / "vendor").mkdir()
        (self.web / "vendor/app.js").write_bytes(b"script")
        (self.web / ".private").write_bytes(b"private")
        (self.root / "outside").write_bytes(b"private")
        (self.web / "link").symlink_to(self.root / "outside")
        (self.web / "vendor/escape").symlink_to(self.root, target_is_directory=True)
        self.assertEqual(await self.request("GET", "/"), b"Orbit")
        self.assertEqual(await self.request("GET", "/static/index.html?v=1"), b"Orbit")
        self.assertEqual(await self.request("GET", "/vendor/app.js"), b"script")
        for path in ("/static/../outside", "/static/%2e%2e%2foutside", "/static/.private",
                     "/static/link", "/vendor/escape/outside", "/vendor/../index.html"):
            with self.subTest(path=path):
                content = await self.request("GET", path, status=(400, 403, 404))
                self.assertNotIn(b"private", content)

    async def test_static_revalidation(self):
        await self.start()
        (self.web / "vendor").mkdir()
        for path, filename, data in (("/", "index.html", b"Orbit"),
                                     ("/static/app.css?v=1", "app.css", b"body {}"),
                                     ("/vendor/app.js", "vendor/app.js", b"script")):
            asset = self.web / filename
            asset.write_bytes(data)
            etag = f'"{hashlib.sha256(data).hexdigest()[:16]}"'
            cases = ((None, 200), ('"stale", W/"*"', 200), ('"a,*,b"', 200), (etag, 304), ("W/" + etag, 304),
                     (f'"old", W/{etag}, "other"', 304), ("*", 304))
            for validator, status in cases:
                with self.subTest(path=path, validator=validator):
                    headers = {} if validator is None else {"If-None-Match": validator}
                    body = await self.request("GET", path, status=status, **headers)
                    self.assertEqual(self.headers.get_all("ETag"), [etag])
                    self.assertEqual(self.headers.get_all("Cache-Control"), ["private, no-cache"])
                    self.assertEqual(self.headers["Content-Security-Policy"], orbitd._CSP)
                    self.assertEqual(self.headers["X-Content-Type-Options"], "nosniff")
                    self.assertEqual(self.headers["X-Frame-Options"], "DENY")
                    self.assertNotIn("Strict-Transport-Security", self.headers)
                    if status == 304:
                        self.assertEqual(body, b"")
                        self.assertNotIn("Content-Type", self.headers)
                        self.assertIn(self.headers["Content-Length"], (None, "0"))
                    else:
                        self.assertEqual(body, data)
                        self.assertIn("Content-Type", self.headers)
                        self.assertEqual(self.headers["Content-Length"], str(len(data)))
            changed = data.upper()
            later = asset.stat().st_mtime_ns + 1_000_000_000
            asset.write_bytes(changed)
            os.utime(asset, ns=(later, later))
            body = await self.request("GET", path, **{"If-None-Match": etag})
            self.assertEqual(body, changed)
            self.assertEqual(self.headers["ETag"], f'"{hashlib.sha256(changed).hexdigest()[:16]}"')

    def test_static_cache_hits_and_replacements(self):
        asset = self.web / "app.css"
        asset.write_bytes(b"body {}")
        path = "/static/app.css"
        first = orbitd.static_file(self.web, path)
        with patch.object(orbitd, "open", create=True) as read, patch.object(hashlib, "sha256") as digest:
            self.assertEqual(orbitd.static_file(self.web, path), first)
            self.assertEqual(orbitd.static_file(self.web, path, first.etag).status, 304)
            read.assert_not_called()
            digest.assert_not_called()

        # Even with a preserved timestamp, a size change or new inode invalidates the entry.
        stamp = asset.stat().st_mtime_ns
        asset.write_bytes(b"body { color: red }")
        os.utime(asset, ns=(stamp, stamp))
        edited = orbitd.static_file(self.web, path, first.etag)
        self.assertEqual(edited.data, b"body { color: red }")
        replacement = self.web / "other.css"
        replacement.write_bytes(b"body { color: tan }")
        os.utime(replacement, ns=(stamp, stamp))
        replacement.replace(asset)
        self.assertEqual(orbitd.static_file(self.web, path, edited.etag).data, b"body { color: tan }")
        asset.rename(self.web / "app.txt")
        self.assertEqual(orbitd.static_file(self.web, "/static/app.txt").media_type, "text/plain")

    def test_static_cache_rejects_symlink_to_cached_asset(self):
        asset = self.web / "vendor/app.js"
        asset.parent.mkdir()
        asset.write_bytes(b"script")
        path = "/vendor/app.js"
        cached = orbitd.static_file(self.web, path)
        for component in (asset, asset.parent, self.web):
            with self.subTest(component=component):
                moved = component.rename(component.with_name("saved"))
                component.symlink_to(moved)
                with self.assertRaises((LookupError, PermissionError)):
                    orbitd.static_file(self.web, path, cached.etag)
                component.unlink()
                moved.rename(component)

    def test_static_cache_bounds(self):
        with patch.dict(orbitd._STATIC_CACHE, clear=True), patch.object(orbitd, "_STATIC_CACHE_ENTRIES", 2):
            for name in ("a", "b", "c"):
                (self.web / name).write_bytes(name.encode())
                orbitd.static_file(self.web, "/static/" + name)
            self.assertEqual([entry[2] for entry in orbitd._STATIC_CACHE.values()], [b"b", b"c"])
            large = b"x" * (orbitd._STATIC_CACHE_MAX_FILE_BYTES + 1)
            (self.web / "large").write_bytes(large)
            self.assertEqual(orbitd.static_file(self.web, "/static/large").data, large)
            self.assertEqual([entry[2] for entry in orbitd._STATIC_CACHE.values()], [b"b", b"c"])

    async def test_static_tls_response_bytes(self):
        await self.start()
        (self.web / "index.html").write_bytes(b"Orbit")
        for headers, status, expected in (({}, b"200 OK", b"Orbit"),
                                          ({"if-none-match": "*"}, b"304 Not Modified", b"")):
            request = orbitd.Request("GET", "/", {}, headers, b"")
            response = await self.daemon._route(request, "127.0.0.1")
            # HTTPConnection discards 304 bodies, so also check the raw encoding.
            head, body = response.encode(tls=True).split(b"\r\n\r\n", 1)
            self.assertTrue(head.startswith(b"HTTP/1.1 " + status + b"\r\n"))
            self.assertIn(b"Strict-Transport-Security: max-age=31536000", head)
            self.assertEqual(body, expected)

    async def test_api_and_errors_ignore_static_validators(self):
        await self.start()
        for path, status in (("/api/health", 200), ("/api/projects", 200), ("/api/missing", 404),
                             ("/static/missing.js", 404), ("/vendor/.private", 403)):
            with self.subTest(path=path):
                await self.request("GET", path, status=status, **{"If-None-Match": "*"})
                self.assertEqual(self.headers.get_all("Cache-Control"), ["no-store"])
                self.assertNotIn("ETag", self.headers)

    async def test_lan_pair_origin_bearer_and_logout(self):
        await self.start(host="127.0.0.1", lan=True, allow_insecure_lan=True)
        self.assertTrue((await self.request("GET", "/api/health"))["auth_required"])
        self.assertIn("default-src 'self'", self.headers["Content-Security-Policy"])
        self.assertNotIn("Strict-Transport-Security", self.headers)
        error = await self.request("GET", "/api/projects", status=401)
        self.assertEqual(error["error"]["code"], "auth_required")
        await self.request("GET", "/api/accounts", status=401, Authorization="Bearer wrong")
        await self.request("GET", "/api/accounts", status=401,
                           Cookie="orbit_session=" + self.daemon.auth.controller_token)
        cookie = await self.pair("controller")
        token = cookie.split("=", 1)[1]
        bearer = "Bearer " + token
        me = await self.request("GET", "/api/auth/me", Authorization=bearer)
        self.assertEqual(me["role"], "controller")
        for origin in ("null", "http://attacker.invalid", self.origin + ".invalid", "http://127.0.0.1"):
            await self.request("POST", "/api/projects", self.project, 403, Cookie=cookie, Origin=origin)
        await self.request("POST", "/api/projects", self.project, 201, Cookie="x=y; " + cookie,
                           Origin=self.origin)
        await self.request("POST", "/api/auth/logout", status=204, Cookie=cookie, Origin=self.origin)
        self.assertIn("orbit_session=", self.headers["Set-Cookie"])
        await self.request("GET", "/api/auth/me", status=401, Cookie=cookie)
        await self.request("GET", "/api/auth/me", status=401, Authorization=bearer)
        stored = self.db_path.read_bytes()
        self.assertFalse(token.encode() in stored)
        self.assertFalse(self.daemon.auth.controller_token.encode() in stored)

    async def test_pair_rate_limit(self):
        await self.start(require_auth=True)
        for _ in range(5):
            await self.request("POST", "/api/auth/pair", {"token": "bad"}, 401)
        error = await self.request("POST", "/api/auth/pair", {"token": "bad"}, 429)
        self.assertEqual(error["error"]["code"], "rate_limited")

    async def test_peer_boundary_and_child_credentials(self):
        await self.start(host="127.0.0.1", lan=True, allow_insecure_lan=True)
        controller = self.daemon.auth.controller_token
        auth_hdr = {"Authorization": "Bearer " + controller}
        proj = (await self.request("POST", "/api/projects", self.project, 201, **auth_hdr))["project"]
        grp = (await self.request("POST", "/api/groups",
                                  {"project_id": proj["id"], "name": "Sec"}, 201, **auth_hdr))["group"]
        standalone = (await self.request("POST", "/api/sessions",
                                         {"project_id": proj["id"], "harness": "shell"},
                                         201, **auth_hdr))["session"]
        self.assertNotIn("ORBIT_TOKEN", self.backend.spawns[standalone["id"]][2])

        coord = (await self.request("POST", "/api/sessions",
                                    {"project_id": proj["id"], "group_id": grp["id"],
                                     "role": "coordinator", "harness": "shell"},
                                    201, **auth_hdr))["session"]
        local = self.backend.spawns[coord["id"]][2]["ORBIT_TOKEN"]
        self.assertTrue(local != controller)
        await self.request("GET", "/api/accounts", Authorization="Bearer " + local)
        # Exercise the same router with a remote peer, without exposing a LAN port.
        async def denied(path, token, expected):
            headers = {"host": self.host, "x-forwarded-for": "127.0.0.1",
                       "authorization": "Bearer " + token}
            req = orbitd.Request("POST", path, {}, headers, b"")
            with self.assertRaises(orbitd.auth.HTTPError) as ctx:
                await self.daemon._route(req, "192.0.2.1")
            self.assertEqual(ctx.exception.code, expected)

        await denied("/api/projects", local, "auth_required")
        for path in ("/api/accounts/1/login", "/api/settings/hooks", "/api/auth/rotate"):
            await denied(path, controller, "loopback_only")
        await self.daemon.close()
        self.assertEqual(self.backend.kills, [(standalone["id"], signal.SIGTERM),
                                              (coord["id"], signal.SIGTERM)])

    async def test_wave15_1_lan_tls_required_key_validation_and_headers(self):
        # Programmatic refusal when LAN/non-loopback lacks TLS without opt-in.
        with self.assertRaises(ValueError):
            orbitd.OrbitDaemon(host="127.0.0.1", lan=True, db_path=self.db_path)
        with self.assertRaises(ValueError):
            orbitd.OrbitDaemon(host="0.0.0.0", db_path=self.db_path)

        # CLI refusal without --tls-cert/--tls-key or --allow-insecure-lan.
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-B", str(Path(orbitd.__file__).resolve()), "--lan", "--port", "0",
            cwd=self.root, env={"HOME": str(self.root)}, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(proc.communicate(), 5)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"--tls-cert", err)

        # TLS key validation: reject loose permissions and symlinks via O_NOFOLLOW.
        key_dir = self.root / "tls"
        key_dir.mkdir(mode=0o700)
        key = key_dir / "server.key"
        key.write_text("dummy-key\n", encoding="utf-8")
        key.chmod(0o600)
        orbitd._validate_tls_key(key)
        key.chmod(0o644)
        with self.assertRaises(PermissionError):
            orbitd._validate_tls_key(key)
        key.chmod(0o600)
        link = key_dir / "link.key"
        link.symlink_to(key)
        with self.assertRaises(PermissionError):
            orbitd._validate_tls_key(link)
        link_dir = self.root / "tls-link"
        link_dir.symlink_to(key_dir, target_is_directory=True)
        with self.assertRaises(PermissionError):
            orbitd._validate_tls_key(link_dir / "server.key")

        # CSP always present; HSTS present only when tls=True.
        plain_resp = orbitd.Response(200, {"ok": True}).encode(tls=False)
        tls_resp = orbitd.Response(200, {"ok": True}).encode(tls=True)
        self.assertIn(b"Content-Security-Policy: default-src 'self'", plain_resp)
        self.assertNotIn(b"Strict-Transport-Security:", plain_resp)
        self.assertIn(b"Strict-Transport-Security: max-age=31536000", tls_resp)

    async def test_wave15_1_revoke_all_and_worker_token_scope_lifecycle(self):
        await self.start(require_auth=True, observer_token=True)
        controller = {"Authorization": "Bearer " + self.daemon.auth.controller_token}
        local_hdr = {"Authorization": "Bearer " + self.daemon.auth.local_token}
        cookie = await self.pair("controller")

        # Non-loopback revoke-all is rejected as loopback_only.
        req = orbitd.Request("POST", "/api/auth/revoke-all", {},
                             {"host": self.host, "authorization": "Bearer " + self.daemon.auth.controller_token}, b"")
        with self.assertRaises(orbitd.auth.HTTPError) as ctx:
            await self.daemon._route(req, "192.0.2.9")
        self.assertEqual(ctx.exception.code, "loopback_only")

        proj = (await self.request("POST", "/api/projects", self.project, 201, **controller))["project"]
        grp1 = (await self.request("POST", "/api/groups",
                                   {"project_id": proj["id"], "name": "G1"}, 201, **controller))["group"]
        grp2 = (await self.request("POST", "/api/groups",
                                   {"project_id": proj["id"], "name": "G2"}, 201, **controller))["group"]

        # Spawn worker in grp1 and verify scoped ORBIT_TOKEN.
        worker = (await self.request("POST", "/api/sessions", {
            "project_id": proj["id"], "group_id": grp1["id"], "role": "worker", "harness": "shell",
        }, 201, **controller))["session"]
        wid = worker["id"]
        w_tok = self.backend.spawns[wid][2]["ORBIT_TOKEN"]
        w_hdr = {"Authorization": "Bearer " + w_tok}

        # Open a browser WS and revoke all browser sessions via loopback controller.
        reader, writer = await asyncio.open_connection("127.0.0.1", self.daemon.port)
        try:
            writer.write((
                f"GET /ws/sessions/{wid} HTTP/1.1\r\nHost: {self.host}\r\nCookie: {cookie}\r\n"
                "Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
                "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n"
            ).encode("ascii"))
            await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            revoked = await self.request("POST", "/api/auth/revoke-all", {}, 200, **local_hdr)
            self.assertGreaterEqual(revoked["revoked_sessions"], 1)
            self.assertGreaterEqual(revoked["closed_websockets"], 1)
        finally:
            writer.close()
            await writer.wait_closed()
        # Browser cookie is now dead, while local_token and worker token still work.
        await self.request("GET", "/api/auth/me", status=401, Cookie=cookie)
        await self.request("GET", "/api/auth/me", status=200, **local_hdr)

        # Allowed worker reads & own-session board post.
        self.assertEqual((await self.request("GET", "/api/auth/me", **w_hdr))["role"], "worker")
        self.assertEqual((await self.request("GET", "/api/capabilities", **w_hdr))["role"], "worker")
        self.assertEqual((await self.request("GET", f"/api/sessions/{wid}", **w_hdr))["session"]["id"], wid)
        await self.request("GET", f"/api/groups/{grp1['id']}", **w_hdr)
        await self.request("GET", f"/api/groups/{grp1['id']}/events", **w_hdr)
        await self.request("GET", f"/api/groups/{grp1['id']}/health", **w_hdr)
        ev = (await self.request("POST", f"/api/groups/{grp1['id']}/events",
                                 {"kind": "handoff", "summary": "Done", "session_id": wid},
                                 201, **w_hdr))["event"]
        self.assertEqual(ev["session_id"], wid)

        # Forged session_id or missing session_id on own group -> 403.
        await self.request("POST", f"/api/groups/{grp1['id']}/events",
                           {"kind": "handoff", "summary": "Spoof", "session_id": wid + 99}, 403, **w_hdr)
        await self.request("POST", f"/api/groups/{grp1['id']}/events",
                           {"kind": "handoff", "summary": "NoSid"}, 403, **w_hdr)

        # Denied routes -> 403.
        await self.request("GET", f"/api/groups/{grp2['id']}", status=403, **w_hdr)
        await self.request("GET", "/api/projects", status=403, **w_hdr)
        await self.request("POST", "/api/sessions",
                           {"project_id": proj["id"], "harness": "shell"}, 403, **w_hdr)
        await self.request("POST", f"/api/sessions/{wid}/input", {"text": "hi"}, 403, **w_hdr)
        await self.request("POST", f"/api/sessions/{wid}/kill", {}, 403, **w_hdr)
        await self.request("PATCH", "/api/settings", {"default_harness": "codex"}, 403, **w_hdr)
        await self.request("POST", "/api/auth/revoke-all", {}, 403, **w_hdr)

        # PATCH changing group revokes the worker token.
        await self.request("PATCH", f"/api/sessions/{wid}", {"group_id": grp2["id"]}, 200, **controller)
        await self.request("GET", "/api/auth/me", status=401, **w_hdr)

        # Spawn another worker and verify exit revokes its token via _watch finally.
        w2 = (await self.request("POST", "/api/sessions", {
            "project_id": proj["id"], "group_id": grp1["id"], "role": "worker", "harness": "shell",
        }, 201, **controller))["session"]
        w2_tok = self.backend.spawns[w2["id"]][2]["ORBIT_TOKEN"]
        await self.request("GET", "/api/auth/me", Authorization="Bearer " + w2_tok)
        await self.request("POST", f"/api/sessions/{w2['id']}/kill", {}, 200, **controller)
        await self.request("GET", "/api/auth/me", status=401, Authorization="Bearer " + w2_tok)

        # Structured batch revokes all batch worker tokens in finally.
        seen_tokens = []
        class FakeExec:
            async def run(self, sid, harness, prompt, cwd, env=None, **opts):
                seen_tokens.append(env.get("ORBIT_TOKEN"))
                return {"session_id": sid, "state": "done", "exit_code": 0, "summary": "ok"}

        self.daemon.backends["structured"] = FakeExec()
        await self.request("POST", f"/api/groups/{grp1['id']}/batch", {
            "tasks": [{"harness": "codex", "prompt": "check"}], "post_board": False,
        }, 200, **controller)
        self.assertEqual(len(seen_tokens), 1)
        self.assertIsNotNone(seen_tokens[0])
        await self.request("GET", "/api/auth/me", status=401, Authorization="Bearer " + seen_tokens[0])

    async def test_worker_token_revoked_on_silent_kill_and_project_delete(self):
        class SilentKillBackend(EchoBackend):
            async def kill(self, session_id, sig=signal.SIGTERM, grace_seconds=3.0):
                self.kills.append((session_id, sig))

        self.backend = SilentKillBackend()
        await self.start(require_auth=True, observer_token=True)
        controller = {"Authorization": "Bearer " + self.daemon.auth.controller_token}
        proj = (await self.request("POST", "/api/projects",
                                   {"name": "p", "root_path": str(self.root)}, 201, **controller))["project"]
        grp = (await self.request("POST", "/api/groups",
                                  {"project_id": proj["id"], "name": "g"}, 201, **controller))["group"]

        # Worker ignoring/delaying exit on kill must still lose its token immediately.
        w1 = (await self.request("POST", "/api/sessions", {
            "project_id": proj["id"], "group_id": grp["id"], "role": "worker", "harness": "shell",
        }, 201, **controller))["session"]
        w1_tok = self.backend.spawns[w1["id"]][2]["ORBIT_TOKEN"]
        await self.request("GET", "/api/auth/me", Authorization="Bearer " + w1_tok)
        await self.request("POST", f"/api/sessions/{w1['id']}/kill", {}, 200, **controller)
        await self.request("GET", "/api/auth/me", status=401, Authorization="Bearer " + w1_tok)

        # Deleting a project must immediately revoke worker tokens of cascade-deleted sessions.
        w2 = (await self.request("POST", "/api/sessions", {
            "project_id": proj["id"], "group_id": grp["id"], "role": "worker", "harness": "shell",
        }, 201, **controller))["session"]
        w2_tok = self.backend.spawns[w2["id"]][2]["ORBIT_TOKEN"]
        await self.request("GET", "/api/auth/me", Authorization="Bearer " + w2_tok)
        await self.request("DELETE", f"/api/projects/{proj['id']}", status=204, **controller)
        await self.request("GET", "/api/auth/me", status=401, Authorization="Bearer " + w2_tok)

    async def test_tls_cookie_and_expiry(self):
        auth = orbitd.auth.Auth(required=True, observer_token=False, tls=True)
        identity = auth.pair("::1", auth.controller_token)
        self.assertIn("; Secure", auth.cookie(identity.token))
        headers = {"host": "[::1]:4780", "cookie": "orbit_session=" + identity.token,
                   "origin": "https://[::1]:4780"}
        auth.check_origin(headers)
        self.assertIs(auth.authenticate("::1", headers), identity)
        with patch.object(orbitd.auth.time, "time", return_value=identity.expires_at):
            with self.assertRaises(orbitd.auth.HTTPError) as ctx:
                auth.authenticate("::1", headers)
            self.assertEqual(ctx.exception.status, 401)

    async def test_logout_revokes_open_socket(self):
        await self.start(require_auth=True, observer_token=True)
        controller = {"Authorization": "Bearer " + self.daemon.auth.controller_token}
        sid = (await self.spawn(controller))["id"]
        cookie = await self.pair("observer")
        reader, _ = await self.websocket(sid, Cookie=cookie, Origin=self.origin)
        await self.receive(reader, 2)
        await self.receive(reader, 1)
        await self.request("POST", "/api/auth/logout", status=403, Cookie=cookie, Origin="null")
        await self.request("POST", "/api/auth/logout", status=204, Cookie=cookie, Origin=self.origin)
        self.assertEqual(await asyncio.wait_for(reader.read(), 3), b"")
        await self.websocket(sid, status=401, Cookie=cookie)

    async def test_observer_http_and_ws_permissions(self):
        await self.start(require_auth=True, observer_token=True)
        controller = {"Authorization": "Bearer " + self.daemon.auth.controller_token}
        sid = (await self.spawn(controller))["id"]
        cookie = await self.pair("observer")
        path = f"/api/sessions/{sid}"
        await self.request("GET", path, Cookie=cookie)
        for method, url, data in (("POST", path + "/input", {"text": "x"}),
                                  ("PATCH", path, {"title": "Edit"}), ("DELETE", path, None)):
            error = await self.request(method, url, data, 403, Cookie=cookie, Origin=self.origin)
            self.assertEqual(error["error"]["code"], "forbidden")
        await self.websocket(sid, 401)
        await self.websocket(sid, 403, Cookie=cookie, Origin="http://attacker.invalid")
        await self.websocket(sid + 1, 404, **controller)
        reader, writer = await self.websocket(sid, Cookie=cookie, Origin=self.origin)
        self.assertEqual(await self.receive(reader, 2), b"{terminal}")
        self.assertEqual((await self.receive(reader, 1))["role"], "observer")
        writer.write(frame(2, b"x") + frame(1, b'{"type":"resize","cols":80,"rows":24}'))
        for _ in range(2):
            self.assertEqual((await self.receive(reader, 1))["code"], "read_only")
        self.assertFalse(self.backend.writes)
        self.assertEqual(self.backend.snapshot(sid)["cols"], 120)
        await self.backend.write(sid, b"live")
        self.assertEqual(await self.receive(reader, 2), b"live")
        writer.write(frame(8, b"\x03\xe8"))
        self.assertEqual(await self.receive(reader, 8), b"\x03\xe8")

    async def test_websocket_round_trip_and_exit(self):
        await self.start()
        sid = (await self.spawn())["id"]
        reader, writer = await self.websocket(sid, Origin=self.origin)
        self.assertEqual(await self.receive(reader, 2), b"{terminal}")
        self.assertEqual(await self.receive(reader, 1), dict(type="state", session_id=sid, seq=1,
                         state="running", role="controller", cols=120, rows=36))
        writer.write(frame(2, b"{", final=False) + frame(9, b"ping") + frame(0, b"x" * 200))
        self.assertEqual(await self.receive(reader, 10), b"ping")
        self.assertEqual(await self.receive(reader, 2), b"{" + b"x" * 200)
        writer.write(frame(1, b'{"type":"resize","cols":85,"rows":22}') + frame(1, b'{"type":"ping"}'))
        self.assertEqual(await self.receive(reader, 1), {"type": "pong"})
        self.assertEqual(self.backend.snapshot(sid)["cols"], 85)
        await self.backend.kill(sid)
        self.assertEqual(await self.receive(reader, 1),
                         dict(type="exit", session_id=sid, exit_code=0, signal=None))
        detail = await self.request("GET", f"/api/sessions/{sid}")
        self.assertEqual(detail["session"]["state"], "exited")

    async def test_delete_session_guards_and_cleanup(self):
        await self.start(require_auth=True, observer_token=True)
        controller = {"Authorization": "Bearer " + self.daemon.auth.controller_token}
        s1 = await self.spawn(controller)
        sid1 = s1["id"]
        path1 = f"/api/sessions/{sid1}"

        # Running session refused without ?force=1
        conflict = await self.request("DELETE", path1, status=409, **controller)
        self.assertEqual(conflict["error"]["code"], "conflict")
        self.assertEqual(self.backend.snapshot(sid1)["state"], "running")

        # Invalid force query rejected
        await self.request("DELETE", path1 + "?force=yes", status=400, **controller)

        # ?force=1 stops, removes in-memory backend handle, and deletes DB row
        await self.request("DELETE", path1 + "?force=1", status=204, **controller)
        self.assertNotIn(sid1, self.backend.sessions)
        await self.request("GET", path1, status=404, **controller)

        # Exited session deletes without ?force=1 and cleans up backend handle
        s2 = await self.spawn(controller)
        sid2 = s2["id"]
        path2 = f"/api/sessions/{sid2}"
        await self.request("POST", path2 + "/kill", {"signal": "SIGTERM"}, **controller)

        # Observer cannot delete even an exited session; mismatched Origin rejected
        obs_cookie = await self.pair("observer")
        for url in (path2, path2 + "?force=1"):
            err = await self.request("DELETE", url, status=403, Cookie=obs_cookie, Origin=self.origin)
            self.assertEqual(err["error"]["code"], "forbidden")
        ctrl_cookie = await self.pair("controller")
        await self.request("DELETE", path2, status=403, Cookie=ctrl_cookie, Origin="http://attacker.invalid")

        await self.request("DELETE", path2, status=204, Cookie=ctrl_cookie, Origin=self.origin)
        self.assertNotIn(sid2, self.backend.sessions)
        await self.request("GET", path2, status=404, **controller)

    async def test_websocket_rejects_unmasked_input(self):
        await self.start()
        sid = (await self.spawn())["id"]
        reader, writer = await self.websocket(sid)
        await self.receive(reader, 2)
        await self.receive(reader, 1)
        writer.write(b"\x82\x01x")
        self.assertEqual((await self.receive(reader, 8))[:2], struct.pack("!H", 1002))
        self.assertFalse(self.backend.writes)

    async def test_replay_after_signal(self):
        await self.start()
        sid = (await self.spawn())["id"]
        self.backend.sessions[sid].update(state="error", exit_code=-signal.SIGTERM)
        self.backend.emit(sid, type="exit", exit_code=None, signal=signal.SIGTERM)
        reader, writer = await self.websocket(sid)
        self.assertEqual(await self.receive(reader, 2), b"{terminal}")
        self.assertEqual((await self.receive(reader, 1))["state"], "error")
        self.assertEqual(await self.receive(reader, 1),
                         dict(type="exit", session_id=sid, signal=signal.SIGTERM, exit_code=None))
        writer.write(frame(8, await self.receive(reader, 8)))

    async def test_rejects_ambiguous_requests_before_mutation(self):
        await self.start()
        for extra in ("Host: another.invalid", "Origin: null\r\nOrigin: " + self.origin,
                      "Content-Length: 0", "Transfer-Encoding: chunked"):
            with self.subTest(extra=extra):
                reader, writer = await asyncio.open_connection("127.0.0.1", self.daemon.port)
                try:
                    body = json.dumps(self.project).encode()
                    writer.write((f"POST /api/projects HTTP/1.1\r\nHost: {self.host}\r\n"
                                  f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                                  f"{extra}\r\n\r\n").encode() + body)
                    self.assertTrue((await asyncio.wait_for(reader.readline(), 3)).startswith(b"HTTP/1.1 400 "))
                finally:
                    writer.close()
                    await writer.wait_closed()
        self.assertEqual(await self.request("GET", "/api/projects"), {"projects": []})

    async def test_long_frame_and_message_cap(self):
        await self.start()
        sid = (await self.spawn())["id"]
        reader, writer = await self.websocket(sid)
        await self.receive(reader, 2)
        await self.receive(reader, 1)
        data = b"x" * 65536
        writer.write(frame(2, data))
        self.assertEqual(await self.receive(reader, 2), data)
        writer.write(struct.pack("!BBQ", 0x82, 0xff, 1048577))
        self.assertEqual(await self.receive(reader, 8), struct.pack("!H", 1009))
        self.assertEqual(self.backend.writes, [(sid, data)])

    async def test_session_tail_ansi_stripping_and_permissions(self):
        await self.start(require_auth=True, observer_token=True)
        controller = {"Authorization": "Bearer " + self.daemon.auth.controller_token}
        sid = (await self.spawn(controller))["id"]
        cookie = await self.pair("observer")
        self.backend.sessions[sid]["buffer"] = (
            b"\x1b]0;title\x07line1\r\n"
            b"\x1b[32mline2\x1b[0m\r\n"
            b"old\roverwrite\r\n"
            b"line4"
        )
        # Observer can read tail with ANSI stripped by default
        stripped = await self.request("GET", f"/api/sessions/{sid}/tail?lines=3", Cookie=cookie)
        self.assertEqual(stripped["session_id"], sid)
        self.assertEqual(stripped["lines"], 3)
        self.assertEqual(stripped["text"], "line2\noverwrite\nline4")
        # raw=1 preserves ANSI escape codes
        raw = await self.request("GET", f"/api/sessions/{sid}/tail?lines=4&raw=1", Cookie=cookie)
        self.assertIn("\x1b[32mline2\x1b[0m", raw["text"])
        # Validation errors & missing session
        await self.request("GET", f"/api/sessions/{sid}/tail?lines=0", status=400, Cookie=cookie)
        await self.request("GET", f"/api/sessions/{sid}/tail?lines=501", status=400, Cookie=cookie)
        await self.request("GET", f"/api/sessions/{sid}/tail?raw=2", status=400, Cookie=cookie)
        await self.request("GET", f"/api/sessions/{sid + 99}/tail", status=404, Cookie=cookie)

    async def test_forgejo_and_worktree_routes(self):
        fake_forgejo = Mock()
        fake_forgejo.status.return_value = {
            "configured": True, "reachable": True, "base_url": "http://192.168.1.20:3000",
            "repos": ["owner/app"], "version": "9.0.0", "error": None,
        }
        fake_forgejo.summary.return_value = {
            "configured": True, "reachable": True, "base_url": "http://192.168.1.20:3000",
            "fetched_at": 1700000000, "repos": [], "error": None,
        }
        wt_dir = self.root / ".orbit-worktrees" / "wt-1"
        wt_dir.mkdir(parents=True)
        fake_worktrees = Mock()
        fake_worktrees.list_worktrees.return_value = [{"name": "wt-1", "path": str(wt_dir), "dirty": False}]
        fake_worktrees.inspect_worktree.return_value = {"name": "wt-1", "patch": "", "dirty": False}
        fake_worktrees.remove_worktree.return_value = None

        await self.start(require_auth=True, observer_token=True,
                         forgejo=fake_forgejo, worktrees=fake_worktrees)
        controller = {"Authorization": "Bearer " + self.daemon.auth.controller_token}
        cookie = await self.pair("observer")
        proj = (await self.request("POST", "/api/projects", self.project, 201, **controller))["project"]
        pid = proj["id"]

        # Forgejo routes are read-only and open to observers
        st = await self.request("GET", "/api/forgejo/status", Cookie=cookie)
        self.assertTrue(st["reachable"])
        await self.request("GET", "/api/forgejo/summary?refresh=1", Cookie=cookie)
        fake_forgejo.summary.assert_called_once_with(force=True)
        await self.request("GET", "/api/forgejo/summary?refresh=2", status=400, Cookie=cookie)

        # Worktree list and diff allowed for observers; DELETE requires controller
        listed = await self.request("GET", f"/api/projects/{pid}/worktrees", Cookie=cookie)
        self.assertEqual(listed["project_id"], pid)
        self.assertEqual(len(listed["worktrees"]), 1)
        diff = await self.request("GET", f"/api/projects/{pid}/worktrees/wt-1/diff", Cookie=cookie)
        self.assertEqual(diff["worktree"]["name"], "wt-1")
        await self.request("DELETE", f"/api/projects/{pid}/worktrees/wt-1", status=403,
                           Cookie=cookie, Origin=self.origin)
        await self.request("GET", f"/api/projects/{pid}/worktrees/missing/diff", status=404, **controller)
        await self.request("DELETE", f"/api/projects/{pid}/worktrees/missing", status=404, **controller)

        # Dirty worktree conflict surfaces as 409; clean delete returns 204
        fake_worktrees.remove_worktree.side_effect = RuntimeError("Worktree is dirty.")
        await self.request("DELETE", f"/api/projects/{pid}/worktrees/wt-1", status=409, **controller)
        fake_worktrees.remove_worktree.side_effect = None
        await self.request("DELETE", f"/api/projects/{pid}/worktrees/wt-1", status=204, **controller)
        fake_worktrees.remove_worktree.assert_called_with(str(self.root), wt_dir, force=False)

    async def test_wave3_lan_viewer_restart_and_snapshot(self):
        # Pre-seed an active-looking session row so startup reconciliation marks it exited.
        with orbitd.store.open_directory(self.db_path) as db:
            proj = orbitd.store.create_project(db, "Preseed", str(self.root), default_harness="shell")
            stale = orbitd.store.create_session(db, proj["id"], harness="shell", title="Stale")
            orbitd.store.update_session(db, stale["id"], state="running")

        fake_lan = Mock()
        fake_lan.summary.return_value = {
            "configured": True, "reachable": True, "base_url": "http://192.168.1.20:8080",
            "fetched_at": 1700000000, "hosts": [], "venues": [], "error": None,
        }
        await self.start(require_auth=True, observer_token=True, lan_viewer=fake_lan)
        controller = {"Authorization": "Bearer " + self.daemon.auth.controller_token}
        cookie = await self.pair("observer")

        # Startup reconciliation transitioned stale session to exited.
        reconciled = await self.request("GET", f"/api/sessions/{stale['id']}", Cookie=cookie)
        self.assertEqual(reconciled["session"]["state"], "exited")

        # LAN viewer summary allows observer and validates refresh param.
        lan = await self.request("GET", "/api/lan-viewer/summary?refresh=1", Cookie=cookie)
        self.assertTrue(lan["reachable"])
        fake_lan.summary.assert_called_once_with(force=True)
        await self.request("GET", "/api/lan-viewer/summary?refresh=2", status=400, Cookie=cookie)

        # Group snapshot allows observer and returns Markdown handoff summary.
        grp = (await self.request("POST", "/api/groups",
                                  {"project_id": proj["id"], "name": "SnapGroup"}, 201, **controller))["group"]
        await self.request("POST", f"/api/groups/{grp['id']}/events",
                           {"kind": "handoff", "summary": "Wave 3 ready"}, 201, **controller)
        snap = await self.request("GET", f"/api/groups/{grp['id']}/snapshot?max_events=10", Cookie=cookie)
        self.assertEqual(len(snap["handoffs"]), 1)
        self.assertIn("Wave 3 ready", snap["markdown"])

        # Restart exited coordinator cleanly replaces coordinator_session_id; observer gets 403.
        coord = (await self.request("POST", "/api/sessions", {
            "project_id": proj["id"], "group_id": grp["id"],
            "role": "coordinator", "harness": "shell", "title": "Lead",
        }, 201, **controller))["session"]
        # Active session cannot be restarted.
        await self.request("POST", f"/api/sessions/{coord['id']}/restart",
                           {"resume": True}, 400, **controller)
        await self.request("POST", f"/api/sessions/{coord['id']}/kill", {}, 200, **controller)
        await self.request("POST", f"/api/sessions/{coord['id']}/restart",
                           {"resume": True}, 403, Cookie=cookie, Origin=self.origin)
        restarted = await self.request("POST", f"/api/sessions/{coord['id']}/restart",
                                       {"resume": True}, 201, **controller)
        self.assertEqual(restarted["replaced_session_id"], coord["id"])
        self.assertFalse(restarted["cwd_fallback"])
        new_id = restarted["session"]["id"]
        self.assertNotEqual(new_id, coord["id"])
        updated_grp = (await self.request("GET", f"/api/groups/{grp['id']}", **controller))["group"]
        self.assertEqual(updated_grp["coordinator_session_id"], new_id)

    async def test_wave4_result_health_and_batch(self):
        class FakeExecBackend:
            def __init__(self):
                self._results = {}
                self._snaps = {}

            async def run(self, sid, harness, prompt, cwd, env=None, **opts):
                res = {"session_id": sid, "state": "done", "exit_code": 0, "summary": f"{harness}: ok"}
                self._results[sid] = res
                self._snaps[sid] = {"pid": 4200 + sid, "state": "exited", "seq": 9, "exit_code": 0,
                                    "cols": 80, "rows": 24, "buffer": b""}
                return res

            def result(self, sid):
                if sid not in self._results:
                    raise LookupError("No result.")
                return self._results[sid]

            def snapshot(self, sid):
                if sid not in self._snaps:
                    raise LookupError("No snapshot.")
                return self._snaps[sid]

        exec_backend = FakeExecBackend()
        await self.start(require_auth=True, observer_token=True, exec_backend=exec_backend)
        controller = {"Authorization": "Bearer " + self.daemon.auth.controller_token}
        cookie = await self.pair("observer")

        proj = (await self.request("POST", "/api/projects",
                                   {"name": "Wave4", "root_path": str(self.root), "default_harness": "shell"},
                                   201, **controller))["project"]
        grp = (await self.request("POST", "/api/groups",
                                  {"project_id": proj["id"], "name": "BatchGrp"}, 201, **controller))["group"]
        # PTY session rejects /result with 400.
        pty_s = (await self.request("POST", "/api/sessions", {
            "project_id": proj["id"], "group_id": grp["id"], "role": "worker", "harness": "shell",
        }, 201, **controller))["session"]
        await self.request("GET", f"/api/sessions/{pty_s['id']}/result", status=400, Cookie=cookie)

        # Observer cannot run batch (403).
        tasks = [{"harness": "codex", "prompt": "check", "title": "T1"}]
        await self.request("POST", f"/api/groups/{grp['id']}/batch",
                           {"tasks": tasks}, 403, Cookie=cookie, Origin=self.origin)

        # Controller runs batch; result and health readable by observer.
        batch = await self.request("POST", f"/api/groups/{grp['id']}/batch",
                                   {"tasks": tasks, "max_concurrency": 16, "post_board": True}, 200, **controller)
        self.assertEqual(batch["group_id"], grp["id"])
        self.assertEqual(len(batch["results"]), 1)
        sid = batch["results"][0]["session_id"]
        self.assertEqual(batch["results"][0]["state"], "done")

        # Omitting max_concurrency uses automatic RAM-aware scaling.
        auto_batch = await self.request("POST", f"/api/groups/{grp['id']}/batch",
                                        {"tasks": tasks, "post_board": False}, 200, **controller)
        self.assertEqual(len(auto_batch["results"]), 1)
        self.assertEqual(auto_batch["results"][0]["state"], "done")

        res = await self.request("GET", f"/api/sessions/{sid}/result", Cookie=cookie)
        self.assertEqual(res["summary"], "codex: ok")

        health = await self.request("GET", f"/api/groups/{grp['id']}/health", Cookie=cookie)
        self.assertEqual(health["group_id"], grp["id"])
        self.assertEqual(health["counts"]["total"], 3)
        self.assertEqual(health["handoffs_since_dispatch"], 1)

    async def test_wave5_doctor_and_worktree_prune(self):
        fake_doctor = Mock()
        fake_doctor.run_doctor.return_value = {
            "ok": True, "checked_at": 1700000000,
            "summary": {"ok": 1, "warn": 0, "fail": 0, "total": 1},
            "checks": [{"id": "db_integrity", "category": "database", "status": "ok",
                        "message": "ok", "remediation": None}],
        }
        fake_worktrees = Mock()
        fake_worktrees.prune_clean_orphans.return_value = {
            "candidates": ["/tmp/wt-clean"], "removed": [], "skipped_dirty": ["/tmp/wt-dirty"],
        }
        await self.start(require_auth=True, observer_token=True,
                         doctor=fake_doctor, worktrees=fake_worktrees)
        controller = {"Authorization": "Bearer " + self.daemon.auth.controller_token}
        cookie = await self.pair("observer")

        # Doctor is observer-safe and validates network flag.
        doc = await self.request("GET", "/api/doctor?network=1", Cookie=cookie)
        self.assertTrue(doc["ok"])
        self.assertTrue(fake_doctor.run_doctor.call_args.kwargs["check_network"])
        await self.request("GET", "/api/doctor?network=2", status=400, Cookie=cookie)

        # Worktree prune is controller-only and validates dry_run boolean.
        proj = (await self.request("POST", "/api/projects",
                                   {"name": "PruneProj", "root_path": str(self.root), "default_harness": "shell"},
                                   201, **controller))["project"]
        await self.request("POST", f"/api/projects/{proj['id']}/worktrees/prune",
                           {"dry_run": True}, 403, Cookie=cookie, Origin=self.origin)
        await self.request("POST", f"/api/projects/{proj['id']}/worktrees/prune",
                           {"dry_run": "yes"}, 400, **controller)
        pruned = await self.request("POST", f"/api/projects/{proj['id']}/worktrees/prune",
                                    {"dry_run": True}, 200, **controller)
        self.assertEqual(pruned["project_id"], proj["id"])
        self.assertTrue(pruned["dry_run"])
        self.assertEqual(pruned["candidates"], ["/tmp/wt-clean"])

    async def test_wave6_search_log_and_timeline(self):
        await self.start(require_auth=True, observer_token=True)
        controller = {"Authorization": "Bearer " + self.daemon.auth.controller_token}
        cookie = await self.pair("observer")

        proj = (await self.request("POST", "/api/projects",
                                   {"name": "Wave6Alpha", "root_path": str(self.root), "default_harness": "shell"},
                                   201, **controller))["project"]
        grp = (await self.request("POST", "/api/groups",
                                  {"project_id": proj["id"], "name": "SearchGroup"}, 201, **controller))["group"]
        sess = (await self.request("POST", "/api/sessions", {
            "project_id": proj["id"], "group_id": grp["id"],
            "role": "worker", "harness": "shell", "title": "Finder",
        }, 201, **controller))["session"]
        await self.request("POST", f"/api/groups/{grp['id']}/events",
                           {"kind": "handoff", "summary": "Needle ready token=secretvalue", "session_id": sess["id"]},
                           201, **controller)

        # Observer can search, export log, and view timeline.
        found = await self.request("GET", f"/api/search?q=Needle&group_id={grp['id']}&limit=10", Cookie=cookie)
        self.assertEqual(found["total"], 1)
        self.assertEqual(found["events"][0]["summary"], "Needle ready token=[redacted]")
        await self.request("GET", "/api/search", status=400, Cookie=cookie)

        log = await self.request("GET", f"/api/sessions/{sess['id']}/log?lines=20", Cookie=cookie)
        self.assertEqual(log["session_id"], sess["id"])
        self.assertIn("Orbit session", log["text"])
        await self.request("GET", f"/api/sessions/{sess['id']}/log?lines=0", status=400, Cookie=cookie)

        timeline = await self.request("GET", f"/api/groups/{grp['id']}/timeline?limit=20", Cookie=cookie)
        self.assertEqual(timeline["event_counts_by_kind"]["handoff"], 1)
        self.assertEqual(timeline["handoffs_by_session"][str(sess["id"])], 1)
        self.assertEqual(len(timeline["entries"]), 2)

    async def test_wave7_export_import_and_remotes(self):
        fake_remotes = Mock()
        stored_profiles = []
        fake_remotes.load_profiles.side_effect = lambda: list(stored_profiles)
        fake_remotes.validate_profile.side_effect = lambda p: {
            "name": p["name"], "url": p["url"], "ssh_host": p.get("ssh_host"),
            "remote_port": p.get("remote_port", 4780), "local_port": p.get("local_port"),
            "use_mullvad_exclude": bool(p.get("use_mullvad_exclude", False)),
            "notes": p.get("notes", ""),
        }
        def _upsert(p):
            stored_profiles[:] = [x for x in stored_profiles if x["name"] != p["name"]] + [p]
            return list(stored_profiles)
        def _delete(name):
            before = len(stored_profiles)
            stored_profiles[:] = [x for x in stored_profiles if x["name"] != name]
            if len(stored_profiles) == before:
                raise LookupError("Missing profile.")
            return list(stored_profiles)
        fake_remotes.upsert_profile.side_effect = _upsert
        fake_remotes.delete_profile.side_effect = _delete

        await self.start(require_auth=True, observer_token=True, remotes=fake_remotes)
        controller = {"Authorization": "Bearer " + self.daemon.auth.controller_token}
        cookie = await self.pair("observer")

        proj = (await self.request("POST", "/api/projects",
                                   {"name": "PortProj", "root_path": str(self.root), "default_harness": "shell"},
                                   201, **controller))["project"]
        # Export/import are controller-only; observer gets 403.
        await self.request("GET", "/api/export", status=403, Cookie=cookie)
        await self.request("POST", "/api/import", {"bundle": {}}, 403, Cookie=cookie, Origin=self.origin)

        bundle = await self.request("GET", "/api/export?include_events=1&include_sessions=1", **controller)
        self.assertEqual(bundle["schema"], 1)
        self.assertEqual(len(bundle["projects"]), 1)

        preview = await self.request("POST", "/api/import", {
            "bundle": bundle, "mode": "merge", "remaps": [], "dry_run": True,
        }, 200, **controller)
        self.assertTrue(preview["ok"])
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["counts"]["projects"]["matched"], 1)
        self.assertEqual(proj["name"], "PortProj")

        # Remotes: GET observer-safe, POST/DELETE controller-only.
        await self.request("POST", "/api/remotes", {"name": "dev", "url": "http://127.0.0.1:4781"},
                           403, Cookie=cookie, Origin=self.origin)
        saved = await self.request("POST", "/api/remotes", {
            "name": "dev", "url": "http://127.0.0.1:4781",
            "ssh_host": "user@192.168.1.20", "local_port": 4781,
        }, 200, **controller)
        self.assertEqual(saved["profile"]["name"], "dev")
        listed = await self.request("GET", "/api/remotes", Cookie=cookie)
        self.assertEqual(len(listed["profiles"]), 1)
        await self.request("DELETE", "/api/remotes/dev", status=403, Cookie=cookie, Origin=self.origin)
        await self.request("DELETE", "/api/remotes/dev", status=204, **controller)
        self.assertEqual((await self.request("GET", "/api/remotes", Cookie=cookie))["profiles"], [])

    async def test_wave8_capabilities_shared_fleet_and_profile(self):
        fake_shared = Mock()
        summary = {
            "checked_at": 1700000000,
            "codex": {"available": True, "running": True, "status": "running", "cli_version": "0.180.0",
                      "app_server_version": "0.180.0", "backend": "pid", "error": None},
            "agy": {"available": True, "running": False, "status": "inactive", "error": None},
            "default_config": {"model": "gpt-6.3-astra", "model_reasoning_effort": "ultra"},
            "profiles": [{"name": "fast", "model": "gpt-6.3-astra", "model_reasoning_effort": "high"}],
            "capacity": {"mem_available_mb": 16384, "host_headroom_mb": 2048, "per_worker_mb": 150,
                         "recommended_max_workers": 32, "active_workers": 0, "headroom_workers": 32, "mode": "shared"},
            "warnings": [],
        }
        fake_shared.shared_server_summary.return_value = summary
        fake_shared.start_codex_daemon.return_value = summary["codex"]
        fake_shared.start_agy_server.return_value = {"available": True, "running": True, "status": "running", "error": None}
        fake_remotes = Mock()
        fake_remotes.load_profiles.return_value = []
        fake_viewer = Mock()
        fake_viewer.base_url = "http://127.0.0.1:8080"
        fake_viewer.summary.return_value = {"reachable": True, "hosts": [], "venues": []}

        await self.start(require_auth=True, observer_token=True,
                         shared=fake_shared, remotes=fake_remotes, lan_viewer=fake_viewer)
        controller = {"Authorization": "Bearer " + self.daemon.auth.controller_token}
        cookie = await self.pair("observer")

        health = await self.request("GET", "/api/health")
        self.assertRegex(health["daemon_id"], r"^[0-9a-f]{32}$")

        caps = await self.request("GET", "/api/capabilities", Cookie=cookie)
        self.assertEqual(caps["schema"], 1)
        self.assertEqual(caps["daemon_id"], health["daemon_id"])
        self.assertEqual(caps["role"], "observer")
        self.assertIn("shared_servers", caps["features"])
        self.assertIn("fleet", caps["features"])

        shared_resp = await self.request("GET", "/api/shared-servers", Cookie=cookie)
        self.assertTrue(shared_resp["codex"]["running"])

        await self.request("POST", "/api/shared-servers/start", {"harness": "codex"},
                           403, Cookie=cookie, Origin=self.origin)
        await self.request("POST", "/api/shared-servers/start", {"harness": "shell"},
                           400, **controller)
        started = await self.request("POST", "/api/shared-servers/start", {"harness": "agy"},
                                     200, **controller)
        self.assertEqual(started["harness"], "agy")
        self.assertTrue(started["result"]["running"])

        fleet = await self.request("GET", "/api/fleet?refresh=1", Cookie=cookie)
        self.assertEqual(fleet["schema"], 1)
        self.assertEqual(fleet["totals"]["daemons_online"], 1)
        self.assertEqual(fleet["daemons"][0]["name"], "local")
        fake_viewer.summary.assert_called_once_with(force=True)
        await self.request("GET", "/api/fleet?refresh=2", status=400, Cookie=cookie)

        with patch.object(orbitd.harnesses, "resolve_executable", return_value=sys.executable):
            argv = orbitd.command("codex", "pty", str(self.root), {"profile": "fast"})
        self.assertIn("-p", argv)
        self.assertIn("fast", argv)

    async def test_batch_nonblocking_live_sizing_and_atomic_dispatch(self):
        started = asyncio.Event()
        release = asyncio.Event()
        captured = {}
        real_batch = orbitd.sibling("orbit_batch")

        async def fake_run_batch(backend, db, gid, tasks, **kwargs):
            captured.update(kwargs)
            cb = kwargs["on_worker_delta"]
            cb(1)
            started.set()
            await release.wait()
            cb(-1)
            return [{"index": 0, "state": "done", "exit_code": 0, "summary": "ok"}]

        fake_batch_mod = Mock()
        fake_batch_mod.MAX_CONCURRENCY = real_batch.MAX_CONCURRENCY
        fake_batch_mod.run_structured_batch = fake_run_batch
        fake_shared = Mock()
        fake_shared.shared_server_summary.side_effect = lambda *, active_workers=0: {
            "codex": {"running": False, "available": True, "status": "inactive"},
            "capacity": {"headroom_workers": 3, "active_workers": active_workers, "mode": "embedded"},
        }
        exec_backend = Mock()
        exec_backend.close_all = AsyncMock()
        pty_backend = Mock()
        pty_backend.close_all = AsyncMock()
        pty_backend.write_all = AsyncMock(return_value=16)
        self.backend = pty_backend

        await self.start(exec_backend=exec_backend, batch=fake_batch_mod, shared=fake_shared)
        pid = (await self.request("POST", "/api/projects",
                                  {"name": "p", "root_path": str(self.root)}, 201))["project"]["id"]
        gid = (await self.request("POST", "/api/groups",
                                  {"project_id": pid, "name": "g"}, 201))["group"]["id"]
        self.daemon._watchers[999] = asyncio.create_task(asyncio.sleep(10))
        self.addCleanup(self.daemon._watchers[999].cancel)

        batch_task = asyncio.create_task(self.request(
            "POST", f"/api/groups/{gid}/batch",
            {"tasks": [{"harness": "codex", "prompt": "hi"}]}, 200,
        ))
        await asyncio.wait_for(started.wait(), 3)
        self.assertEqual(self.daemon._active_worker_count(), 2)
        ev = await self.request("POST", f"/api/groups/{gid}/events",
                                {"kind": "info", "summary": "concurrent"}, 201)
        self.assertEqual(ev["event"]["summary"], "concurrent")
        release.set()
        res = await asyncio.wait_for(batch_task, 3)
        self.assertEqual(res["group_id"], gid)
        self.assertEqual(self.daemon._active_worker_count(), 1)
        self.assertIsNone(captured["max_concurrency"])
        self.assertFalse(captured["codex_shared"])
        self.assertEqual(captured["active_workers"], 1)

        with patch.object(orbitd.harnesses, "resolve_executable", return_value=sys.executable):
            pty_backend.spawn = AsyncMock(return_value={"pid": 1, "state": "running"})
            pty_backend.subscribe = lambda sid: self._empty_events()
            sid = (await self.request("POST", "/api/sessions",
                                      {"project_id": pid, "group_id": gid,
                                       "harness": "codex", "role": "worker"}, 201))["session"]["id"]
        sent = await self.request("POST", f"/api/sessions/{sid}/input",
                                  {"text": "a\nb", "submit": True}, 200)
        self.assertEqual(sent["bytes_written"], 16)
        writes = pty_backend.write_all.call_args.args[1]
        self.assertTrue(writes[0][0].startswith(b"\x1b[200~"))
        self.assertIn(b"\x1b[201~", writes[0][0])

        dispatched = await self.request("POST", f"/api/groups/{gid}/dispatch",
                                        {"target": [sid], "prompt": "a\nb", "submit": True}, 200)
        self.assertEqual(dispatched["results"][0]["bytes_written"], 16)

    async def _empty_events(self):
        if False:
            yield {}

    async def test_wave13_settings_git_remotes_and_files(self):
        settings_mod = orbitd.sibling("orbit_settings")
        settings_dir = self.root / "orbit-cfg"
        settings_dir.mkdir(mode=0o700)
        settings_path = settings_dir / "settings.json"

        class ScopedSettings:
            @staticmethod
            def resolve_effective_settings():
                return settings_mod.resolve_effective_settings(path=settings_path, env={})

            @staticmethod
            def update_settings(patch):
                return settings_mod.update_settings(patch, path=settings_path)

        repo = self.root / "repo"
        repo.mkdir()
        (repo / "hello.txt").write_text("hi\ntoken=supersecret\n", encoding="utf-8")
        (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
        git_env = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C",
                   "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        for cmd in (
            ["git", "-C", str(repo), "init", "-b", "main"],
            ["git", "-C", str(repo), "config", "user.name", "Orbit Test"],
            ["git", "-C", str(repo), "config", "user.email", "test@orbit.invalid"],
            ["git", "-C", str(repo), "remote", "add", "origin", "https://user:pass@example.invalid/org/repo.git"],
            ["git", "-C", str(repo), "add", "hello.txt"],
            ["git", "-C", str(repo), "commit", "-m", "Init"],
        ):
            subprocess.run(cmd, check=True, env=git_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        await self.start(require_auth=True, observer_token=True, settings=ScopedSettings())
        controller = {"Authorization": "Bearer " + self.daemon.auth.controller_token}
        cookie = await self.pair("observer")

        proj = (await self.request("POST", "/api/projects",
                                   {"name": "Repo", "root_path": str(repo), "default_harness": "shell"},
                                   201, **controller))["project"]

        # Settings: observer can GET, cannot PATCH; controller can PATCH non-secret fields only.
        initial = await self.request("GET", "/api/settings", Cookie=cookie)
        self.assertEqual(initial["schema"], 1)
        self.assertEqual(initial["effective"]["forgejo_provider"], "auto")
        await self.request("PATCH", "/api/settings", {"forgejo_provider": "gitea"},
                           403, Cookie=cookie, Origin=self.origin)
        await self.request("PATCH", "/api/settings", {"api_token": "secret"}, 400, **controller)
        updated = await self.request("PATCH", "/api/settings",
                                     {"forgejo_provider": "gitea", "default_harness": "codex"},
                                     200, **controller)
        self.assertEqual(updated["effective"]["forgejo_provider"], "gitea")
        self.assertEqual(updated["effective"]["default_harness"], "codex")

        # Read-only Git remotes: strips URL credentials.
        remotes = await self.request("GET", f"/api/projects/{proj['id']}/git-remotes", Cookie=cookie)
        self.assertEqual(remotes["branch"], "main")
        self.assertEqual(len(remotes["remotes"]), 1)
        self.assertNotIn("pass", remotes["remotes"][0]["fetch_url"])

        # Scoped file browser & preview: blocks traversal and sensitive files, redacts assignments.
        listing = await self.request("GET", f"/api/projects/{proj['id']}/files", Cookie=cookie)
        self.assertEqual([e["name"] for e in listing["entries"]], ["hello.txt"])
        preview = await self.request("GET", f"/api/projects/{proj['id']}/file-preview?path=hello.txt",
                                     Cookie=cookie)
        self.assertFalse(preview["binary"])
        self.assertIn("[redacted]", preview["content"])
        self.assertNotIn("supersecret", preview["content"])
        await self.request("GET", f"/api/projects/{proj['id']}/file-preview?path=.env", status=403, Cookie=cookie)
        await self.request("GET", f"/api/projects/{proj['id']}/file-preview?path=../outside", status=400, Cookie=cookie)

    async def test_file_raw_scoped_image_and_headers(self):
        # One grayscale pixel, including non-UTF-8 bytes.
        png = bytes.fromhex(
            "89504e470d0a1a0a0000000d49484452000000010000000108000000003a7e9b55"
            "0000000a49444154789c636000000002000148afa4710000000049454e44ae426082"
        )
        files = Mock(spec=["resolve_scoped_root", "read_file_image"])
        scoped = self.root / ".orbit-worktrees" / "topic"
        files.resolve_scoped_root.return_value = scoped
        files.read_file_image.return_value = {
            "path": str(scoped / "art/pixel.png"), "size": len(png), "media_type": "image/png", "data": png,
        }
        await self.start(files=files, require_auth=True, observer_token=True)
        project = (await self.request("POST", "/api/projects", self.project, 201,
                                      Authorization="Bearer " + self.daemon.auth.controller_token))["project"]
        path = f"/api/projects/{project['id']}/file-raw"
        cookie = await self.pair("observer")
        body = await self.request("GET", path + "?path=art%2Fpixel.png&worktree=topic",
                                  Cookie=cookie, **{"If-None-Match": "*"})
        self.assertEqual(body, png)
        files.resolve_scoped_root.assert_called_once_with(project["root_path"], worktree="topic")
        files.read_file_image.assert_called_once_with(scoped, "art/pixel.png")
        for name, value in (("Content-Type", "image/png"), ("Content-Length", str(len(png))),
                            ("Content-Disposition", "inline"), ("Content-Security-Policy", "default-src 'none'"),
                            ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
                            ("Cache-Control", "no-store")):
            self.assertEqual(self.headers.get_all(name), [value], name)
        self.assertNotIn("ETag", self.headers)
        self.assertNotIn("Strict-Transport-Security", self.headers)

        request = orbitd.Request("GET", path, {"path": "art/pixel.png", "worktree": "topic"},
                                 {"authorization": "Bearer " + self.daemon.auth.observer_token}, b"")
        response = await self.daemon._route(request, "192.0.2.9")
        head, body = response.encode(tls=True).split(b"\r\n\r\n", 1)
        self.assertIn(b"Strict-Transport-Security: max-age=31536000", head)
        self.assertEqual(body, png)

    async def test_file_raw_rejects_workers_invalid_queries_and_svg(self):
        files = Mock(spec=["resolve_scoped_root", "read_file_image"])
        files.resolve_scoped_root.return_value = self.root
        files.read_file_image.side_effect = ValueError("Unsupported or invalid image file.")
        await self.start(files=files)
        project = (await self.request("POST", "/api/projects", self.project, 201))["project"]
        path = f"/api/projects/{project['id']}/file-raw"
        worker = self.daemon.auth.issue_worker_token(1, None, project["id"])
        await self.request("GET", path + "?path=pixel.png", status=403, Authorization="Bearer " + worker)
        await self.request("GET", path, status=400)
        await self.request("GET", path + "?path=pixel.png&max_bytes=1", status=400)
        files.resolve_scoped_root.assert_not_called()
        files.read_file_image.assert_not_called()

        error = await self.request("GET", path + "?path=icon.svg", status=400)
        self.assertEqual(error["error"]["code"], "invalid_request")
        files.resolve_scoped_root.assert_called_once_with(project["root_path"], worktree=None)
        files.read_file_image.assert_called_once_with(self.root, "icon.svg")

    async def test_wave14_1_settings_consumers_live_refresh(self):
        settings_mod = orbitd.sibling("orbit_settings")
        settings_dir = self.root / "live-cfg"
        settings_dir.mkdir(mode=0o700)
        settings_path = settings_dir / "settings.json"
        env_overrides = {}

        class ScopedSettings:
            @staticmethod
            def resolve_effective_settings():
                return settings_mod.resolve_effective_settings(path=settings_path, env=env_overrides)

            @staticmethod
            def update_settings(patch):
                return settings_mod.update_settings(patch, path=settings_path)

        await self.start(settings=ScopedSettings())
        # Prime cached clients before saving settings.
        self.assertEqual(self.daemon._forgejo_service().base_url, "")
        self.assertEqual(self.daemon._lan_viewer_service().base_url, "http://127.0.0.1:8080")

        updated = await self.request("PATCH", "/api/settings", {
            "forgejo_url": "http://192.168.1.20:3000",
            "forgejo_repos": ["org/repo"],
            "forgejo_provider": "gitea",
            "lan_viewer_url": "http://192.168.1.20:8080",
            "default_harness": "codex",
            "default_codex_profile": "fast",
        }, 200)
        self.assertEqual(updated["effective"]["forgejo_provider"], "gitea")
        # Both cached clients were invalidated and rebuilt from saved settings.
        fj = self.daemon._forgejo_service()
        self.assertEqual(fj.base_url, "http://192.168.1.20:3000")
        self.assertEqual(fj.repos, ("org/repo",))
        self.assertEqual(fj.provider, "gitea")
        lv = self.daemon._lan_viewer_service()
        self.assertEqual(lv.base_url, "http://192.168.1.20:8080")

        # Env override wins without modifying saved values.
        env_overrides["ORBIT_FORGEJO_PROVIDER"] = "forgejo"
        self.daemon._forgejo = None
        self.assertEqual(self.daemon._forgejo_service().provider, "forgejo")
        env_overrides.clear()

        # New project defaults harness from saved settings when omitted.
        proj = (await self.request("POST", "/api/projects",
                                   {"name": "Saved", "root_path": str(self.root)}, 201))["project"]
        self.assertEqual(proj["default_harness"], "codex")

        # Codex spawn picks up saved default_codex_profile when omitted.
        with patch.object(orbitd.harnesses, "resolve_executable", return_value=sys.executable):
            spawned = await self.request("POST", "/api/sessions",
                                         {"project_id": proj["id"], "harness": "codex"}, 201)
        self.assertEqual(spawned["session"]["harness"], "codex")
        argv = self.backend.spawns[spawned["session"]["id"]][0]
        self.assertIn("-p", argv)
        self.assertIn("fast", argv)

    async def test_wave15_cloud_batch_routes_and_auth(self):
        cloud_mod = orbitd.sibling("orbit_cloud_batch")
        cfg_dir = self.root / "cloud-cfg"
        cfg_dir.mkdir(mode=0o700)
        cfg_path = cfg_dir / "cloud-batch.json"

        class ScopedCloudBatch:
            @staticmethod
            def cloud_batch_status():
                return cloud_mod.cloud_batch_status(cloud_mod.load_cloud_batch_config(path=cfg_path, env={}))

            @staticmethod
            def run_cloud_batch(db, gid, payload):
                cfg = cloud_mod.load_cloud_batch_config(path=cfg_path, env={})
                return cloud_mod.run_cloud_batch(db, gid, payload, config=cfg)

        await self.start(require_auth=True, observer_token=True, cloud_batch=ScopedCloudBatch())
        controller = {"Authorization": "Bearer " + self.daemon.auth.controller_token}
        cookie = await self.pair("observer")

        proj = (await self.request("POST", "/api/projects",
                                   {"name": "CloudProj", "root_path": str(self.root), "default_harness": "shell"},
                                   201, **controller))["project"]
        group = (await self.request("POST", "/api/groups",
                                    {"project_id": proj["id"], "name": "CloudGroup"},
                                    201, **controller))["group"]

        # Status endpoint is read-only and available to observers.
        status = await self.request("GET", "/api/cloud-batch/status", Cookie=cookie)
        self.assertEqual(status["schema"], 1)
        self.assertFalse(status["enabled"])
        self.assertEqual(status["limits"]["max_budget_usd"], 1.0)
        self.assertEqual(status["limits"]["max_gb"], 100.0)

        # Capabilities advertise cloud_batch.
        caps = await self.request("GET", "/api/capabilities", Cookie=cookie)
        self.assertIn("cloud_batch", caps["features"])

        sample = {"tasks": [{"id": "t1", "prompt": "Summarize offline metrics."}], "bucket": "free"}
        # Observer cannot run cloud batches on either route.
        await self.request("POST", f"/api/groups/{group['id']}/cloud-batch", sample,
                           403, Cookie=cookie, Origin=self.origin)
        await self.request("POST", f"/api/groups/{group['id']}/batch", {**sample, "provider": "cloud"},
                           403, Cookie=cookie, Origin=self.origin)

        # Controller offline dry-run succeeds on both /cloud-batch and /batch (provider="cloud").
        dry1 = await self.request("POST", f"/api/groups/{group['id']}/cloud-batch", sample, 200, **controller)
        self.assertEqual(dry1["state"], "dry_run")
        self.assertTrue(dry1["dry_run"])
        self.assertIsNotNone(dry1["board_event_id"])
        self.assertEqual(dry1["telemetry"]["kind"], "telemetry")

        dry2 = await self.request("POST", f"/api/groups/{group['id']}/batch",
                                  {**sample, "provider": "cloud", "post_board": False}, 200, **controller)
        self.assertEqual(dry2["state"], "dry_run")
        self.assertIsNone(dry2["board_event_id"])

        # Live execution is rejected 403 while disabled on host.
        await self.request("POST", f"/api/groups/{group['id']}/cloud-batch",
                           {**sample, "dry_run": False}, 403, **controller)

        # Caps and forbidden secrets are rejected 400.
        await self.request("POST", f"/api/groups/{group['id']}/cloud-batch",
                           {**sample, "total_budget_usd": 2.5}, 400, **controller)
        await self.request("POST", f"/api/groups/{group['id']}/cloud-batch",
                           {"tasks": [{"id": "s1", "prompt": "Use google.env to call API"}]},
                           400, **controller)

    async def test_isolated_cli_and_signals(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(sig=sig):
                child = await asyncio.create_subprocess_exec(
                    sys.executable, "-I", "-B", str(Path(orbitd.__file__).resolve()), "--port", "0",
                    cwd=self.root, env={"HOME": str(self.root)}, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE)
                try:
                    line = await asyncio.wait_for(child.stdout.readline(), 5)
                    self.assertRegex(line, rb"^Orbit listening on http://127\.0\.0\.1:[0-9]+\n$")
                    self.host = line.decode().strip().split("//")[1]
                    await self.request("GET", "/api/auth/me")
                    child.send_signal(sig)
                    out, err = await asyncio.wait_for(child.communicate(), 5)
                    self.assertEqual((child.returncode, out, err), (0, b"", b""))
                finally:
                    if child.returncode is None:
                        child.kill()
                        await child.wait()
