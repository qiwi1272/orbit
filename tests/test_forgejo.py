"""Offline Forgejo contract tests using fictional credentials and a loopback server."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from orbit_lib import orbit_forgejo as forgejo


TOKEN = "fictional-test-pat"
SCRIPT = str(Path(forgejo.__file__).resolve())
LAN_URL = "http://192.168.1.20:3000"
SLUG = "owner/app"
REPO = "/api/v1/repos/" + SLUG
VERSION = "/api/v1/version"
SHA = "abcd012345" * 4


class ConfigTests(unittest.TestCase):
    def test_lan_urls(self):
        for url in (LAN_URL, "http://127.0.0.1", "https://[::1]:443",
                    "http://localhost", "https://172.16.0.1", "http://172.31.255.254",
                    "http://10.1.2.3/git"):
            with self.subTest(url=url):
                self.assertEqual(forgejo.validate_base_url(url + "/"), url)

    def test_invalid_urls(self):
        for url in ("file:///tmp/git", "ftp://localhost", "http://example.org",
                    "http://8.8.8.8", "http://172.32.0.1", "http://172.15.255.255",
                    "http://192.169.0.1", "http://169.254.1.1", "http://0.0.0.0",
                    "http://[fd00::1]", "http://[::1]example.org", "http://192.168.1.20.example.org",
                    "http://user:pass@localhost", "http://@localhost", "http://localhost?",
                    "http://localhost/?a=b", "http://localhost/#", "http://localhost#fragment",
                    "http://localhost:0", "http://localhost:65536", "http://local\nhost"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                forgejo.validate_base_url(url)

    def test_slugs(self):
        self.assertEqual(forgejo.validate_repo_slug("Team_1/demo.repo-2"), ("Team_1", "demo.repo-2"))
        for slug in ("", "repo", "/repo", "team/", "team/repo/sub", "../repo", "team/..",
                     "team/.", "a/b?z", "a/b%20", "a/b\n", "team/répo", "a b/c"):
            with self.subTest(slug=slug), self.assertRaises(ValueError):
                forgejo.validate_repo_slug(slug)

    def test_config(self):
        # Keep the same home used to resolve DEFAULT_TOKEN_PATH at import time.
        with patch.dict(os.environ, {"HOME": str(Path.home())}, clear=True), \
                patch.object(forgejo.shutil, "which") as which:
            which.return_value = "/bin/mullvad-exclude"
            self.assertEqual(forgejo.load_config(), {
                "base_url": "", "repos": (),
                "token_path": Path.home() / ".orbit-agy/forgejo.token", "use_mullvad_exclude": False,
            })
            os.environ.update(ORBIT_FORGEJO_URL=LAN_URL + "/",
                              ORBIT_FORGEJO_REPOS="owner/app, owner/contracts",
                              ORBIT_FORGEJO_TOKEN_FILE="/tmp/fictional.token")
            self.assertFalse(forgejo.load_config()["use_mullvad_exclude"])
            os.environ["ORBIT_MULLVAD_EXCLUDE"] = "true"
            self.assertFalse(forgejo.load_config()["use_mullvad_exclude"])
            which.assert_not_called()
            os.environ["ORBIT_MULLVAD_EXCLUDE"] = "1"
            self.assertEqual(forgejo.load_config(), {
                "base_url": LAN_URL, "repos": ("owner/app", "owner/contracts"),
                "token_path": Path("/tmp/fictional.token"), "use_mullvad_exclude": True,
            })
            which.return_value = None
            self.assertFalse(forgejo.load_config()["use_mullvad_exclude"])
            which.return_value = "/bin/mullvad-exclude"
            os.environ["ORBIT_FORGEJO_URL"] = "http://[::1]:3000"
            self.assertFalse(forgejo.load_config()["use_mullvad_exclude"])
            os.environ["ORBIT_FORGEJO_REPOS"] = "team/.."
            with self.assertRaises(ValueError):
                forgejo.load_config()

    def test_client_requires_url_and_opt_in_for_helper(self):
        with patch.object(forgejo.shutil, "which") as which:
            forgejo.ForgejoClient(LAN_URL, repos=[SLUG])
            forgejo.ForgejoClient(use_mullvad_exclude=True)
            which.assert_not_called()

    def test_unconfigured_forgejo_skips_credentials_and_network(self):
        message = "Set ORBIT_FORGEJO_URL and ORBIT_FORGEJO_REPOS on the Orbit host."
        for env in ({}, {"ORBIT_FORGEJO_URL": LAN_URL, "ORBIT_FORGEJO_REPOS": " "},
                    {"ORBIT_FORGEJO_REPOS": SLUG}, {"ORBIT_FORGEJO_TOKEN_FILE": "/unused"}):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), \
                    patch.object(forgejo, "load_token") as read, patch.object(forgejo, "_http_get") as get:
                client = forgejo.ForgejoClient(**forgejo.load_config())
                for response in (client.status(), client.summary(), client.summary([SLUG], force=True)):
                    self.assertFalse(response["configured"])
                    self.assertFalse(response["reachable"])
                    self.assertEqual(response["error"], message)
                self.assertEqual(client.repo_summary(SLUG)["error"], message)
                read.assert_not_called()
                get.assert_not_called()

    def test_token_permissions_and_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token"
            self.assertIsNone(forgejo.load_token(path))
            path.write_text(" " + TOKEN + "\n", encoding="ascii")
            for mode in (0o640, 0o604, 0o601):
                path.chmod(mode)
                with self.assertRaisesRegex(PermissionError, "chmod 600"):
                    forgejo.load_token(path)
            path.chmod(0o600)
            self.assertEqual(forgejo.load_token(str(path)), TOKEN)
            link = Path(tmp) / "link"
            link.symlink_to(path)
            fifo = Path(tmp) / "fifo"
            os.mkfifo(fifo, 0o600)
            for invalid in (link, Path(tmp), fifo):
                with self.subTest(path=invalid), self.assertRaisesRegex(PermissionError, "chmod 600"):
                    forgejo.load_token(invalid)

    def test_token_content_and_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token"
            path.touch(mode=0o600)
            path.write_bytes(b"a" * 4096)
            self.assertEqual(len(forgejo.load_token(path)), 4096)
            for raw in (b"", b" \n", TOKEN.encode() + b"\xff", TOKEN.encode() + b"\nmore",
                        TOKEN.encode() + b"\0", b"a" * 4097):
                path.write_bytes(raw)
                with self.assertRaises(ValueError) as exc:
                    forgejo.load_token(path)
                self.assertNotIn(TOKEN, str(exc.exception))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        authorized = self.headers.get("Authorization") == "token " + TOKEN
        self.server.calls.append((self.path, authorized))
        status, body, headers = self.server.routes.get(self.path, (404, {"message": TOKEN}, {}))
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(status, TOKEN if status >= 300 else None)
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)


class ForgejoTests(unittest.TestCase):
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
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "token"
        self.path.touch(mode=0o600)
        self.path.write_text(TOKEN, encoding="ascii")
        self.client = forgejo.ForgejoClient(self.url, self.path, [SLUG])
        self.server.calls = []
        self.server.routes = {
            VERSION: (200, {"version": "10.0.1"}, {}),
            REPO: (200, {"default_branch": "release/v1"}, {}),
            REPO + "/commits?sha=release%2Fv1&limit=1": (200, [{
                "sha": SHA, "commit": {"message": "Fix CI\n\nDetails",
                                        "author": {"name": "Sam", "date": "2026-01-01T00:00:00Z"}},
            }], {}),
            REPO + "/commits/" + SHA + "/status": (200, {
                "state": "success", "statuses": [{"context": "ci", "state": "success",
                                                   "description": "Passed", "id": 11}],
            }, {}),
            REPO + "/pulls?state=open&limit=10": (200, [{
                "number": 17, "title": "Update", "user": {"login": "dev"},
                "head": {"ref": "feature/update"}, "draft": True,
            }], {}),
        }

    def test_status_uses_authorized_get_without_proxy_or_loopback_helper(self):
        with patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:1", "no_proxy": ""}), \
                patch.object(forgejo.shutil, "which", return_value="/bin/mullvad-exclude"), \
                patch.object(subprocess, "run", side_effect=AssertionError("unexpected helper")):
            client = forgejo.ForgejoClient(self.url, self.path, [SLUG], use_mullvad_exclude=True)
            self.assertEqual(client.status(), {
                "configured": True, "reachable": True, "base_url": self.url,
                "repos": [SLUG], "version": "10.0.1", "error": None,
            })
        self.assertEqual(self.server.calls, [(VERSION, True)])

    def test_missing_or_unusable_token_makes_no_requests(self):
        for mode in (0o644, None):
            if mode:
                self.path.chmod(mode)
            else:
                self.path.unlink()
            status = self.client.status()
            self.assertIsNone(status["version"])
            self.assertEqual(status["repos"], [SLUG])
            for data in (status, self.client.summary()):
                self.assertFalse(data["configured"])
                self.assertFalse(data["reachable"])
                self.assertTrue(data["error"])
                self.assertNotIn(TOKEN, json.dumps(data))
            self.assertTrue(self.client.repo_summary(SLUG)["error"])
        self.assertEqual(self.server.calls, [])

    def test_redirect_refused(self):
        self.server.routes[VERSION] = (302, b"", {"Location": self.url + "/redirect/" + TOKEN})
        status = self.client.status()
        self.assertFalse(status["reachable"])
        self.assertIn("302", status["error"])
        self.assertNotIn(TOKEN, json.dumps(status))
        self.assertEqual(self.server.calls, [(VERSION, True)])

    def test_response_limit_without_content_length(self):
        body = b'{"version":"1"}'.ljust(forgejo.MAX_RESPONSE_BYTES)
        self.server.routes[VERSION] = (200, body, {})
        self.assertTrue(self.client.status()["reachable"])
        self.server.routes[VERSION] = (200, body + b" ", {})
        status = self.client.status()
        self.assertFalse(status["reachable"])
        self.assertIn("limit", status["error"])

    def test_errors_hide_reasons_bodies_and_exceptions(self):
        for response in ((401, {"message": TOKEN}, {}), (200, TOKEN.encode(), {}),
                         (200, {"error": TOKEN}, {}), (200, {"default_branch": "\ud800"}, {})):
            self.server.routes[VERSION] = self.server.routes[REPO] = response
            for data in (self.client.status(), self.client.repo_summary(SLUG),
                         self.client.summary(force=True)):
                self.assertTrue(data["error"])
                self.assertNotIn(TOKEN, json.dumps(data))
        with patch.object(forgejo.urllib.request.OpenerDirector, "open", side_effect=OSError(TOKEN)):
            self.assertNotIn(TOKEN, self.client.status()["error"])

    def test_echoed_token_never_reaches_dashboard(self):
        self.server.routes[VERSION] = (200, {"version": "token " + TOKEN}, {})
        self.server.routes[REPO + "/commits/" + SHA + "/status"] = (200, {
            "state": "pending", "statuses": [{"status": "pending", "description": TOKEN}],
        }, {})
        self.assertNotIn(TOKEN, json.dumps(self.client.status()))
        summary = self.client.summary()
        self.assertEqual(summary["repos"][0]["checks"][0]["state"], "pending")
        self.assertNotIn(TOKEN, json.dumps(summary))

    def test_repo_summary_with_unsupported_actions(self):
        data = self.client.repo_summary(SLUG)
        self.assertIsInstance(data.pop("fetched_at"), int)
        self.assertEqual(data, {
            "repo": SLUG, "default_branch": "release/v1", "error": None, "runs": [],
            "head": {"sha": SHA, "short_sha": SHA[:8], "message": "Fix CI",
                     "author": "Sam", "timestamp": "2026-01-01T00:00:00Z"},
            "ci_state": "success",
            "checks": [{"context": "ci", "state": "success", "description": "Passed"}],
            "open_prs": [{"number": 17, "title": "Update", "user": "dev",
                          "head": "feature/update", "draft": True}],
        })
        self.assertEqual(self.server.calls[-1], (REPO + "/actions/tasks?limit=5", True))
        self.assertEqual(len(self.server.calls), 5)
        self.assertTrue(all(authorized for _, authorized in self.server.calls))

    def test_actions_and_partial_repo_failure(self):
        run = {"id": 2, "title": "Build", "status": "running", "commit_sha": SHA}
        self.server.routes[REPO + "/actions/tasks?limit=5"] = (200, {"tasks": [run]}, {})
        summary = self.client.summary(["team/missing", SLUG])
        self.assertTrue(summary["configured"])
        self.assertTrue(summary["reachable"])
        self.assertIsInstance(summary["fetched_at"], int)
        missing, success = summary["repos"]
        self.assertIn("404", missing["error"])
        self.assertEqual(success["runs"], [run])
        self.assertNotIn(TOKEN, json.dumps(summary))

    def test_failed_status_preserves_head_prs_and_runs(self):
        self.server.routes[REPO + "/commits/" + SHA + "/status"] = (503, TOKEN.encode(), {})
        self.server.routes[REPO + "/actions/tasks?limit=5"] = (200, [{
            "id": 4, "name": "test", "head_sha": SHA, "status": "queued",
        }], {})
        summary = self.client.summary()
        self.assertTrue(summary["reachable"])
        repo = summary["repos"][0]
        self.assertIn("503", repo["error"])
        self.assertNotIn(TOKEN, json.dumps(summary))
        self.assertEqual(repo["head"]["sha"], SHA)
        self.assertEqual(repo["ci_state"], "unknown")
        self.assertEqual(repo["open_prs"][0]["number"], 17)
        self.assertEqual(repo["runs"][0]["commit_sha"], SHA)

    def test_cache_ttl_force_selection_and_credential_changes(self):
        with patch.object(forgejo.time, "monotonic", return_value=1) as clock:
            first = self.client.summary()
            first["repos"][0]["checks"].clear()
            clock.return_value = 15
            self.assertTrue(self.client.summary()["repos"][0]["checks"])
            self.assertEqual(len(self.server.calls), 5)
            self.client.summary(force=True)
            self.assertEqual(len(self.server.calls), 10)
            clock.return_value = 30
            self.client.summary()
            self.assertEqual(len(self.server.calls), 15)
            self.path.write_text("replacement", encoding="ascii")
            self.client.summary()
            self.assertEqual(len(self.server.calls), 20)
            self.assertFalse(self.client.summary(["team/missing"])["reachable"])
            self.assertEqual(len(self.server.calls), 21)
            self.path.unlink()
            self.assertFalse(self.client.summary(["team/missing"])["configured"])

    def test_isolated_stdin_helper(self):
        for path, status in ((VERSION, 200), ("/missing", 404)):
            result = subprocess.run(
                [sys.executable, "-I", "-B", SCRIPT, "--_fetch"], env={}, cwd="/",
                input=json.dumps({"url": self.url + path, "token": TOKEN, "timeout": 2}),
                capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stderr, "")
            self.assertNotIn(TOKEN, result.stdout)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["status"], status)
            if status == 200:
                self.assertEqual(json.loads(payload["body"]), {"version": "10.0.1"})
            self.assertEqual(self.server.calls[-1], (path, True))

    def test_exclude_passes_credentials_only_over_stdin(self):
        binary = "/bin/mullvad-exclude"
        with patch.object(forgejo.shutil, "which", return_value=binary), \
                patch.object(subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, json.dumps({
                "status": 200, "body": json.dumps({"version": "1"}),
            }))
            client = forgejo.ForgejoClient(LAN_URL, self.path, [SLUG], use_mullvad_exclude=True)
            self.assertEqual(client.status()["version"], "1")
            args, kwargs = run.call_args
            self.assertEqual(args[0], [binary, sys.executable, "-I", "-B", SCRIPT, "--_fetch"])
            self.assertEqual(json.loads(kwargs["input"]), {
                "url": LAN_URL + VERSION, "token": TOKEN, "timeout": 5.0,
            })
            self.assertEqual(kwargs["env"], {})
            self.assertFalse(kwargs["shell"])
            run.return_value = subprocess.CompletedProcess([], 1, TOKEN, TOKEN)
            self.assertNotIn(TOKEN, client.status()["error"])
