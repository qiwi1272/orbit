"""Exercise the standalone workspace against disposable loopback daemons."""
from __future__ import annotations

import asyncio
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]


def sibling(name):
    module = sys.modules.get(name) or sys.modules.get(f"orbit_lib.{name}")
    if module is not None:
        sys.modules.setdefault(name, module)
        return module
    root = Path(__file__).resolve().parents[1]
    for path in (root / f"{name}.py", root / "orbit_lib" / f"{name}.py"):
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


workspace = sibling("orbit_workspace")
remotes = sibling("orbit_remotes")
EXPECTED = "X-Orbit-Expected-Daemon-Id"
UPGRADE = {
    "Connection": "Upgrade", "Upgrade": "websocket",
    "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==", "Sec-WebSocket-Version": "13",
}


class WorkspaceHelpers(unittest.TestCase):
    def test_static_tls_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            web = Path(tmp)
            (web / "index.html").write_bytes(b"index")
            for value, status in (("", b"200 OK"), ("*", b"304 Not Modified")):
                with self.subTest(status=status):
                    reply = workspace._asset(web, "/", if_none_match=value, tls=True)
                    head, body = reply.split(b"\r\n\r\n", 1)
                    self.assertEqual(head.split(b"\r\n", 1)[0], b"HTTP/1.1 " + status)
                    self.assertIn(b"Strict-Transport-Security: max-age=31536000", head)
                    self.assertEqual(body, b"" if value else b"index")

    def test_loopback_validation(self):
        for url in ("http://127.0.0.1:4780", "https://[::1]:4780/", "http://LOCALHOST/base"):
            self.assertTrue(workspace.is_loopback_url(url), url)
        for url in (None, "", "127.0.0.1", "http://127.0.0.2", "https://192.168.1.2",
                    "http://localhost:0", "http://localhost:65536", "http://localhost.invalid",
                    "http://user@127.0.0.1", "http://localhost/?x=1", "file:///tmp"):
            with self.subTest(url=url):
                self.assertFalse(workspace.is_loopback_url(url))
                with self.assertRaises(ValueError):
                    workspace.WorkspaceServer(local_daemon=url)
        for host in ("0.0.0.0", "::", "10.1.2.3", "localhost.invalid"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                workspace.WorkspaceServer(host=host)

    def test_cookie_attributes(self):
        rewrite = workspace.rewrite_set_cookie_path
        self.assertEqual(rewrite("a=b; pAtH=/old; Secure; SameSite=Strict; HttpOnly", "dev.1"),
                         "a=b; Path=/d/dev.1/; Secure; SameSite=Strict; HttpOnly")
        self.assertEqual(rewrite("a=; Max-Age=0; HttpOnly", "dev-2"),
                         "a=; Max-Age=0; HttpOnly; Path=/d/dev-2/")
        self.assertEqual(rewrite("Path=abc; HttpOnly", "a_b"),
                         "Path=abc; HttpOnly; Path=/d/a_b/")
        expires = "Expires=Wed, 21 Oct 2037 07:28:00 GMT"
        self.assertEqual(rewrite(f"a=b;{expires}; Path = /; Secure", "dev"),
                         f"a=b;{expires}; Path=/d/dev/; Secure")
        for name in ("", "../dev", "bad;name", "dev\n", "a" * 65):
            with self.subTest(name=name), self.assertRaises(ValueError):
                rewrite("a=b", name)

    def test_isolated_workspace_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp)
            for module in ("workspace", "hub"):
                shutil.copy(ROOT / f"orbit_{module}.py", dst)
            lib = dst / "orbit_lib"
            lib.mkdir()
            (lib / "__init__.py").write_bytes(b"")
            for module in ("remotes", "forgejo", "lan_viewer", "ws"):
                shutil.copy(ROOT / "orbit_lib" / f"orbit_{module}.py", lib)
            proc = subprocess.run([sys.executable, "-I", "-B", "orbit_workspace.py", "--help"],
                                  cwd=dst, capture_output=True, text=True, timeout=10, check=True)
            for flag in ("--host", "--port", "--local-daemon", "--remotes", "--web-root"):
                self.assertIn(flag, proc.stdout)


class DaemonHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.requests.append((self.command, self.path, self.headers, body))
        if self.path == "/ws/sessions/1":
            self.close_connection = True
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")
            self.end_headers()
            self.connection.settimeout(3)
            self.wfile.write(b"\x81\x02hi")
            self.server.frame = self.rfile.read(8)
            if self.server.frame:
                self.wfile.write(b"\x82\x02\x00\xff")
            else:
                self.server.disconnected.set()
            return
        if self.path == "/api/redirect":
            self.send_response(302)
            self.send_header("Location", "/api/sessions/1")
        elif self.path == "/api/groups/1/batch":
            time.sleep(self.server.batch_delay)
            self.send_response(200)
        elif self.path == "/api/groups/1/slow":
            time.sleep(self.server.batch_delay)
            self.send_response(200)
        elif self.path == "/api/auth/logout":
            self.send_response(204)
            self.send_header("Set-Cookie", "first=; Max-Age=0; Path=/; HttpOnly")
            self.end_headers()
            return
        elif self.path == "/api/projects/1/file-raw":
            data = b"\x89PNG\r\n\x1a\n"
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Disposition", "inline")
            self.send_header("Content-Security-Policy", "default-src 'none'")
            self.send_header("Cache-Control", "public, max-age=60")
            self.send_header("ETag", '"raw"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        elif self.path == "/api/projects/1/file-raw-bad-csp":
            data = b"\x89PNG\r\n\x1a\n"
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Disposition", "inline")
            self.send_header("Content-Security-Policy", "default-src *")
            self.send_header("Content-Security-Policy", "script-src 'unsafe-inline'")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        elif self.path == "/api/health":
            self.send_response(self.server.health_status)
            self.send_header("Connection", "close")
            # The workspace must discard upstream caching directives.
            self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("ETag", '"upstream"')
        else:
            self.send_response(200)
            self.send_header("Set-Cookie", "first=a; Path=/; HttpOnly; SameSite=Strict")
            self.send_header("Set-Cookie", "second=b; Secure")
        data = json.dumps({"daemon_id": self.server.daemon_id, "session_id": 1}).encode()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        try:
            self.end_headers()
            self.wfile.write(data)
        except BrokenPipeError:
            # The workspace closes the slow request before this delayed reply.
            if self.path != "/api/groups/1/slow":
                raise

    do_POST = do_PATCH = do_DELETE = do_GET


class WorkspaceTests(unittest.IsolatedAsyncioTestCase):
    def daemon(self, daemon_id):
        server = ThreadingHTTPServer(("127.0.0.1", 0), DaemonHandler)
        server.requests = []
        server.disconnected = threading.Event()
        server.daemon_id = daemon_id
        server.health_status = 200
        server.batch_delay = 0.0
        server.url = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server

    async def start(self, **options):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.web = root / "web"
        self.web.mkdir()
        self.local = self.daemon("a" * 32)
        self.dev = self.daemon("b" * 32)
        # Reserve a port without listening, so offline tests cannot hit another process.
        offline = socket.socket()
        offline.bind(("127.0.0.1", 0))
        self.addCleanup(offline.close)
        self.profiles = [
            {"name": "dev", "url": self.dev.url, "ssh_host": "user@dev", "notes": "Tunnel"},
            {"name": "lan", "url": "http://192.168.1.21:4780"},
            {"name": "offline", "url": f"http://127.0.0.1:{offline.getsockname()[1]}"},
        ]
        bookmarks = remotes.save_profiles(self.profiles, root / "remotes.json")
        self.server = workspace.WorkspaceServer(port=0, web_root=self.web, local_daemon=self.local.url,
                                                remotes_path=bookmarks, timeout=2, **options)
        await self.server.start()
        self.addAsyncCleanup(self.server.close)
        self.host = f"127.0.0.1:{self.server.port}"
        self.origin = "http://" + self.host

    async def request(self, path, status=200, *, method="GET", body=None, **headers):
        def exchange():
            conn = HTTPConnection(self.host, timeout=4)
            try:
                conn.request(method, path, body=body, headers=headers)
                response = conn.getresponse()
                return response.status, response.headers, response.read()
            finally:
                conn.close()

        code, self.headers, data = await asyncio.to_thread(exchange)
        self.assertIn(code, status if isinstance(status, tuple) else (status,), (method, path))
        return json.loads(data) if self.headers.get_content_type() == "application/json" else data

    def assert_static_headers(self, etag):
        self.assertEqual(self.headers.get_all("ETag"), [etag])
        self.assertEqual(self.headers.get_all("Cache-Control"), ["private, no-cache"])
        self.assertEqual(self.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(self.headers["X-Frame-Options"], "DENY")
        self.assertIn("default-src 'self'", self.headers["Content-Security-Policy"])
        self.assertNotIn("Strict-Transport-Security", self.headers)

    def assert_no_store(self):
        self.assertEqual(self.headers.get_all("Cache-Control"), ["no-store"])
        self.assertNotIn("ETag", self.headers)

    async def test_static_containment_and_headers(self):
        await self.start()
        (self.web / "index.html").write_bytes(b"index")
        (self.web / "app.js").write_bytes(b"app")
        (self.web / "vendor").mkdir()
        (self.web / "vendor/xterm.js").write_bytes(b"vendor")
        outside = self.web.parent / "outside.js"
        outside.write_bytes(b"outside")
        (self.web / "link.js").symlink_to(outside)
        (self.web / "alias").symlink_to(self.web.parent, target_is_directory=True)
        for path, data in (("/", b"index"), ("/static/app.js?v=1", b"app"), ("/vendor/xterm.js", b"vendor")):
            with self.subTest(path=path):
                etag = f'"{hashlib.sha256(data).hexdigest()[:16]}"'
                self.assertEqual(await self.request(path), data)
                self.assert_static_headers(etag)
                csp = self.headers["Content-Security-Policy"]
                self.assertEqual(await self.request(path, 304, **{"If-None-Match": etag}), b"")
                self.assert_static_headers(etag)
                self.assertEqual(self.headers["Content-Security-Policy"], csp)
                self.assertNotIn("Content-Type", self.headers)
                self.assertEqual(self.headers.get("Content-Length", "0"), "0")
        for path in ("/static/../outside.js", "/static/%2e%2e/outside.js", "/vendor/../index.html",
                     "/static/link.js", "/static/alias/outside.js"):
            with self.subTest(path=path):
                await self.request(path, (400, 403, 404), **{"If-None-Match": "*"})
                self.assert_no_store()

    async def test_static_revalidation_uses_current_contents(self):
        await self.start()
        asset = self.web / "app.js"
        asset.write_bytes(b"old")
        path = "/static/app.js"
        await self.request(path)
        etag = self.headers["ETag"]
        for value in (f"W/{etag}", f'"other", {etag}, "last"', f'"other",\tW/{etag}', "*"):
            with self.subTest(value=value):
                self.assertEqual(await self.request(path, 304, **{"If-None-Match": value}), b"")
                self.assert_static_headers(etag)
        asset.write_bytes(b"new")
        self.assertEqual(await self.request(path, **{"If-None-Match": f'"a,*,b", {etag}'}), b"new")
        self.assert_static_headers(f'"{hashlib.sha256(b"new").hexdigest()[:16]}"')

    async def test_api_and_errors_never_cache(self):
        await self.start()
        self.dev.health_status = 503
        for path, status in (("/workspace/config", 200), ("/d/local/api/health", 200),
                             ("/d/dev/api/health", 503), ("/d/dev/api/sessions/1", 200),
                             ("/api/health", 404), ("/static/missing.js", 404)):
            with self.subTest(path=path):
                await self.request(path, status, **{"If-None-Match": "*"})
                self.assert_no_store()

    async def test_config_and_probes(self):
        fetch = Mock()
        await self.start(probe_fetcher=fetch)
        urls = {"local": self.local.url, **{p["name"]: p["url"] for p in self.profiles}}
        fetch.side_effect = lambda url, timeout: (
            503 if url == urls["offline"] + "/api/health" else 200, '{"daemon_id":"probe-id"}')
        config = await self.request("/workspace/config")
        self.assertEqual(config["version"], "0.17.0")
        fetch.assert_not_called()
        hosts = await self.request("/workspace/hosts")
        self.assertCountEqual([call.args[0] for call in fetch.call_args_list],
                              [url + "/api/health" for url in urls.values()])
        for result in (config, hosts):
            self.assertEqual(result["mode"], "workspace")
            self.assertEqual(result["default_host"], "local")
            rows = {row["name"]: row for row in result["hosts"]}
            self.assertEqual({name: row["url"] for name, row in rows.items()}, urls)
            self.assertEqual(rows["dev"]["ssh_host"], "user@dev")
            self.assertEqual(rows["dev"]["notes"], "Tunnel")
            for name, row in rows.items():
                self.assertIs(row["proxied"], name != "lan")
                self.assertIs(row["loopback"], name != "lan")
        for row in hosts["hosts"]:
            self.assertIs(row["reachable"], row["name"] != "offline")
            self.assertEqual(row["daemon_id"], "probe-id" if row["reachable"] else None)

    async def test_distinct_routes_and_cookies(self):
        await self.start()
        for name, daemon in (("local", self.local), ("dev", self.dev)):
            api = "/api/sessions/1?from=2&tag=a%2Fb&tag=b"
            result = await self.request("/d/" + name + api)
            self.assertEqual(result, {"daemon_id": daemon.daemon_id, "session_id": 1})
            self.assertEqual(daemon.requests[-1][1], api)
            self.assertEqual(self.headers.get_all("Set-Cookie"), [
                f"first=a; Path=/d/{name}/; HttpOnly; SameSite=Strict",
                f"second=b; Secure; Path=/d/{name}/",
            ])
        self.assertEqual(len(self.local.requests), 1)
        self.assertEqual(len(self.dev.requests), 1)
        self.assertEqual(await self.request("/d/dev/api/auth/logout", 204, method="POST"), b"")
        self.assert_no_store()
        self.assertEqual(self.headers["Set-Cookie"], "first=; Max-Age=0; Path=/d/dev/; HttpOnly")

    async def test_mutation_origin_and_forwarded_headers(self):
        await self.start()
        headers = {"Cookie": "first=a", "Authorization": "Bearer fixture", "Content-Type": "application/json"}
        path = "/d/dev/api/sessions/1"
        await self.request(path, 403, method="POST", Host="external.invalid", Origin="http://external.invalid")
        for method in ("POST", "PATCH", "DELETE"):
            for origin in ("http://example.invalid", self.dev.url, "null"):
                await self.request(path, 403, method=method, Origin=origin)
            await self.request(path, method=method, body=b"{}", Origin=self.origin, **headers)
            verb, target, sent, body = self.dev.requests[-1]
            self.assertEqual((verb, target, body), (method, "/api/sessions/1", b"{}"))
            self.assertEqual(sent["Host"], self.dev.url.split("//")[1])
            self.assertEqual(sent.get("Origin"), self.dev.url)
            for key, value in headers.items():
                self.assertEqual(sent[key], value)
        await self.request(path, method="POST")  # CLI callers omit Origin.
        self.assertEqual(len(self.dev.requests), 4)
        self.assertFalse(self.local.requests)

    async def test_localhost_identity_probe_matches_proxy(self):
        await self.start()
        authority = f"localhost:{self.dev.server_port}"
        remotes.save_profiles([{"name": "dev", "url": f"http://{authority}"}], self.server.remotes_path)
        resolve = socket.getaddrinfo

        def numeric_only(host, *args, **kwargs):
            if host == "localhost":
                raise socket.gaierror("Unexpected hostname lookup")
            return resolve(host, *args, **kwargs)

        with patch.object(socket, "getaddrinfo", numeric_only):
            await self.request("/d/dev/api/sessions/1", **{EXPECTED: self.dev.daemon_id})
        self.assertEqual([(path, headers["Host"]) for _, path, headers, _ in self.dev.requests],
                         [("/api/health", authority), ("/api/sessions/1", authority)])
        self.assertFalse(self.local.requests)

    async def test_live_identity_guard(self):
        await self.start()
        path = "/d/dev/api/sessions/1"
        guard = {EXPECTED: self.dev.daemon_id}
        await self.request(path, method="PATCH", Cookie="first=a", **guard)
        self.assertEqual([r[1] for r in self.dev.requests], ["/api/health", "/api/sessions/1"])
        self.assertNotIn("Cookie", self.dev.requests[0][2])
        self.dev.daemon_id = "c" * 32
        error = (await self.request(path, 409, method="DELETE", **guard))["error"]
        self.assertEqual(error["code"], "daemon_mismatch")
        self.assertEqual(error["expected"], guard[EXPECTED])
        self.assertEqual(error["actual"], self.dev.daemon_id)
        self.dev.health_status = 503
        failed = await self.request(path, 502, **guard)
        self.assertEqual(failed["error"]["code"], "host_offline")
        self.assertEqual([r[1] for r in self.dev.requests[2:]], ["/api/health", "/api/health"])
        await self.request(path, **{EXPECTED: ""})
        self.assertEqual(len(self.dev.requests), 5)
        self.assertFalse(self.local.requests)

    async def test_refused_hosts_and_no_fallback(self):
        await self.start()
        for name, status, code in (("unknown", 404, "not_found"), ("lan", 403, "loopback_only"),
                                   ("offline", 502, "host_offline")):
            with self.subTest(name=name):
                for endpoint, headers in (("api", {}), ("api", {EXPECTED: "expected"}), ("ws", UPGRADE)):
                    result = await self.request(f"/d/{name}/{endpoint}/sessions/1", status, **headers)
                    self.assertEqual(result["error"]["code"], code)
        self.assertFalse(self.local.requests)
        self.assertFalse(self.dev.requests)

    async def test_profile_changes_cannot_shadow_local(self):
        await self.start()
        remotes.save_profiles([{"name": "local", "url": self.dev.url}], self.server.remotes_path)
        await self.request("/d/local/api/sessions/1", 503)
        remotes.save_profiles([], self.server.remotes_path)
        await self.request("/d/dev/api/sessions/1", 404)
        self.assertFalse(self.local.requests)
        self.assertFalse(self.dev.requests)

    async def test_batch_uses_long_timeout(self):
        await self.start(long_timeout=2.0)
        self.server.timeout = 0.15
        self.dev.batch_delay = 0.35
        batch = await self.request("/d/dev/api/groups/1/batch", 200, method="POST", body=b"{}")
        self.assertEqual(batch["daemon_id"], self.dev.daemon_id)
        await self.request("/d/dev/api/groups/1/slow", 502, method="POST", body=b"{}")
        self.assert_no_store()

    async def test_proxy_does_not_follow_redirect(self):
        await self.start()
        await self.request("/d/dev/api/redirect", 302)
        self.assertNotIn("Location", self.headers)
        self.assertEqual([r[1] for r in self.dev.requests], ["/api/redirect"])

    async def test_file_raw_csp_passthrough_and_filtering(self):
        await self.start()
        body = await self.request("/d/dev/api/projects/1/file-raw", 200)
        self.assertEqual(body, b"\x89PNG\r\n\x1a\n")
        self.assertEqual(self.headers.get_all("Content-Security-Policy"), ["default-src 'none'"])
        self.assertEqual(self.headers.get("Content-Disposition"), "inline")
        self.assertEqual(self.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(self.headers.get("X-Frame-Options"), "DENY")
        self.assert_no_store()
        self.assertNotIn("ETag", self.headers)

        bad_body = await self.request("/d/dev/api/projects/1/file-raw-bad-csp", 200)
        self.assertEqual(bad_body, b"\x89PNG\r\n\x1a\n")
        csps = self.headers.get_all("Content-Security-Policy")
        self.assertEqual(len(csps), 1)
        self.assertNotEqual(csps[0], "default-src *")
        self.assertNotIn("script-src 'unsafe-inline'", csps[0])
        self.assert_no_store()

    async def test_body_limits(self):
        await self.start()
        size = 1024 * 1024 + 1
        for method, endpoint, length in (("POST", "sessions", size), ("PATCH", "import", size),
                                         ("POST", "import", 9 * 1024 * 1024 + 1)):
            await self.request("/d/dev/api/" + endpoint, 413, method=method,
                               **{"Content-Length": str(length)})
        await self.request("/d/dev/api/import", 413, method="POST", body=b"x" * (9 * 1024 * 1024 + 1))
        self.assertFalse(self.dev.requests)
        await self.request("/d/dev/api/import", method="POST", body=b"x" * size)
        self.assertEqual(len(self.dev.requests[0][-1]), size)

    async def websocket(self):
        path = "/d/dev/ws/sessions/1"
        reader, writer = await asyncio.open_connection("127.0.0.1", self.server.port)
        self.addAsyncCleanup(writer.wait_closed)
        self.addCleanup(writer.close)
        headers = {**UPGRADE, "Origin": self.origin, "Host": self.host, "Cookie": "first=a"}
        lines = [f"GET {path} HTTP/1.1"] + [f"{k}: {v}" for k, v in headers.items()]
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
        reply = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        self.assertEqual(reply.split()[1], b"101")
        self.assertIn(b"s3pPLMBiTxaQ9kYGzzhZRbK+xOo=", reply)
        self.assertEqual(await asyncio.wait_for(reader.readexactly(4), 3), b"\x81\x02hi")
        return reader, writer

    async def test_websocket_relay(self):
        await self.start()
        await self.request("/d/dev/ws/sessions/1", 403, Origin=self.dev.url, **UPGRADE)
        self.assertFalse(self.dev.requests)
        reader, writer = await self.websocket()
        frame = b"\x82\x82abcda\x9d"  # masked binary frame containing 00 ff
        writer.write(frame)
        await writer.drain()
        self.assertEqual(await asyncio.wait_for(reader.read(), 3), b"\x82\x02\x00\xff")
        self.assertEqual(self.dev.frame, frame)
        verb, target, sent, _ = self.dev.requests[0]
        self.assertEqual((verb, target), ("GET", "/ws/sessions/1"))
        self.assertEqual(sent["Origin"], self.dev.url)
        self.assertEqual(sent["Host"], self.dev.url.split("//")[1])
        self.assertEqual(sent["Cookie"], "first=a")
        for key, value in UPGRADE.items():
            self.assertEqual(sent[key], value)
        self.assertFalse(self.local.requests)

    async def test_websocket_disconnect_and_shutdown(self):
        await self.start()
        _, writer = await self.websocket()
        writer.close()
        self.assertTrue(await asyncio.to_thread(self.dev.disconnected.wait, 2))
        self.dev.disconnected.clear()
        reader, _ = await self.websocket()
        await asyncio.wait_for(self.server.close(), 2)
        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
        self.assertTrue(await asyncio.to_thread(self.dev.disconnected.wait, 2))


if __name__ == "__main__":
    unittest.main()
