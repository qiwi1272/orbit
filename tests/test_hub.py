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


PROFILE = {"name": "dev", "url": "http://127.0.0.1:14780", "ssh_host": "user@dev",
           "notes": "Shared workers"}
HEALTH = {"version": "0.15.0", "bind_mode": "loopback", "auth_required": True,
          "active_sessions": 16, "uptime_seconds": 90, "harnesses": {"codex": "/bin/codex", "agy": None}}
PRIVATE = "fictional-sensitive-value"
HEX = "aB12" * 16
EMPTY = {"schema": 1, "execution_enabled": False, "sources": {}}
QUEUE = {"schema": 1, "kind": "operator_queue", "items": [
    {"id": "A1", "title": "Review <draft>", "status": "READY_FOR_YOU",
     "note": "Check the changes", "owner": "Editor"},
    {"id": "A2", "title": "Build", "status": "IN_PROGRESS", "summary": "Running", "source": "CI"},
    {"id": "A3", "title": "Approval", "status": "WAITING_EXTERNAL"},
    {"id": "A4", "title": "Release", "status": "HOLD"},
    {"id": "A5", "title": "Archive", "status": "DONE"},
]}
TELEMETRY = {"schema": 1, "kind": "telemetry", "title": "Daily budget", "metrics": [
    {"label": "Used", "value": 0, "limit": 100, "unit": "credits", "status": "OK"},
    {"label": "Retries", "value": 3, "limit": 0, "tone": "warning"},
]}
NODE = shutil.which("node")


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
                         "lan_viewer", "settings", "git_remotes", "files", "cloud_batch"],
        })
        caps["features"].clear()
        self.assertTrue(hub.build_capabilities(**args)["features"])
        shared = {"codex": {"running": True, "token": PRIVATE}}
        custom = hub.build_capabilities(**args, features=(), shared_servers=shared)
        self.assertEqual(custom["features"], [])
        self.assertTrue(custom["shared_servers"]["codex"]["running"])
        self.assert_redacted(custom)
        self.assertEqual(shared["codex"]["token"], PRIVATE)


