"""Offline fleet and standalone hub tests using only temporary files and loopback."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import orbit_hub as hub


PROFILE = {"name": "dev", "url": "http://127.0.0.1:14780", "ssh_host": "user@192.168.1.20",
           "notes": "Shared workers"}
HEALTH = {"version": "0.15.0", "bind_mode": "loopback", "auth_required": True,
          "active_sessions": 16, "uptime_seconds": 90, "harnesses": {"codex": "/bin/codex", "agy": None}}
PRIVATE = "fictional-sensitive-value"
HEX = "aB12" * 16
EMPTY = {"schema": 1, "execution_enabled": False, "sources": {}}


class TempCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def assert_redacted(self, data):
        encoded = json.dumps(data)
        self.assertNotIn(PRIVATE, encoded)
        self.assertNotIn(HEX, encoded)


class IdentityTests(TempCase):
    def test_first_start_persists_private_id(self):
        path = self.root / "orbit" / "daemon-id"
        with patch.object(hub, "DEFAULT_DAEMON_ID_PATH", path):
            daemon_id = hub.load_daemon_id()
        self.assertRegex(daemon_id, r"^[a-f0-9]{32}$")
        self.assertEqual(path.read_text().strip(), daemon_id)
        self.assertEqual(hub.load_daemon_id(str(path)), daemon_id)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)

    def test_concurrent_creators_observe_same_id(self):
        path = self.root / "private" / "id"
        start = threading.Barrier(8, timeout=5)

        def create(_):
            start.wait()
            return hub.load_daemon_id(path)

        with ThreadPoolExecutor(max_workers=8) as pool:
            ids = list(pool.map(create, range(8)))
        self.assertEqual(set(ids), {hub.load_daemon_id(path)})
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_rejects_symlinks_permissions_and_nonregular_files(self):
        path = self.root / "id"
        hub.load_daemon_id(path)
        link = self.root / "link"
        link.symlink_to(path)
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        pipe = self.root / "pipe"
        os.mkfifo(pipe, 0o600)
        path.chmod(0o640)
        for unsafe in (link, alias / "id2", alias / "sub" / "id", pipe, path):
            with self.subTest(path=unsafe), self.assertRaises(PermissionError):
                hub.load_daemon_id(unsafe)
        self.assertFalse((self.root / "sub").exists())
        self.root.chmod(0o755)
        with self.assertRaises(PermissionError):
            hub.load_daemon_id(self.root / "id2")
        self.assertFalse((self.root / "id2").exists())

    def test_invalid_identity_is_not_replaced(self):
        path = self.root / "id"
        for value in ("", "A" * 32, "a" * 31, HEX, PRIVATE):
            path.write_text(value)
            path.chmod(0o600)
            with self.assertRaises(ValueError) as caught:
                hub.load_daemon_id(path)
            self.assertNotIn(PRIVATE, str(caught.exception))
            self.assertEqual(path.read_text(), value)

    def test_capabilities_defaults_and_overrides(self):
        args = dict(daemon_id="a" * 32, role="observer", **HEALTH)
        args.pop("uptime_seconds")
        caps = hub.build_capabilities(**args)
        self.assertEqual(caps, {
            **args, "schema": 1, "bundle_schema": 1, "modes": ["pty", "structured"],
            "shared_servers": None,
            "features": ["capabilities", "shared_servers", "fleet", "portable", "remotes",
                         "search", "log", "timeline", "doctor", "batch", "worktrees", "forgejo",
                         "lan_viewer"],
        })
        caps["features"].clear()
        self.assertTrue(hub.build_capabilities(**args)["features"])
        shared = {"codex": {"running": True, "token": PRIVATE}}
        custom = hub.build_capabilities(**args, features=(), shared_servers=shared)
        self.assertEqual(custom["features"], [])
        self.assertTrue(custom["shared_servers"]["codex"]["running"])
        self.assert_redacted(custom)
        self.assertEqual(shared["codex"]["token"], PRIVATE)


class FleetTests(TempCase):
    def test_probe_and_older_daemon(self):
        fetch = Mock(return_value=(200, json.dumps(HEALTH)))
        row = hub.probe_daemon(dict(PROFILE, url=PROFILE["url"] + "/"), timeout=1.5, fetcher=fetch)
        fetch.assert_called_once_with(PROFILE["url"] + "/api/health", 1.5)
        self.assertEqual(row, {**PROFILE, **HEALTH, "reachable": True, "daemon_id": None, "error": None})

    def test_probe_redaction_and_field_selection(self):
        data = dict(HEALTH, daemon_id="b" * 32, token=PRIVATE, extra=PRIVATE,
                    harnesses={"codex": "/bin/" + HEX, "api_secret": PRIVATE})
        row = hub.probe_daemon(PROFILE, fetcher=lambda *_: (200, json.dumps(data)))
        self.assertTrue(row["reachable"])
        self.assertEqual(row["daemon_id"], "b" * 32)
        self.assertEqual(row["harnesses"], {"codex": "/bin/[redacted]", "api_secret": "[redacted]"})
        self.assert_redacted(row)

    def test_invalid_origins_never_fetched_or_echoed(self):
        fetch = Mock()
        for url in ("http://8.8.8.8", "http://172.32.0.1", "http://example.org", "file:///tmp",
                    "http://localhost/" + HEX, "http://user:" + PRIVATE + "@localhost",
                    "http://192.168.1.20/?token=" + PRIVATE, None):
            with self.subTest(url=url):
                row = hub.probe_daemon(dict(PROFILE, url=url), fetcher=fetch)
                self.assertFalse(row["reachable"])
                self.assertTrue(row["error"])
                self.assertFalse(row["url"])
                self.assert_redacted(row)
        fetch.assert_not_called()

    def test_invalid_metadata_and_viewer_credentials_are_not_echoed(self):
        fetch = Mock()
        row = hub.probe_daemon(dict(PROFILE, name="Bearer " + PRIVATE), fetcher=fetch)
        self.assertFalse(row["reachable"])
        self.assert_redacted(row)
        fleet = hub.aggregate_fleet(
            [], local_health=dict(HEALTH, url="http://user:" + PRIVATE + "@localhost"),
            lan_viewer_url="http://localhost/token=" + PRIVATE, lan_fetcher=fetch,
        )
        self.assertFalse(fleet["lan_status"]["reachable"])
        self.assert_redacted(fleet)
        fetch.assert_not_called()

    def test_offline_invalid_and_oversized_health(self):
        for fetch in (Mock(side_effect=TimeoutError(PRIVATE)), Mock(side_effect=OSError(PRIVATE)),
                      Mock(return_value=(503, PRIVATE)), Mock(return_value=(302, PRIVATE)),
                      Mock(return_value=(200, "[" + PRIVATE)), Mock(return_value=(200, "[]")),
                      Mock(return_value=(200, '{"version":NaN}')),
                      Mock(return_value=(200, "{}" + " " * hub.MAX_RESPONSE_BYTES))):
            row = hub.probe_daemon(PROFILE, fetcher=fetch)
            self.assertFalse(row["reachable"])
            self.assertTrue(row["error"])
            self.assertEqual(row["active_sessions"], 0)
            self.assertEqual(row["harnesses"], {})
            self.assert_redacted(row)

    def test_snapshot_directory_filters_and_redacts(self):
        root = self.root
        self.assertEqual(hub.load_snapshot_dir(root / "missing"), EMPTY)
        (root / "edge.json").write_text(json.dumps(
            {"state": "ok", "details": [{"private_key": PRIVATE, "hash": "0x" + HEX}]}))
        (root / "exact.json").write_bytes(b"{}" + b" " * (hub.MAX_RESPONSE_BYTES - 2))
        (root / "large.json").write_bytes(b"{}" + b" " * (hub.MAX_RESPONSE_BYTES - 1))
        (root / "broken.json").write_bytes(b"\xff")
        (root / "invalid.json").write_text("{")
        (root / "list.json").write_text("[]")
        (root / "ignored.txt").write_text("{}")
        (root / "dir.json").mkdir()
        (root / "link.json").symlink_to(root / "edge.json")
        os.mkfifo(root / "pipe.json")
        alias = root / "alias"
        alias.symlink_to(root, target_is_directory=True)
        self.assertEqual(hub.load_snapshot_dir(alias), EMPTY)
        status = hub.load_snapshot_dir(str(root))
        self.assertEqual(status, {**EMPTY, "sources": {
            "edge": {"state": "ok", "details": [{"private_key": "[redacted]", "hash": "[redacted]"}]},
            "exact": {},
        }})
        self.assert_redacted(status)

    def test_parallel_poll_preserves_order_and_totals(self):
        profiles = [{"name": f"p{i}", "url": f"http://192.168.1.20:{4780 + i}"} for i in range(8)]
        started = threading.Barrier(8, timeout=5)

        def fetch(url, timeout):
            self.assertEqual(timeout, 2)
            started.wait()
            if url == "http://192.168.1.20:4781/api/health":
                raise TimeoutError(PRIVATE)
            return 200, json.dumps(dict(HEALTH, active_sessions=2))

        result = hub.aggregate_fleet(profiles, fetcher=fetch, timeout=2, local_health=HEALTH)
        self.assertEqual(result["schema"], 1)
        self.assertIsInstance(result["generated_at"], int)
        self.assertEqual([row["name"] for row in result["daemons"]], ["local"] + [
            profile["name"] for profile in profiles])
        self.assertTrue(result["daemons"][0]["reachable"])
        self.assertFalse(result["daemons"][2]["reachable"])
        self.assertEqual(result["totals"], {"daemons_total": 9, "daemons_online": 8, "active_sessions": 30})
        self.assertIsNone(result["lan_status"])
        self.assert_redacted(result)

    def test_lan_viewer_and_snapshot_precedence(self):
        base = "http://192.168.1.20:8080"
        body = {"sources": {"host": {"state": "ready", "cookie": PRIVATE, "details": HEX}}}
        fetch = Mock(return_value=body)
        opts = {"lan_viewer_url": base, "lan_fetcher": fetch, "timeout": 2.5}
        (self.root / "local.json").write_text('{"status":"ok"}')
        local = hub.aggregate_fleet([], snapshot_dir=self.root, **opts)
        self.assertEqual(local["lan_status"]["sources"], {"local": {"status": "ok"}})
        fetch.assert_not_called()
        viewer = hub.aggregate_fleet([], **opts)
        fetch.assert_called_once_with(base + "/status.json", 2.5)
        self.assertEqual(viewer["lan_status"]["sources"]["host"]["state"], "ready")
        self.assert_redacted(viewer)
        fetch.return_value = 200, json.dumps(body)
        self.assertEqual(hub.aggregate_fleet([], **opts)["lan_status"], viewer["lan_status"])
        fetch.side_effect = OSError(PRIVATE)
        failed = hub.aggregate_fleet([], **opts)
        self.assertFalse(failed["lan_status"]["reachable"])
        self.assert_redacted(failed)


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests.append((self.path, self.headers))
        status, body = self.server.replies[self.path]
        self.send_response(status)
        if status == 302:
            self.send_header("Location", "/redirect")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ServerTests(TempCase):
    def serve(self, server):
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server

    def upstream(self):
        server = self.serve(ThreadingHTTPServer(("127.0.0.1", 0), Upstream))
        server.requests = []
        server.replies = {
            "/api/health": (200, json.dumps(HEALTH).encode()),
            "/status.json": (200, json.dumps({"sources": {
                "dev": {"state": "up", "token": PRIVATE, "id": HEX}}}).encode()),
            "/redirect": (200, b"{}"),
        }
        return server, f"http://127.0.0.1:{server.server_port}"

    def start(self, **options):
        self.remotes = self.root / "remotes.json"
        self.server = self.serve(hub.create_hub_server(port=0, remotes_path=self.remotes, **options))
        self.assertIsInstance(self.server, ThreadingHTTPServer)

    def request(self, path, method="GET", expected=200):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            conn.request(method, path)
            response = conn.getresponse()
            body = response.read().decode("utf-8")
            self.assertEqual(response.status, expected)
            self.assertEqual(response.getheader("Content-Security-Policy"), "default-src 'self'")
            self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
            self.assertEqual(response.getheader("X-Frame-Options"), "DENY")
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            if expected == 405:
                self.assertEqual(response.getheader("Allow"), "GET")
            if body and response.headers.get_content_type() == "application/json":
                return json.loads(body)
            return body
        finally:
            conn.close()

    def test_static_asset_safety(self):
        for asset in (hub._HUB_HTML, hub._HUB_CSS, hub._HUB_JS):
            self.assertNotRegex(asset, r"(?i)innerHTML|outerHTML|insertAdjacentHTML|"
                                r"document\s*\.\s*write|@import|(?:https?|wss?)://|//[a-z0-9_.\[-]")

    def test_embedded_assets_and_get_only(self):
        self.start()
        html = self.request("/")
        css = self.request("/hub.css")
        js = self.request("/hub.js")
        self.assertIn('href="/hub.css"', html)
        self.assertIn('src="/hub.js"', html)
        self.assertIn("color-scheme: dark", css)
        for text in ("/fleet.json", "/status.json", "?refresh=1", "createElement",
                     "textContent", "setInterval", "10000"):
            self.assertIn(text, js)
        self.assertEqual((html, css, js), (hub._HUB_HTML, hub._HUB_CSS, hub._HUB_JS))
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD", "TRACE", "OTHER"):
            with self.subTest(method=method):
                self.request("/fleet.json", method=method, expected=405)
        self.request("/remotes.json", expected=404)
        self.request("/api/health", expected=404)

    def test_healthz_and_empty_defaults(self):
        self.start()
        health = self.request("/healthz")
        self.assertIsInstance(health.pop("uptime_seconds"), int)
        self.assertEqual(health, {"schema": 1, "service": "orbit-hub", "ok": True})
        self.assertEqual(self.request("/status.json"), EMPTY)
        fleet = self.request("/fleet.json")
        self.assertEqual(fleet["daemons"], [])
        self.assertIsNone(fleet["lan_status"])

    def test_snapshot_status_is_independent_of_remotes(self):
        snapshots = self.root / "snapshots"
        snapshots.mkdir()
        (snapshots / "dev.json").write_text(json.dumps({"state": "up", "password": PRIVATE}))
        self.start(snapshot_dir=snapshots)
        expected = {**EMPTY, "sources": {"dev": {"state": "up", "password": "[redacted]"}}}
        self.assertEqual(self.request("/status.json"), expected)
        self.assertEqual(self.request("/fleet.json")["lan_status"], expected)
        self.remotes.write_text(PRIVATE)
        self.remotes.chmod(0o600)
        self.assert_redacted(self.request("/fleet.json?refresh=1", expected=503))
        self.assertEqual(self.request("/status.json"), expected)

    def test_real_probe_no_redirect_no_proxy_and_size_limit(self):
        server, url = self.upstream()
        profile = dict(PROFILE, url=url)
        with patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:1", "no_proxy": ""}):
            self.assertTrue(hub.probe_daemon(profile)["reachable"])
        for reply in ((302, PRIVATE.encode()), (200, b"{}" + b" " * hub.MAX_RESPONSE_BYTES)):
            server.replies["/api/health"] = reply
            result = hub.probe_daemon(profile)
            self.assertFalse(result["reachable"])
            self.assert_redacted(result)
        self.assertEqual([path for path, _ in server.requests], ["/api/health"] * 3)
        for _, headers in server.requests:
            self.assertNotIn("Authorization", headers)
            self.assertNotIn("Cookie", headers)

    def test_cached_fleet_viewer_and_manual_refresh(self):
        upstream, url = self.upstream()
        self.start(lan_viewer_url=url, cache_ttl=60)
        hub.orbit_remotes.save_profiles([dict(PROFILE, url=url)], self.remotes)
        fleet = self.request("/fleet.json")
        self.assertEqual(fleet["totals"]["active_sessions"], 16)
        self.assertEqual(fleet["lan_status"]["venues"][0]["name"], "dev")
        self.assert_redacted(fleet)
        self.assertEqual(self.request("/status.json"), fleet["lan_status"])
        upstream.replies["/api/health"] = (200, b'{"active_sessions": 3}')
        self.assertEqual(self.request("/fleet.json?refresh=0"), fleet)
        self.assertEqual(len(upstream.requests), 2)
        fresh = self.request("/fleet.json?refresh=1")
        self.assertEqual(fresh["totals"]["active_sessions"], 3)
        self.assertEqual(self.request("/fleet.json"), fresh)
        self.assertEqual(len(upstream.requests), 4)

    def test_zero_ttl_reloads_profiles(self):
        self.start(cache_ttl=0)
        self.assertEqual(self.request("/fleet.json")["daemons"], [])
        hub.orbit_remotes.save_profiles([PROFILE], self.remotes)
        with patch.object(hub, "_http_get", return_value=(200, "{}")):
            self.assertEqual(self.request("/fleet.json")["daemons"][0]["name"], "dev")

    def test_four_module_isolated_cli(self):
        hub_root = Path(hub.__file__).resolve().parent
        shutil.copy(hub_root / "orbit_hub.py", self.root)
        lib = self.root / "orbit_lib"
        lib.mkdir()
        (lib / "__init__.py").write_bytes(b"")
        for name in ("orbit_forgejo", "orbit_remotes", "orbit_lan_viewer"):
            shutil.copy(hub_root / "orbit_lib" / f"{name}.py", lib)
        proc = subprocess.run([sys.executable, "-I", "-B", "orbit_hub.py", "--help"],
                              cwd=self.root, text=True, capture_output=True, timeout=10, check=True)
        for option in ("--host", "--port", "--remotes", "--lan-viewer-url", "--snapshot-dir", "--cache-ttl"):
            self.assertIn(option, proc.stdout)


if __name__ == "__main__":
    unittest.main()
