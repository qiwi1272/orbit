"""Offline checks for the read-only LAN viewer and its isolated fetch process."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from orbit_lib import orbit_lan_viewer as viewer


SCRIPT = str(Path(viewer.__file__).resolve())
PRIVATE = "fictional-sensitive-value"
HEX = "aB12" * 16
HIDDEN = "[redacted]"


class ViewerConfigTests(unittest.TestCase):
    def test_local_origins_and_subpaths(self):
        for url in ("http://192.168.1.20:8080", "http://127.0.0.1", "https://localhost:8443",
                    "http://[::1]:80", "https://172.16.0.1", "http://172.31.255.254",
                    "http://10.255.255.254/viewer"):
            with self.subTest(url=url):
                self.assertEqual(viewer.validate_viewer_url(url + "/"), url)

    def test_rejects_nonlocal_or_ambiguous_urls(self):
        for url in ("https://example.org", "http://8.8.8.8", "http://172.32.0.1",
                    "http://172.15.255.255", "http://169.254.169.254", "http://0.0.0.0",
                    "http://[fd00::1]", "http://localhost.example.org", "http://[::1]example.org",
                    "http://user@localhost", "https://user:" + PRIVATE + "@192.168.1.20",
                    "http://localhost?", "http://localhost/a?b=c", "http://localhost/#frag",
                    "http://localhost#", "http://localhost:65536", "http://localhost:0",
                    "file:///tmp/status.json", "ftp://localhost", "http://local\nhost"):
            with self.subTest(url=url), self.assertRaises(ValueError) as exc:
                viewer.validate_viewer_url(url)
            self.assertNotIn(PRIVATE, str(exc.exception))

    def test_auto_exclude_only_when_available_and_non_loopback(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(viewer.shutil, "which") as which:
            which.return_value = None
            self.assertEqual(viewer.load_config(), {
                "base_url": "http://127.0.0.1:8080", "use_mullvad_exclude": False,
            })
            which.return_value = "/bin/mullvad-exclude"
            os.environ["ORBIT_LAN_VIEWER_URL"] = "https://192.168.1.20/"
            self.assertEqual(viewer.load_config(), {
                "base_url": "https://192.168.1.20", "use_mullvad_exclude": True,
            })
            for host in ("127.0.0.1", "localhost", "[::1]"):
                os.environ["ORBIT_LAN_VIEWER_URL"] = "http://" + host
                self.assertFalse(viewer.load_config()["use_mullvad_exclude"])
            os.environ["ORBIT_LAN_VIEWER_URL"] = "http://example.org"
            with self.assertRaises(ValueError):
                viewer.load_config()

    def test_settings_url_and_exclude_preference(self):
        url = "https://192.168.1.20/viewer"
        settings = {"lan_viewer_url": url + "/"}
        with patch.dict(os.environ, {"ORBIT_LAN_VIEWER_URL": "http://example.org"}), \
                patch.object(viewer.shutil, "which", return_value="/bin/mullvad-exclude") as which:
            self.assertEqual(viewer.load_config(settings={}), {
                "base_url": viewer.DEFAULT_VIEWER_URL, "use_mullvad_exclude": False,
            })
            self.assertEqual(viewer.load_config(settings={**settings, "use_mullvad_exclude": False}), {
                "base_url": url, "use_mullvad_exclude": False,
            })
            which.assert_not_called()
            for preference in ({}, {"use_mullvad_exclude": True}, {"use_mullvad_exclude": 0}):
                with self.subTest(preference=preference):
                    config = viewer.load_config(settings={**settings, **preference})
                    self.assertEqual(config, {"base_url": url, "use_mullvad_exclude": True})
            which.return_value = None
            config = viewer.load_config(settings={**settings, "use_mullvad_exclude": True})
            self.assertFalse(config["use_mullvad_exclude"])
        with self.assertRaises(ValueError):
            viewer.load_config(settings={"lan_viewer_url": "http://example.org"})

    def test_recursive_redaction_preserves_safe_data_and_input(self):
        keys = ("accessToken", "client_SECRET", "password", "PRIVATE_KEY", "Authorization",
                "Set-Cookie", "mNemonic", "wallet_seed_phrase", "API_KEY", "apiKey",
                "service-api-key", "Api Key")
        secrets = {key: {"nested": PRIVATE} for key in keys}
        source = {"rows": [secrets, [HEX, "0x" + HEX, HEX + "ab", "id=" + HEX + "!"]],
                  "safe": [HEX[:63], 0, 3.5, True, None], HEX: "label"}
        result = viewer.redact_value(source)
        self.assertEqual(result["rows"][0], dict.fromkeys(keys, HIDDEN))
        self.assertEqual(result["rows"][1], [HIDDEN, HIDDEN, HIDDEN, "id=[redacted]!"])
        self.assertEqual(result["safe"], source["safe"])
        self.assertEqual(result[HIDDEN], "label")
        self.assertNotIn(PRIVATE, json.dumps(result))
        self.assertEqual(source["rows"][0]["password"]["nested"], PRIVATE)

    def test_token_strings_in_free_text_and_keys(self):
        tokens = ["AIza" + "a_9-" * 5, "ghp_" + "A9" * 5,
                  "github_pat_" + "a_" * 5, "sk-" + "_-0b" * 5]
        text = " / ".join(tokens)
        source = {"metrics": [{"note": "prefix " + text + "!"}],
                  "safe": [token[:-1] for token in tokens],
                  "label " + tokens[0]: "ok", "api_key " + tokens[1]: PRIVATE}
        clean = viewer.redact_value(source)
        self.assertEqual(clean, {
            "metrics": [{"note": "prefix " + " / ".join([HIDDEN] * 4) + "!"}],
            "safe": source["safe"], "label " + HIDDEN: "ok", "api_key " + HIDDEN: HIDDEN,
        })
        self.assertEqual(source["metrics"][0]["note"], "prefix " + text + "!")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.paths.append(self.path)
        if self.server.status is None:
            self.close_connection = True
            return
        self.send_response(self.server.status, PRIVATE)
        if self.server.status == 302:
            self.send_header("Location", "/" + PRIVATE)
        if self.server.length is not None:
            self.send_header("Content-Length", str(self.server.length))
        self.end_headers()
        body = self.server.body
        self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())


class ViewerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Handler)
        cls.addClassCleanup(cls.server.server_close)
        thread = threading.Thread(target=cls.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(cls.server.shutdown)
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    def setUp(self):
        self.server.paths = []
        self.server.status = 200
        self.server.length = None
        self.server.body = {"hosts": {}, "venues": []}
        self.client = viewer.LanViewerClient(self.url)

    def assert_safe_failure(self, summary):
        self.assertTrue(summary["configured"])
        self.assertFalse(summary["reachable"])
        self.assertEqual(summary["hosts"], [])
        self.assertEqual(summary["venues"], [])
        self.assertTrue(summary["error"])
        self.assertNotIn(PRIVATE, json.dumps(summary))
        self.assertNotIn("Traceback", json.dumps(summary))

    def test_schema1_sources_payload_and_redaction(self):
        self.server.body = {
            "schema": 1,
            "execution_enabled": False,
            "sources": {
                "l1": {"state": "missing", "token": PRIVATE},
                "hl": {"state": "ok"},
            },
        }
        summary = self.client.summary(force=True)
        self.assertNotIn("sources", summary)
        self.assertTrue(summary["reachable"])
        self.assertIsNone(summary["error"])
        self.assertEqual(summary["hosts"], [{
            "name": "lan-status-viewer",
            "state": "read-only",
            "updated_at": None,
            "details": {"schema": 1, "execution_enabled": False},
        }])
        by_name = {v["name"]: v for v in summary["venues"]}
        self.assertEqual(set(by_name), {"l1", "hl"})
        self.assertEqual(by_name["l1"]["state"], "missing")
        self.assertEqual(by_name["l1"]["details"], {"token": HIDDEN})
        self.assertEqual(by_name["hl"]["state"], "ok")
        self.assertNotIn(PRIVATE, json.dumps(summary))

    def test_separate_sources_preserve_keys_and_redaction_in_cache(self):
        self.server.body = {
            "hosts": {"dev": "ok"}, "venues": {"desk": "ready"},
            "sources": {"budget": {"name": "Daily", "api_key": PRIVATE,
                                   "metrics": [{"note": "ref " + "sk-" + "x" * 21}]}},
        }
        client = viewer.LanViewerClient(self.url, separate_sources=True)
        summary = client.summary()
        self.assertEqual(summary["venues"], [{"name": "desk", "state": "ready", "details": {}}])
        expected = {"budget": {"name": "Daily", "api_key": HIDDEN,
                               "metrics": [{"note": "ref [redacted]"}]}}
        self.assertEqual(summary["sources"], expected)
        summary["sources"]["budget"].clear()
        self.assertEqual(client.summary()["sources"], expected)
        self.assertEqual(self.server.paths, ["/status.json"])
        self.server.status = 503
        failed = client.summary(force=True)
        self.assert_safe_failure(failed)
        self.assertEqual(failed["sources"], {})

    def test_map_payload_no_proxy_or_loopback_exclusion(self):
        self.server.body = {
            "hosts": {"node": {"state": "up", "updated_at": 0, "cpu": 0.2,
                               "details": {"nested": [{"API_TOKEN": PRIVATE}]}}},
            "venues": {"spot": {"status": "ready", "latency_ms": 7}, "futures": "paused"},
        }
        with patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:1", "no_proxy": ""}), \
                patch.object(viewer.shutil, "which", return_value="/bin/mullvad-exclude"), \
                patch.object(subprocess, "run", side_effect=AssertionError("unexpected helper")):
            client = viewer.LanViewerClient(self.url + "/panel/", use_mullvad_exclude=True)
            summary = client.summary()
        self.assertIsInstance(summary.pop("fetched_at"), int)
        self.assertEqual(summary, {
            "configured": True, "reachable": True, "base_url": self.url + "/panel", "error": None,
            "hosts": [{"name": "node", "state": "up", "updated_at": 0,
                       "details": {"cpu": 0.2, "nested": [{"API_TOKEN": HIDDEN}]}}],
            "venues": [{"name": "spot", "state": "ready", "details": {"latency_ms": 7}},
                       {"name": "futures", "state": "paused", "details": {}}],
        })
        self.assertEqual(self.server.paths, ["/panel/status.json"])

    def test_list_payload_redacts_names_state_timestamps_and_details(self):
        self.server.body = {
            "hosts": [{"name": "worker", "status": "ok", "updated_at": "2026-10-01",
                       "details": {"ready": True}},
                      {"name": HEX, "state": "0x" + HEX, "updated_at": HEX},
                      {"name": "other", "updated_at": False}],
            "venues": [{"name": "test", "state": "paused", "details": {
                "orders": [{"seed": PRIVATE, "hash": HEX}], "authorization": PRIVATE,
            }}],
        }
        summary = self.client.summary()
        self.assertEqual(summary["hosts"], [
            {"name": "worker", "state": "ok", "updated_at": "2026-10-01", "details": {"ready": True}},
            {"name": HIDDEN, "state": HIDDEN, "updated_at": HIDDEN, "details": {}},
            {"name": "other", "state": "unknown", "updated_at": None, "details": {}},
        ])
        self.assertEqual(summary["venues"], [{
            "name": "test", "state": "paused",
            "details": {"orders": [{"seed": HIDDEN, "hash": HIDDEN}], "authorization": HIDDEN},
        }])
        self.assertNotIn(PRIVATE, json.dumps(self.client.summary()))
        self.assertNotIn(HEX, json.dumps(summary))

    def test_cache_expiry_force_and_independent_results(self):
        self.server.body = {"hosts": {"node": {"state": "up", "samples": [1]}}}
        with patch.object(viewer.time, "monotonic", return_value=1) as clock:
            first = self.client.summary()
            first["hosts"][0]["details"]["samples"].clear()
            self.server.body = {"hosts": {"node": "down"}}
            clock.return_value = 15
            cached = self.client.summary()
            self.assertEqual(cached["hosts"][0]["details"]["samples"], [1])
            self.assertEqual(self.server.paths, ["/status.json"])
            self.assertEqual(self.client.summary(force=True)["hosts"][0]["state"], "down")
            clock.return_value = 29
            self.client.summary()
            self.assertEqual(len(self.server.paths), 2)
            clock.return_value = 30
            self.client.summary()
            self.assertEqual(len(self.server.paths), 3)

    def test_redirect_refused(self):
        self.server.status = 302
        self.server.body = {"message": PRIVATE}
        self.assert_safe_failure(self.client.summary())
        self.assertEqual(self.server.paths, ["/status.json"])

    def test_size_limit_without_content_length(self):
        body = b'{"hosts":[]}'.ljust(viewer.MAX_RESPONSE_BYTES)
        self.server.body = body
        self.assertTrue(self.client.summary()["reachable"])
        self.server.body = body + b" "
        summary = self.client.summary(force=True)
        self.assert_safe_failure(summary)
        self.assertIn("limit", summary["error"])

    def test_oversized_content_length_is_rejected(self):
        self.server.length = viewer.MAX_RESPONSE_BYTES + 1
        self.assert_safe_failure(self.client.summary())

    def test_deep_data_fails_safely_before_cache_copy(self):
        self.server.body = (b'{"hosts":{"node":{"details":{"data":' + b"[" * 500
                            + b"0" + b"]" * 500 + b"}}}}")
        self.assert_safe_failure(self.client.summary())
        self.assert_safe_failure(self.client.summary())
        self.assertEqual(self.server.paths, ["/status.json"])

    def test_displayed_url_scrubs_hex_path_without_changing_request(self):
        client = viewer.LanViewerClient(self.url + "/" + HEX)
        summary = client.summary()
        self.assertEqual(summary["base_url"], self.url + "/" + HIDDEN)
        self.assertEqual(self.server.paths, ["/" + HEX + "/status.json"])

    def test_connection_failure_and_error_bodies_are_safe(self):
        for status, body in ((None, b""), (503, {"message": PRIVATE}), (200, PRIVATE.encode()),
                             (200, {"error": PRIVATE}), (200, {"hosts": [], "venues": PRIVATE}),
                             (200, b'{"hosts":{"node":{"value":1e999}}}'), (200, b"\xff")):
            with self.subTest(status=status, body=body):
                self.server.status, self.server.body = status, body
                self.assert_safe_failure(self.client.summary(force=True))
        self.server.body = {"venues": {}}
        self.assertTrue(self.client.summary(force=True)["reachable"])

    def helper(self, path):
        return subprocess.run(
            [sys.executable, "-I", "-B", SCRIPT, "--_fetch"], env={}, cwd="/",
            input=json.dumps({"url": self.url + path, "timeout": 2}),
            capture_output=True, text=True, timeout=5,
        )

    def test_isolated_helper_uses_stdin_and_scrubs_stdout(self):
        self.server.body = {"hosts": {"node": {"secret": PRIVATE, "value": "0x" + HEX}}}
        result = self.helper("/status.json")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")
        self.assertNotIn(PRIVATE, result.stdout)
        self.assertNotIn(HEX, result.stdout)
        reply = json.loads(result.stdout)
        self.assertEqual(reply["status"], 200)
        self.assertEqual(json.loads(reply["body"]), {
            "hosts": {"node": {"secret": HIDDEN, "value": HIDDEN}},
        })
        self.assertEqual(self.server.paths, ["/status.json"])

    def test_helper_rejects_other_paths_and_suppresses_server_errors(self):
        result = self.helper("/other")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout + result.stderr, "")
        self.assertEqual(self.server.paths, [])
        self.server.status = 403
        self.server.body = {"message": PRIVATE}
        result = self.helper("/status.json")
        self.assertEqual(json.loads(result.stdout), {"status": 403, "body": ""})
        self.assertEqual(result.stderr, "")

    def test_excluded_process_uses_private_stdin_and_no_inherited_environment(self):
        binary = "/bin/mullvad-exclude"
        with patch.object(viewer.shutil, "which", return_value=binary), \
                patch.object(viewer.urllib.request.OpenerDirector, "open",
                             side_effect=AssertionError("unexpected direct request")), \
                patch.object(subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, json.dumps({
                "status": 200, "body": json.dumps({"venues": {"desk": {"password": PRIVATE}}}),
            }))
            client = viewer.LanViewerClient(base_url="http://192.168.1.20:8080")
            result = client.summary()
            self.assertEqual(result["venues"][0]["details"]["password"], HIDDEN)
            args, kwargs = run.call_args
            self.assertEqual(args[0], [binary, sys.executable, "-I", "-B", SCRIPT, "--_fetch"])
            self.assertEqual(json.loads(kwargs["input"]), {
                "url": "http://192.168.1.20:8080/status.json", "timeout": 5.0,
            })
            self.assertEqual(kwargs["env"], {})
            self.assertFalse(kwargs["shell"])
            run.return_value = subprocess.CompletedProcess([], 1, PRIVATE, PRIVATE)
            self.assert_safe_failure(client.summary(force=True))
            run.side_effect = subprocess.TimeoutExpired(PRIVATE, 2)
            self.assert_safe_failure(client.summary(force=True))