class SnapshotPublisherTests(TempCase):
    def publish(self, name, data=b"", *options):
        return subprocess.run(
            [sys.executable, "-I", "-B", hub.__file__, "--publish-snapshot",
             self.root / "sources", name, *options],
            cwd=self.root, input=data, capture_output=True, timeout=5,
        )

    def test_cli_publishes_from_stdin_and_file_without_serving(self):
        target = self.root / "sources" / "budget.json"
        payload = {"title": "Crédits", "api_key": PRIVATE, "summary": "id " + "ghp_" + "x" * 12}
        source = self.root / "input.json"
        source.write_text(json.dumps(TELEMETRY), encoding="utf-8")
        for data, options, expected in (
            (json.dumps(payload).encode(), (), {"schema": 1, "title": "Crédits",
                                               "api_key": "[redacted]", "summary": "id [redacted]"}),
            (b"invalid", ("--input", source), TELEMETRY),
        ):
            with self.subTest(options=options):
                result = self.publish("budget", data, *options)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, b"")
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
                self.assertEqual(json.loads(target.read_bytes()), expected)
                receipt = {"ok": True, "name": "budget", "path": str(target), "bytes": target.stat().st_size}
                self.assertEqual(result.stdout, (json.dumps(receipt, separators=(",", ":")) + "\n").encode())
                self.assertEqual(list(target.parent.iterdir()), [target])

    def test_cli_rejects_invalid_inputs_without_echoing_data_or_replacing_file(self):
        target = hub.write_snapshot_atomic(self.root / "sources", "budget", TELEMETRY)
        oversized = b"{}" + b" " * hub.MAX_RESPONSE_BYTES
        source = self.root / "oversized.json"
        source.write_bytes(oversized)
        for name, data, options in (
            ("budget", b"[]", ()), ("budget", b'{"schema":2}', ()),
            ("budget", PRIVATE.encode(), ()), ("budget", b"\xff", ()),
            ("../invalid", b"{}", ()), ("budget", oversized, ()),
            ("budget", b"", ("--input", source)),
        ):
            with self.subTest(name=name, size=len(data), options=options):
                result = self.publish(name, data, *options)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")
                self.assertNotIn(PRIVATE.encode(), result.stderr)
                self.assertNotIn(b"Traceback", result.stderr)
                self.assertEqual(json.loads(target.read_bytes()), TELEMETRY)

    def test_private_redacted_snapshot_round_trip(self):
        directory = self.root / "new" / "sources"
        data = {"state": "up", "rows": ({"token": PRIVATE, "detail": "hash " + HEX},)}
        stem = "Q._-" + "x" * 60
        path = hub.write_snapshot_atomic(str(directory), stem, data)
        self.assertEqual(path, directory / (stem + ".json"))
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        expected = {"schema": 1, "state": "up",
                    "rows": [{"token": "[redacted]", "detail": "hash [redacted]"}]}
        self.assertEqual(json.loads(path.read_bytes()), expected)
        self.assertEqual(hub.load_snapshot_dir(directory), {**EMPTY, "sources": {stem: expected}})
        self.assertNotIn("schema", data)
        self.assertEqual(data["rows"][0]["token"], PRIVATE)

    def test_replacement_is_synced_and_atomic_for_readers(self):
        path = hub.write_snapshot_atomic(self.root, "queue", QUEUE)
        replace = os.replace
        fsync = os.fsync

        def check_sync(fd):
            self.assertEqual(stat.S_IMODE(os.fstat(fd).st_mode), 0o600)
            self.assertGreater(os.fstat(fd).st_size, 0)
            fsync(fd)

        def check_replace(src, dst, *, src_dir_fd, dst_dir_fd):
            sync.assert_called_once()
            self.assertTrue(os.path.samestat(os.fstat(src_dir_fd), self.root.stat()))
            self.assertEqual(src_dir_fd, dst_dir_fd)
            self.assertEqual(dst, path.name)
            self.assertEqual(json.loads((self.root / src).read_bytes()), TELEMETRY)
            self.assertEqual(hub.load_snapshot_dir(self.root)["sources"], {"queue": QUEUE})
            replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        with patch.object(os, "fsync", side_effect=check_sync) as sync, \
                patch.object(os, "replace", side_effect=check_replace) as swap, \
                patch.object(os, "fchmod", wraps=os.fchmod) as chmod:
            self.assertEqual(hub.write_snapshot_atomic(self.root, "queue", TELEMETRY), path)
        swap.assert_called_once()
        chmod.assert_called_once_with(sync.call_args.args[0], 0o600)
        self.assertEqual(json.loads(path.read_bytes()), TELEMETRY)
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_failed_publication_preserves_previous_snapshot_and_cleans_up(self):
        path = hub.write_snapshot_atomic(self.root, "queue", QUEUE)
        for operation in ("fchmod", "fsync", "replace"):
            with self.subTest(operation=operation), patch.object(os, operation, side_effect=OSError):
                with self.assertRaises(OSError):
                    hub.write_snapshot_atomic(self.root, "queue", TELEMETRY)
                self.assertEqual(json.loads(path.read_bytes()), QUEUE)
                self.assertEqual(list(self.root.iterdir()), [path])

    def test_size_limit_is_in_bytes_after_redaction(self):
        payload = {"title": "", "password": "x" * hub.MAX_RESPONSE_BYTES}
        path = hub.write_snapshot_atomic(self.root, "1", payload)
        remaining = hub.MAX_RESPONSE_BYTES - path.stat().st_size
        payload["title"] = "é" * (remaining // 2) + "!" * (remaining % 2)
        hub.write_snapshot_atomic(self.root, "1", payload)
        original = path.read_bytes()
        self.assertEqual(len(original), hub.MAX_RESPONSE_BYTES)
        self.assertEqual(hub.load_snapshot_dir(self.root)["sources"]["1"]["title"], payload["title"])
        payload["title"] += "!"
        with self.assertRaisesRegex(ValueError, "size"):
            hub.write_snapshot_atomic(self.root, "1", payload)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_invalid_stems_and_payloads(self):
        directory = self.root / "snapshots"
        for name in ("", ".", "..", ".a", "-b", "_c", "a/b", "../x", "a\\b", "a b", "é",
                     "a\n", "x" * 65, None):
            with self.subTest(name=name), self.assertRaises(ValueError):
                hub.write_snapshot_atomic(directory, name, QUEUE)
        for payload in (None, [], {"schema": True}, {"schema": "1"}, {"schema": 2}, {"x": float("nan")}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                hub.write_snapshot_atomic(directory, "valid", payload)
        self.assertFalse(directory.exists())

    def test_unsafe_directories_and_targets(self):
        directory = self.root / "sources"
        directory.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(directory, target_is_directory=True)
        outside = self.root / "outside"
        outside.write_text("unchanged")
        (directory / "link.json").symlink_to(outside)
        (directory / "dangling.json").symlink_to(self.root / "missing")
        (directory / "nested.json").mkdir()
        os.mkfifo(directory / "pipe.json")
        for parent, stem in ((alias, "test"), (alias / "child", "test"), (directory, "link"),
                             (directory, "dangling"), (directory, "nested"), (directory, "pipe")):
            with self.subTest(parent=parent, stem=stem), self.assertRaises(PermissionError):
                hub.write_snapshot_atomic(parent, stem, QUEUE)
        self.assertFalse((directory / "child").exists())
        self.assertTrue((directory / "link.json").is_symlink())
        self.assertTrue((directory / "dangling.json").is_symlink())
        self.assertEqual(outside.read_text(), "unchanged")
        directory.chmod(0o770)
        with self.assertRaises(PermissionError):
            hub.write_snapshot_atomic(directory, "test", QUEUE)
        self.assertFalse((directory / "test.json").exists())
        directory.chmod(0o755)
        hub.write_snapshot_atomic(directory, "test", QUEUE)
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o755)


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
                    "http://localhost/?token=" + PRIVATE, None):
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
        profiles = [{"name": f"p{i}", "url": f"http://localhost:{4780 + i}"} for i in range(8)]
        started = threading.Barrier(8, timeout=5)

        def fetch(url, timeout):
            self.assertEqual(timeout, 2)
            started.wait()
            if url == "http://localhost:4781/api/health":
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

    def test_lan_viewer_and_snapshot_merge(self):
        base = "http://localhost:8080"
        body = {"schema": 2, "execution_enabled": True, "hosts": [{"name": "host"}],
                "venues": [{"name": "venue"}], "sources": {
                    "remote": {"state": "ready", "cookie": PRIVATE, "details": HEX},
                    "local": {"status": "old"},
                }}
        fetch = Mock(return_value=body)
        opts = {"lan_viewer_url": base, "lan_fetcher": fetch, "timeout": 2.5}
        (self.root / "local.json").write_text('{"status":"ok"}')
        local = {"local": {"status": "ok"}}
        expected = {**EMPTY, "hosts": body["hosts"], "venues": body["venues"],
                    "reachable": True, "error": None, "sources": {
                        **local, "remote": {"state": "ready", "cookie": "[redacted]", "details": "[redacted]"},
                    }}
        merged = hub.aggregate_fleet([], snapshot_dir=self.root, **opts)
        self.assertEqual(merged["lan_status"], expected)
        fetch.assert_called_once_with(base + "/status.json", 2.5)
        self.assertEqual(body["sources"]["local"]["status"], "old")
        viewer = hub.aggregate_fleet([], **opts)
        self.assertEqual(viewer["lan_status"], hub.orbit_lan_viewer.redact_value(body))
        fetch.return_value = 200, json.dumps(body)
        self.assertEqual(hub.aggregate_fleet([], **opts)["lan_status"], viewer["lan_status"])
        self.assertEqual(hub.aggregate_fleet([], snapshot_dir=self.root, **opts)["lan_status"], expected)
        fetch.return_value = {"sources": [{"name": "remote", **QUEUE}, {"name": "local"}, None]}
        merged = hub.aggregate_fleet([], snapshot_dir=self.root, **opts)
        self.assertEqual(merged["lan_status"]["sources"], {**local, "remote": {"name": "remote", **QUEUE}})
        fetch.side_effect = OSError(PRIVATE)
        failed = hub.aggregate_fleet([], **opts)
        self.assertFalse(failed["lan_status"]["reachable"])
        self.assert_redacted(failed)
        offline = hub.aggregate_fleet([], snapshot_dir=self.root, **opts)
        self.assertEqual(offline["lan_status"], {**failed["lan_status"], **EMPTY, "sources": local})

    def test_empty_snapshot_directory_keeps_viewer_sources_in_direct_fleet_poll(self):
        body = {"sources": {"remote": TELEMETRY}, "venues": {"desk": "ok"}}
        with patch.object(hub.orbit_lan_viewer, "_http_get", return_value=(200, json.dumps(body))):
            fleet = hub.aggregate_fleet([], lan_viewer_url="http://localhost:8080", snapshot_dir=self.root)
        status = fleet["lan_status"]
        self.assertTrue(status["reachable"])
        self.assertEqual(status["sources"], body["sources"])
        self.assertEqual(status["venues"], [{"name": "desk", "state": "ok", "details": {}}])


