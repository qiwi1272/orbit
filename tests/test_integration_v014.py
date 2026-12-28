"""End-to-end integration tests across orbitd, orbit_pty, orbit_groups, orbit_ctl, web, and orbit."""
from __future__ import annotations

import asyncio
from http.client import HTTPConnection
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import orbit

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("orbitd", REPO / "orbitd.py")
orbitd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(orbitd)


def _ws_frame(opcode: int, data: bytes) -> bytes:
    mask = b"xyzw"
    head = bytes([0x80 | opcode])
    size = len(data)
    if size < 126:
        head += bytes([0x80 | size])
    elif size < 65536:
        head += struct.pack("!BH", 0xFE, size)
    else:
        head += struct.pack("!BQ", 0xFF, size)
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data))


async def _ws_recv(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    first, second = await asyncio.wait_for(reader.readexactly(2), 5)
    opcode = first & 0x0F
    size = second & 0x7F
    if size == 126:
        size = int.from_bytes(await asyncio.wait_for(reader.readexactly(2), 5), "big")
    elif size == 127:
        size = int.from_bytes(await asyncio.wait_for(reader.readexactly(8), 5), "big")
    return opcode, await asyncio.wait_for(reader.readexactly(size), 5)


class IntegrationV014Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db_path = self.root / "accounts.sqlite3"

    async def _http(self, host: str, method: str, path: str, data=None, expected=200):
        def call():
            conn = HTTPConnection(host, timeout=5)
            try:
                headers = {}
                body = None
                if data is not None:
                    headers["Content-Type"] = "application/json; charset=utf-8"
                    body = json.dumps(data).encode("utf-8")
                conn.request(method, path, body, headers)
                resp = conn.getresponse()
                return resp.status, resp.read()
            finally:
                conn.close()

        status, content = await asyncio.to_thread(call)
        self.assertEqual(status, expected, (method, path, content))
        if status == 204:
            return None
        return json.loads(content) if path.startswith("/api/") else content

    async def test_live_pty_websocket_kill_and_reap(self):
        daemon = orbitd.OrbitDaemon(port=0, db_path=self.db_path, web_root=REPO / "web")
        await daemon.start()
        self.addAsyncCleanup(daemon.close)
        host = f"127.0.0.1:{daemon.port}"

        index = await self._http(host, "GET", "/")
        self.assertIn(b"<title>Orbit</title>", index)
        app_js = await self._http(host, "GET", "/static/app.js")
        self.assertIn(b"Isolate workers in Git worktrees", app_js)
        health = await self._http(host, "GET", "/api/health")
        self.assertEqual(health["bind_mode"], "loopback")
        self.assertFalse(health["auth_required"])

        proj = (await self._http(host, "POST", "/api/projects", {
            "name": "Smoke",
            "root_path": str(self.root),
            "default_harness": "shell",
        }, 201))["project"]
        created = await self._http(host, "POST", "/api/sessions", {
            "project_id": proj["id"],
            "harness": "shell",
            "mode": "pty",
        }, 201)
        sid = created["session"]["id"]
        pid = created["runtime"]["pid"]

        reader, writer = await asyncio.open_connection("127.0.0.1", daemon.port)
        try:
            writer.write((
                f"GET /ws/sessions/{sid} HTTP/1.1\r\n"
                f"Host: {host}\r\n"
                "Connection: Upgrade\r\n"
                "Upgrade: websocket\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n"
            ).encode("ascii"))
            headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            self.assertIn(b"101 Switching Protocols", headers)

            # Initial snapshot binary frame + state JSON frame
            op, _ = await _ws_recv(reader)
            self.assertEqual(op, 2)
            op, state_raw = await _ws_recv(reader)
            self.assertEqual(op, 1)
            state_msg = json.loads(state_raw)
            self.assertEqual(state_msg["role"], "controller")
            self.assertEqual(state_msg["state"], "running")

            writer.write(_ws_frame(2, b"printf 'SMOKE_OK_%s\\n' \"$$\"\r"))
            await writer.drain()

            buf = bytearray()
            expected_marker = f"SMOKE_OK_{pid}".encode("ascii")
            while expected_marker not in buf:
                op, payload = await _ws_recv(reader)
                if op == 2:
                    buf.extend(payload)
        finally:
            writer.close()
            await writer.wait_closed()

        killed = await self._http(host, "POST", f"/api/sessions/{sid}/kill", {"signal": "SIGTERM"})
        self.assertEqual(killed, {"session_id": sid, "state": "exited"})
        detail = await self._http(host, "GET", f"/api/sessions/{sid}")
        self.assertEqual(detail["session"]["state"], "exited")

        # Confirm the child PID was reaped cleanly.
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    async def test_live_orbit_ctl_against_orbitd(self):
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-B", str(REPO / "orbitd.py"),
            "--port", "0", "--db", str(self.db_path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={"HOME": str(self.root), "PATH": os.environ.get("PATH", os.defpath)},
        )
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), 5)
            url = line.decode("ascii").strip().split(" ", 3)[3]
            host = url.split("//", 1)[1]

            proj = (await self._http(host, "POST", "/api/projects", {
                "name": "CtlTest",
                "root_path": str(self.root),
                "default_harness": "shell",
            }, 201))["project"]
            group = (await self._http(host, "POST", "/api/groups", {
                "project_id": proj["id"],
                "name": "G1",
            }, 201))["group"]

            env = {"ORBIT_DAEMON_URL": url, "PATH": os.environ.get("PATH", os.defpath)}

            async def run_ctl(*args):
                p = await asyncio.create_subprocess_exec(
                    sys.executable, "-I", "-B", str(REPO / "orbit_ctl.py"), *args, "--json",
                    env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                out, err = await asyncio.wait_for(p.communicate(), 5)
                self.assertEqual(p.returncode, 0, err.decode("utf-8", "replace"))
                return json.loads(out)

            spawned = await run_ctl("spawn", "--harness", "shell", "--role", "worker",
                                    "--group", str(group["id"]), "--title", "ShWorker")
            sid = spawned["session"]["id"]

            sent = await run_ctl("send", "--session", str(sid), "--prompt", "echo CTL_HI")
            self.assertEqual(sent["session_id"], sid)
            await run_ctl("board", "--group", str(group["id"]), "--session", str(sid),
                          "--post", "All set", "--kind", "handoff")
            status = await run_ctl("status", "--group", str(group["id"]))
            self.assertEqual(len(status["sessions"]), 1)
            summary = await run_ctl("summary", "--group", str(group["id"]))
            self.assertEqual(summary["events"][-1]["summary"], "All set")

            proc.send_signal(signal.SIGTERM)
            await asyncio.wait_for(proc.wait(), 5)
            self.assertEqual(proc.returncode, 0)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    @unittest.skipUnless(shutil.which("git"), "requires local Git")
    async def test_daemon_auto_worktree_and_failed_spawn_cleanup(self):
        repo = self.root / "repo"
        repo.mkdir()
        git_env = {"PATH": os.environ["PATH"], "HOME": str(self.root), "GIT_CONFIG_NOSYSTEM": "1"}
        subprocess.run(["git", "init", "-q"], cwd=repo, env=git_env, check=True)
        (repo / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=repo, env=git_env, check=True)
        subprocess.run(
            ["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "init"],
            cwd=repo, env=git_env, check=True,
        )

        daemon = orbitd.OrbitDaemon(port=0, db_path=self.db_path, web_root=REPO / "web")
        await daemon.start()
        self.addAsyncCleanup(daemon.close)
        host = f"127.0.0.1:{daemon.port}"

        proj = (await self._http(host, "POST", "/api/projects", {
            "name": "WT",
            "root_path": str(repo),
            "default_harness": "shell",
        }, 201))["project"]
        group = (await self._http(host, "POST", "/api/groups", {
            "project_id": proj["id"],
            "name": "Iso",
            "use_worktrees": True,
        }, 201))["group"]

        worker = (await self._http(host, "POST", "/api/sessions", {
            "project_id": proj["id"],
            "group_id": group["id"],
            "role": "worker",
            "harness": "shell",
        }, 201))["session"]
        self.assertIsNotNone(worker["worktree_path"])
        self.assertEqual(worker["cwd"], worker["worktree_path"])
        self.assertTrue(Path(worker["worktree_path"]).is_dir())
        self.assertEqual(Path(worker["worktree_path"]).parent, repo / ".orbit-worktrees")

        # Simulate backend spawn failure and verify auto-created worktree is removed.
        before = set((repo / ".orbit-worktrees").iterdir())
        backend = daemon.backends["pty"]
        with patch.object(backend, "spawn", side_effect=OSError("simulated failure")):
            await self._http(host, "POST", "/api/sessions", {
                "project_id": proj["id"],
                "group_id": group["id"],
                "role": "worker",
                "harness": "shell",
            }, 500)
        after = set((repo / ".orbit-worktrees").iterdir())
        self.assertEqual(before, after)

    async def test_live_worker_scoped_token_handoff_and_revocation(self):
        daemon = orbitd.OrbitDaemon(port=0, require_auth=True, db_path=self.db_path, web_root=REPO / "web")
        await daemon.start()
        self.addAsyncCleanup(daemon.close)
        host = f"127.0.0.1:{daemon.port}"
        ctl = str(REPO / "orbit_ctl.py")
        base_env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "ORBIT_DAEMON_URL": f"http://{host}",
            "ORBIT_TOKEN": daemon.auth.local_token,
        }

        def _req(method, path, data=None, token=None, expected=200):
            conn = HTTPConnection(host, timeout=5)
            try:
                hdrs = {}
                if token:
                    hdrs["Authorization"] = "Bearer " + token
                body = None
                if data is not None:
                    hdrs["Content-Type"] = "application/json; charset=utf-8"
                    body = json.dumps(data).encode("utf-8")
                conn.request(method, path, body, hdrs)
                resp = conn.getresponse()
                raw = resp.read()
                self.assertEqual(resp.status, expected, (method, path, raw))
                return json.loads(raw) if raw else None
            finally:
                conn.close()

        proj = (await asyncio.to_thread(
            _req, "POST", "/api/projects",
            {"name": "SecInt", "root_path": str(self.root), "default_harness": "shell"},
            daemon.auth.local_token, 201))["project"]
        grp = (await asyncio.to_thread(
            _req, "POST", "/api/groups",
            {"project_id": proj["id"], "name": "SecGrp"},
            daemon.auth.local_token, 201))["group"]
        worker = (await asyncio.to_thread(
            _req, "POST", "/api/sessions",
            {"project_id": proj["id"], "group_id": grp["id"], "role": "worker", "harness": "shell"},
            daemon.auth.local_token, 201))["session"]
        wid = worker["id"]
        wtok = next(t for t, ident in daemon.auth._worker_tokens.items() if ident.session_id == wid)

        # Worker posts its own handoff via orbit-ctl successfully.
        ok = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-I", "-B", ctl, "board", "--group", str(grp["id"]),
             "--session", str(wid), "--kind", "handoff", "--post", "Worker scoped handoff"],
            env={**base_env, "ORBIT_TOKEN": wtok},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)

        # Worker cannot spawn peer sessions.
        denied = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-I", "-B", ctl, "spawn", "--harness", "shell", "--group", str(grp["id"])],
            env={**base_env, "ORBIT_TOKEN": wtok},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
        )
        self.assertNotEqual(denied.returncode, 0)

        # Killing worker revokes its token immediately.
        await asyncio.to_thread(_req, "POST", f"/api/sessions/{wid}/kill", {}, daemon.auth.local_token, 200)
        await asyncio.to_thread(_req, "GET", "/api/auth/me", None, wtok, 401)

    @unittest.skipUnless(os.environ.get("DISPLAY"), "Requires Tk")
    def test_workspace_button_lazy_and_local_only(self):
        import tkinter as tk

        with patch("orbit.shutil.which", side_effect=AssertionError("unexpected CLI lookup")):
            p = orbit.AccountPanel(tk, tk.Tk(), self.db_path)
        self.addCleanup(p.close)

        with patch.object(orbit, "workspace_listening", side_effect=[False, True]), \
                patch.object(orbit.launcher, "launch") as launch, \
                patch.object(orbit, "open_workspace_url") as open_url:
            p.workspace_button.invoke()
            launch.assert_called_once()
            argv = launch.call_args.args[0]
            self.assertEqual(argv[0], sys.executable)
            self.assertEqual(argv[1], "-I")
            self.assertTrue(argv[2].endswith("orbitd.py"))
            self.assertEqual(argv[3:], ["--port", str(orbit.WORKSPACE_PORT)])
            self.assertNotIn("--lan", argv)
            open_url.assert_called_once_with(f"http://127.0.0.1:{orbit.WORKSPACE_PORT}/")


if __name__ == "__main__":
    unittest.main()