class DashboardTests(unittest.TestCase):
    def test_queue_filters_and_telemetry_rendering(self):
        if not NODE:
            self.skipTest("Node.js is unavailable")
        fixtures = (hub._HUB_HTML, QUEUE, TELEMETRY)
        script = "const [html, queue, budget] = " + json.dumps(fixtures) + ";\n" + """
            const assert = require("node:assert/strict");
            function element(tag) {
              return {
                tag, children: [], dataset: {}, textContent: "",
                append(...items) { this.children.push(...items); },
                replaceChildren() { this.children = []; },
                get childElementCount() { return this.children.length; },
                setAttribute(key, value) { this[key] = value; },
                addEventListener(key, callback) { this[key] = callback; }
              };
            }
            const elements = new Map();
            const document = {
              createElement: element,
              getElementById(id) {
                assert.ok(html.includes('id="' + id + '"'), id);
                if (!elements.has(id)) elements.set(id, element("div"));
                return elements.get(id);
              }
            };
            const fetch = () => new Promise(() => {});
            const setInterval = () => {};
        """ + hub._HUB_JS + """
            const all = el => [el, ...el.children.flatMap(all)];
            const text = id => all(byId(id)).map(el => el.textContent).join("");
            const visible = () => byId("queue-items").children.filter(row => !row.hidden)
              .map(row => row.children[0].children[0].textContent);
            const filters = byId("queue-filters").children;
            assert.deepEqual(filters.map(el => el.textContent), ["All", "Ready", "In progress", "Waiting", "Done"]);
            showStatus({schema: 1, sources: {actions: queue, budget, legacy: {state: "up", updated_at: 123}}});
            assert.equal(byId("queue").hidden, false);
            assert.equal(byId("telemetry").hidden, false);
            assert.equal(byId("count").textContent, 3);
            assert.ok(text("sources").includes("legacyupUpdated 123"));
            assert.equal(filters[0]["aria-pressed"], "true");
            assert.deepEqual(visible(), queue.items.map(item => item.title));
            for (const label of ["A1", "Editor", "Check the changes", "Running", "CI", "On hold"])
              assert.ok(text("queue-items").includes(label), label);
            assert.ok(text("metrics").includes("Daily budgetUsedOK0 / 100 credits"));
            assert.ok(text("metrics").includes("Retrieswarning3 / 0"));
            const badges = all(byId("metrics")).filter(el => el.className?.startsWith("badge"));
            assert.deepEqual(badges.map(el => el.className), ["badge online", "badge waiting"]);
            for (const [index, titles] of [[1, ["Review <draft>"]], [2, ["Build"]], [4, ["Archive"]],
                                            [3, ["Approval", "Release"]]]) {
              filters[index].click();
              assert.deepEqual(visible(), titles);
              assert.equal(filters[index]["aria-pressed"], "true");
              assert.equal(filters[0]["aria-pressed"], "false");
            }

            // Refresh via a LAN viewer, keeping the filter and replacing old rows.
            const metric = {label: "Quota", value: 2, tone: "arbitrary class", status: "<img>"};
            showStatus({hosts: [{name: "dev", state: "ok"}], venues: [
              {name: "jobs", state: "unknown", details: {...queue, items: [null, {}, queue.items[0]]}},
              {name: "usage", state: "ok", details: {...budget, metrics: [null, {}, metric]}}
            ]});
            assert.deepEqual(visible(), []);
            assert.equal(byId("queue-empty").hidden, false);
            filters[0].click();
            assert.deepEqual(visible(), ["Review <draft>"]);
            assert.ok(text("metrics").includes("Quota<img>2"));
            assert.ok(!all(byId("metrics")).some(el => el.tag === "img" || el.className?.includes("arbitrary")));
            assert.ok(text("sources").includes("devokjobsAction queueusageok"));

            // Local snapshots still drive the dashboard during a viewer outage.
            const usage = {...budget, summary: "Safe <b>summary</b>", updated_utc: "2026-01-01T00:00Z",
              metrics: [{...budget.metrics[0], note: "Spend <img>"},
                        {...budget.metrics[1], detail: "Retry <script>"}]};
            showStatus({schema: 1, reachable: false, hosts: [], venues: [], sources: {actions: queue, usage}});
            assert.equal(byId("count").textContent, 2);
            assert.ok(text("sources").includes("actionsAction queueusageTelemetry"));
            assert.ok(text("sources").includes("LAN viewer offline"));
            assert.equal(byId("queue").hidden, false);
            assert.deepEqual(visible(), queue.items.map(item => item.title));
            assert.equal(byId("telemetry").hidden, false);
            for (const value of [usage.summary, "Updated " + usage.updated_utc, "Spend <img>", "Retry <script>"])
              assert.ok(text("metrics").includes(value), value);
            assert.ok(!all(byId("metrics")).some(el => ["img", "script", "b"].includes(el.tag)));
            showStatus({reachable: true, sources: {usage: {...usage, updated_at: 0}},
                        hosts: [{name: "dev", state: "up"}], venues: [{name: "desk", state: "ok"}]});
            assert.equal(byId("count").textContent, 3);
            assert.ok(!text("sources").includes("offline"));
            assert.ok(text("metrics").includes("Updated 0"));
            assert.ok(!text("metrics").includes(usage.updated_utc));
            assert.equal(byId("queue").hidden, true);
            showStatus({reachable: false, sources: {}});
            assert.equal(byId("count").textContent, "—");
            assert.equal(byId("telemetry").hidden, true);

            for (const status of [null, {sources: {legacy: {state: "up"}}},
                                  {schema: 2, sources: {jobs: queue, usage: budget}},
                                  {sources: {jobs: {...queue, schema: 2}, usage: {...budget, metrics: {}}}}]) {
              showStatus(status);
              assert.equal(byId("queue").hidden, true);
              assert.equal(byId("telemetry").hidden, true);
              assert.equal(text("queue-items") + text("metrics"), "");
            }
        """
        result = subprocess.run([NODE, "--input-type=commonjs"], input=script,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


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
                                r"document\s*\.\s*write(?:ln)?|createContextualFragment|"
                                r"@import|(?:https?|wss?)://|//[a-z0-9_.\[-]")
        self.assertNotRegex(hub._HUB_HTML, r"(?i)\son\w+\s*=")

    def test_embedded_assets_and_get_only(self):
        self.start()
        html = self.request("/")
        css = self.request("/hub.css")
        js = self.request("/hub.js")
        self.assertIn('href="/hub.css"', html)
        self.assertIn('src="/hub.js"', html)
        self.assertIn("<h2>Action queue</h2>", html)
        self.assertIn("<h2>Telemetry</h2>", html)
        self.assertIn("color-scheme: dark", css)
        for text in ("/fleet.json", "/status.json", "?refresh=1", "createElement",
                     "textContent", "setInterval", "10000", "operator_queue", "telemetry",
                     "READY_FOR_YOU", "IN_PROGRESS", "WAITING_EXTERNAL", "HOLD", "DONE"):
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

    def test_dashboard_sources_round_trip_alongside_legacy_snapshots(self):
        snapshots = self.root / "snapshots"
        hub.write_snapshot_atomic(snapshots, "actions", dict(QUEUE, password=PRIVATE))
        hub.write_snapshot_atomic(snapshots, "budget", TELEMETRY)
        (snapshots / "legacy.json").write_text('{"state":"ok","updated_at":123}')
        self.start(snapshot_dir=snapshots, cache_ttl=60)
        expected = {**EMPTY, "sources": {
            "actions": dict(QUEUE, password="[redacted]"), "budget": TELEMETRY,
            "legacy": {"state": "ok", "updated_at": 123},
        }}
        self.assertEqual(self.request("/status.json"), expected)
        self.assertEqual(self.request("/fleet.json")["lan_status"], expected)
        hub.write_snapshot_atomic(snapshots, "actions", dict(QUEUE, items=[]))
        self.assertEqual(self.request("/status.json")["sources"]["actions"]["items"], [])
        self.assertEqual(self.request("/fleet.json")["lan_status"], expected)
        self.assertEqual(self.request("/fleet.json?refresh=1")["lan_status"], self.request("/status.json"))
        self.request("/status.json", method="POST", expected=405)

    def test_viewer_keeps_dashboard_sources_in_venue_details(self):
        upstream, url = self.upstream()
        upstream.replies["/status.json"] = (200, json.dumps({
            **EMPTY, "sources": {"actions": QUEUE, "budget": dict(TELEMETRY, cookie=PRIVATE)},
        }).encode())
        self.start(lan_viewer_url=url)
        status = self.request("/status.json")
        self.assertNotIn("sources", status)
        self.assertEqual({v["name"]: v["details"] for v in status["venues"]}, {
            "actions": QUEUE, "budget": dict(TELEMETRY, cookie="[redacted]"),
        })
        self.assertEqual(self.request("/fleet.json")["lan_status"], status)
        self.assert_redacted(status)

    def test_merged_status_and_fleet_keep_local_sources_when_viewer_fails(self):
        upstream, url = self.upstream()
        snapshots = self.root / "snapshots"
        hub.write_snapshot_atomic(snapshots, "budget", TELEMETRY)
        body = {"schema": 1, "execution_enabled": True,
                "hosts": {"dev": "up"}, "venues": {"desk": "ready"},
                "sources": {"actions": dict(QUEUE, api_key=PRIVATE),
                            "budget": {"name": "stale", "state": "old"}}}
        upstream.replies["/status.json"] = (200, json.dumps(body).encode())
        self.start(lan_viewer_url=url, snapshot_dir=snapshots, cache_ttl=60)
        status = self.request("/status.json")
        self.assertEqual(status["schema"], 1)
        self.assertIs(status["execution_enabled"], False)
        self.assertTrue(status["reachable"])
        self.assertIsNone(status["error"])
        self.assertEqual(status["hosts"], [{"name": "dev", "state": "up", "updated_at": None, "details": {}}])
        self.assertEqual(status["venues"], [{"name": "desk", "state": "ready", "details": {}}])
        self.assertEqual(status["sources"], {"actions": dict(QUEUE, api_key="[redacted]"), "budget": TELEMETRY})
        self.assertEqual(self.request("/fleet.json")["lan_status"], status)
        self.assertEqual(len(upstream.requests), 1)

        upstream.replies["/status.json"] = (503, PRIVATE.encode())
        offline = self.request("/fleet.json?refresh=1")["lan_status"]
        self.assertFalse(offline["reachable"])
        self.assertTrue(offline["error"])
        self.assertEqual(offline["hosts"], [])
        self.assertEqual(offline["venues"], [])
        self.assertEqual(offline["sources"], {"budget": TELEMETRY})
        self.assert_redacted(offline)
        hub.write_snapshot_atomic(snapshots, "actions", QUEUE)
        fresh = self.request("/status.json")
        self.assertEqual(fresh, {**offline, "sources": {"budget": TELEMETRY, "actions": QUEUE}})
        self.assertEqual(len(upstream.requests), 2)

        upstream.replies["/status.json"] = (200, json.dumps(body).encode())
        recovered = self.request("/fleet.json?refresh=1")["lan_status"]
        self.assertTrue(recovered["reachable"])
        self.assertEqual(recovered["sources"], fresh["sources"])
        self.assertEqual(self.request("/status.json"), recovered)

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
        for option in ("--host", "--port", "--remotes", "--lan-viewer-url", "--snapshot-dir",
                       "--cache-ttl", "--publish-snapshot DIR NAME", "--input FILE"):
            self.assertIn(option, proc.stdout)


if __name__ == "__main__":
    unittest.main()
