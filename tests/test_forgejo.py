"""Offline Forgejo, Gitea and local Git tests using fictional credentials."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import warnings

from orbit_lib import orbit_forgejo as forgejo


TOKEN = "fictional-test-pat"
SCRIPT = str(Path(forgejo.__file__).resolve())
LAN_HOST = forgejo._PRIVATE[2].network_address + 1
LAN_URL = f"http://{LAN_HOST}:3000"
SLUG = "owner/app"
REPO = "/api/v1/repos/" + SLUG
VERSION = "/api/v1/version"
SHA = "abcd012345" * 4


class ConfigTests(unittest.TestCase):
    def test_lan_urls(self):
        first, second, _ = forgejo._PRIVATE
        for url in (LAN_URL, "http://127.0.0.1", "https://[::1]:443",
                    "http://localhost", f"https://{second.network_address + 1}",
                    f"http://{second.broadcast_address - 1}", f"http://{first.network_address + 1}/git"):
            with self.subTest(url=url):
                self.assertEqual(forgejo.validate_base_url(url + "/"), url)

    def test_invalid_urls(self):
        for url in ("file:///tmp/git", "ftp://localhost", "http://example.org",
                    "http://8.8.8.8", "http://172.32.0.1", "http://172.15.255.255",
                    "http://192.169.0.1", "http://169.254.1.1", "http://0.0.0.0",
                    "http://[fd00::1]", "http://[::1]example.org", f"http://{LAN_HOST}.example.org",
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
                "base_url": "", "repos": (), "provider": "auto",
                "token_path": Path.home() / ".orbit-agy/forgejo.token", "use_mullvad_exclude": False,
            })
            os.environ.update(ORBIT_FORGEJO_URL=LAN_URL + "/",
                              ORBIT_FORGEJO_REPOS="owner/app, owner/contracts",
                              ORBIT_FORGEJO_PROVIDER="forgejo",
                              ORBIT_FORGEJO_TOKEN_FILE="/tmp/fictional.token")
            self.assertFalse(forgejo.load_config()["use_mullvad_exclude"])
            os.environ["ORBIT_MULLVAD_EXCLUDE"] = "true"
            self.assertFalse(forgejo.load_config()["use_mullvad_exclude"])
            which.assert_not_called()
            os.environ["ORBIT_MULLVAD_EXCLUDE"] = "1"
            self.assertEqual(forgejo.load_config(), {
                "base_url": LAN_URL, "repos": ("owner/app", "owner/contracts"),
                "provider": "forgejo",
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

    def test_settings_config(self):
        settings = {
            "forgejo_url": LAN_URL + "/", "forgejo_provider": "gitea",
            "forgejo_token_path": "/tmp/fictional.token", "use_mullvad_exclude": True,
        }
        with patch.object(forgejo.shutil, "which", return_value="/bin/mullvad-exclude") as which:
            for repos in ([SLUG, "owner/contracts"], "owner/app, owner/contracts"):
                with self.subTest(repos=repos):
                    config = forgejo.load_config(settings={**settings, "forgejo_repos": repos})
                    self.assertEqual(config, {
                        "base_url": LAN_URL, "repos": (SLUG, "owner/contracts"), "provider": "gitea",
                        "token_path": Path("/tmp/fictional.token"), "use_mullvad_exclude": True,
                    })
                    self.assertEqual(forgejo.ForgejoClient(**config).provider, "gitea")
            which.return_value = None
            self.assertFalse(forgejo.load_config(settings=settings)["use_mullvad_exclude"])

    def test_settings_defaults_and_validation(self):
        with patch.dict(os.environ, {"ORBIT_FORGEJO_URL": LAN_URL, "ORBIT_FORGEJO_REPOS": SLUG,
                                     "ORBIT_FORGEJO_PROVIDER": "git", "ORBIT_MULLVAD_EXCLUDE": "1",
                                     "ORBIT_FORGEJO_TOKEN_FILE": "/tmp/fictional.token"}), \
                patch.object(forgejo.shutil, "which") as which:
            self.assertEqual(forgejo.load_config(settings={}), {
                "base_url": "", "repos": forgejo.DEFAULT_REPOS, "provider": "auto",
                "token_path": forgejo.DEFAULT_TOKEN_PATH, "use_mullvad_exclude": False,
            })
            config = forgejo.load_config(settings={"forgejo_url": LAN_URL, "use_mullvad_exclude": False})
            self.assertFalse(config["use_mullvad_exclude"])
            which.assert_not_called()
        for invalid in ({"forgejo_url": "https://example.org"}, {"forgejo_repos": ["team/.."]},
                        {"forgejo_repos": "owner/app, invalid"}, {"forgejo_provider": "other"}):
            with self.subTest(settings=invalid), self.assertRaises(ValueError):
                forgejo.load_config(settings=invalid)

    def test_client_requires_url_and_opt_in_for_helper(self):
        with patch.object(forgejo.shutil, "which") as which:
            forgejo.ForgejoClient(LAN_URL, repos=[SLUG])
            forgejo.ForgejoClient(use_mullvad_exclude=True)
            which.assert_not_called()

    def test_providers_and_defaults(self):
        self.assertEqual(forgejo.PROVIDERS, ("auto", "forgejo", "gitea", "git"))
        client = forgejo.ForgejoClient()
        self.assertEqual((client.provider, client.base_url, client.repos), ("auto", "", ()))
        for invalid in ("", "GITEA", "other", None, 1):
            with self.subTest(provider=invalid), self.assertRaises(ValueError):
                forgejo.ForgejoClient(provider=invalid)

    def test_git_provider_never_uses_forge_credentials_or_http(self):
        client = forgejo.ForgejoClient(LAN_URL, repos=[SLUG], provider="git")
        with patch.object(forgejo, "load_token") as read, patch.object(forgejo, "_http_get") as get:
            for response in (client.status(), client.summary()):
                self.assertEqual(response["provider"], "git")
                self.assertFalse(response["reachable"])
            self.assertTrue(client.repo_summary(SLUG)["error"])
            read.assert_not_called()
            get.assert_not_called()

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


class RemoteURLTests(unittest.TestCase):
    def test_scp_query_split_has_no_deprecation_warning(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            clean = forgejo.sanitize_remote_url("git@host:team/app.git?query#fragment")
        self.assertEqual(clean, "host:team/app.git")
        self.assertFalse([w for w in caught if issubclass(w.category, DeprecationWarning)])

    def test_sanitize_remote_url(self):
        for raw, expected in (
            (f"https://user:{TOKEN}@git.example.org:8443/org/app.git", "https://git.example.org:8443/org/app.git"),
            (f"http://{TOKEN}@localhost/project", "http://localhost/project"),
            (f"//user:{TOKEN}@localhost/project", "//localhost/project"),
            (f"https://user:p%40ss@host/app?token={TOKEN}#private", "https://host/app"),
            (f"ssh://user:{TOKEN}@[::1]:2222/team/app", "ssh://[::1]:2222/team/app"),
            ("ssh://git@host/team/app", "ssh://host/team/app"),
            ("git@host:team/app.git", "host:team/app.git"),
            (f"user:{TOKEN}@host:team/app.git", "host:team/app.git"),
            ("git@[::1]:team/app", "[::1]:team/app"),
            ("git://git.example.org/app", "git://git.example.org/app"),
            ("file:///repo.git", "file:///repo.git"),
            ("../other repo", "../other repo"),
            ("", ""),
        ):
            with self.subTest(expected=expected):
                clean = forgejo.sanitize_remote_url(raw)
                self.assertEqual(clean, expected)
                self.assertNotIn(TOKEN, clean)
                self.assertEqual(forgejo.sanitize_remote_url(clean), clean)

    def test_unparseable_remote_credentials_do_not_escape(self):
        for raw in (f"https://user:{TOKEN}@[broken/repo", f"ssh://{TOKEN}@host:bad/repo",
                    f"https://user:{TOKEN}\n@host/repo", f"ext::helper {TOKEN}"):
            self.assertNotIn(TOKEN, forgejo.sanitize_remote_url(raw))


@unittest.skipUnless(shutil.which("git"), "requires local Git")
class GitRemoteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "seed"
        self.root.mkdir()
        self.git("init", "-q")

    def git(self, *args):
        env = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "file"}
        return subprocess.run(
            ["git", "-C", str(self.root), "-c", "core.hooksPath=" + os.devnull,
             "-c", "init.defaultBranch=main", "-c", "user.name=Test",
             "-c", "user.email=test@example.invalid", *args],
            shell=False, env=env, stdin=subprocess.DEVNULL, capture_output=True,
            check=True, text=True, encoding="utf-8", timeout=5,
        ).stdout.strip()

    def commit(self, subject):
        self.git("commit", "--allow-empty", "-q", "-m", subject)
        return self.git("rev-parse", "HEAD")

    def clone_from_bare(self):
        # Two filesystem-only clones establish real tracking refs without a push.
        self.release = self.commit("Initial")
        self.git("branch", "release/v1")
        self.main = self.commit("On main")
        self.bare = self.base / "remote.git"
        checkout = self.base / "working copy"
        self.git("clone", "-q", "--local", "--bare", ".", str(self.bare))
        self.git("clone", "-q", "--local", str(self.bare), str(checkout))
        self.root = checkout

    def test_empty_untracked_and_detached(self):
        self.assertEqual(forgejo.inspect_git_remotes(str(self.root)), {
            "root": str(self.root), "branch": "main", "head_sha": None, "short_sha": None,
            "upstream": None, "ahead": 0, "behind": 0, "remotes": [], "unpushed_commits": [],
        })
        selected = forgejo.select_git_remote_summary(self.root)
        self.assertIsNone(selected["remote"])
        self.assertIsNone(selected["remote_ref"])
        head = self.commit("Local only")
        for branch in ("main", None):
            with self.subTest(branch=branch):
                if branch is None:
                    self.git("checkout", "-q", "--detach")
                data = forgejo.inspect_git_remotes(self.root)
                self.assertEqual(data["branch"], branch)
                self.assertEqual(data["head_sha"], head)
                self.assertIsNone(data["upstream"])
                self.assertEqual((data["ahead"], data["behind"]), (0, 0))
                self.assertEqual(data["unpushed_commits"], [])

    def test_tracking_behind_divergence_and_ten_commit_preview(self):
        self.clone_from_bare()
        data = forgejo.inspect_git_remotes(self.root)
        self.assertEqual(data["remotes"], [
            {"name": "origin", "fetch_url": str(self.bare), "push_url": str(self.bare),
             "is_local_or_lan": True},
        ])
        self.assertEqual(data["upstream"], "origin/main")
        self.assertEqual((data["ahead"], data["behind"]), (0, 0))
        self.assertEqual(data["unpushed_commits"], [])
        self.git("checkout", "-q", "-b", "topic", self.release)
        self.git("branch", "--set-upstream-to=origin/main")
        data = forgejo.inspect_git_remotes(self.root)
        self.assertEqual((data["ahead"], data["behind"]), (0, 1))
        self.assertEqual(data["unpushed_commits"], [])
        commits = []
        for index in range(12):
            subject = f"Local {index} ✓"
            sha = self.commit(subject + "\n\nBody")
            commits.append({"sha": sha, "short_sha": sha[:8], "subject": subject})
        data = forgejo.inspect_git_remotes(self.root)
        self.assertEqual(data["branch"], "topic")
        self.assertEqual(data["head_sha"], sha)
        self.assertEqual(data["short_sha"], sha[:8])
        self.assertEqual((data["ahead"], data["behind"]), (12, 1))
        self.assertEqual(data["unpushed_commits"], commits[::-1][:10])
        selected = forgejo.select_git_remote_summary(self.root)
        self.assertEqual((selected["remote"], selected["branch"]), ("origin", "main"))
        self.assertEqual(selected["unpushed_commits"], data["unpushed_commits"])

    def test_chosen_tracking_branch_is_exact_and_does_not_change_checkout(self):
        self.clone_from_bare()
        self.git("remote", "rename", "origin", "team")
        self.git("remote", "add", "origin", "https://git.example.org/team/app")
        head = self.commit("Local")
        default = forgejo.select_git_remote_summary(self.root)
        self.assertEqual((default["remote"], default["branch"]), ("team", "main"))
        self.assertEqual(default["remote_sha"], self.main)
        self.assertEqual((default["ahead"], default["behind"]), (1, 0))
        other = forgejo.select_git_remote_summary(self.root, remote="team", branch="release/v1")
        self.assertEqual(other["remote_ref"], "refs/remotes/team/release/v1")
        self.assertEqual(other["remote_sha"], self.release)
        self.assertEqual(other["upstream"], "team/release/v1")
        self.assertEqual((other["ahead"], other["behind"]), (2, 0))
        self.assertEqual([c["sha"] for c in other["unpushed_commits"]], [head, self.main])
        self.assertEqual(self.git("branch", "--show-current"), "main")
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("rev-parse", "@{upstream}"), self.main)
        self.git("tag", "origin/main", self.main)
        missing = forgejo.select_git_remote_summary(self.root, remote="origin", branch="main")
        self.assertIsNone(missing["remote_sha"])
        self.assertIsNone(missing["upstream"])
        self.assertEqual((missing["ahead"], missing["behind"]), (0, 0))
        self.assertEqual(missing["unpushed_commits"], [])

    def test_gone_upstream_does_not_select_an_unrelated_branch(self):
        self.clone_from_bare()
        self.git("branch", "--set-upstream-to=origin/release/v1")
        self.git("update-ref", "-d", "refs/remotes/origin/release/v1")
        data = forgejo.select_git_remote_summary(self.root)
        self.assertEqual(data["remote_ref"], "refs/remotes/origin/release/v1")
        self.assertIsNone(data["remote_sha"])
        self.assertEqual(data["unpushed_commits"], [])

    def test_urls_in_merge_subjects_are_sanitized(self):
        self.clone_from_bare()
        message = self.base / "message"
        message.write_text(f"Merge from https://user:{TOKEN}@git.example.org/app\n", encoding="utf-8")
        self.git("commit", "--allow-empty", "-q", "-F", str(message))
        data = forgejo.inspect_git_remotes(self.root)
        self.assertNotIn(TOKEN, json.dumps(data))
        self.assertEqual(data["unpushed_commits"][0]["subject"], "Merge from https://git.example.org/app")

    def test_invalid_root_and_selection(self):
        with self.assertRaises(ValueError):
            forgejo.inspect_git_remotes(self.base)
        self.clone_from_bare()
        for remote in ("missing", "", "--all"):
            with self.subTest(remote=remote), self.assertRaises(ValueError):
                forgejo.select_git_remote_summary(self.root, remote=remote)
        for branch in ("", "-a", "x..y", "x//y", "a^", "x@{1}", "a\0b", "../main"):
            with self.subTest(branch=branch), self.assertRaises(ValueError):
                forgejo.select_git_remote_summary(self.root, branch=branch)

    def test_redaction_and_lan_classification_for_both_urls(self):
        with (self.root / ".git/config").open("a", encoding="utf-8") as config:
            config.write(f'[remote "public"]\n\turl = https://user:{TOKEN}@git.example.org/team/app\n'
                         f'\tpushurl = ssh://user:{TOKEN}@git.example.org:2222/team/app\n'
                         f'[remote "lan"]\n\turl = {LAN_URL}/app?token={TOKEN}\n'
                         f'[remote "mixed"]\n\turl = git@localhost:team/app\n'
                         f'\tpushurl = https://{TOKEN}@git.example.org/team/app\n')
        data = forgejo.inspect_git_remotes(self.root)
        self.assertNotIn(TOKEN, json.dumps(data))
        remotes = {row["name"]: row for row in data["remotes"]}
        self.assertEqual(remotes["public"], {
            "name": "public", "fetch_url": "https://git.example.org/team/app",
            "push_url": "ssh://git.example.org:2222/team/app", "is_local_or_lan": False,
        })
        self.assertEqual(remotes["lan"]["fetch_url"], LAN_URL + "/app")
        self.assertTrue(remotes["lan"]["is_local_or_lan"])
        self.assertFalse(remotes["mixed"]["is_local_or_lan"])

    def test_git_environment_and_read_only_commands(self):
        self.clone_from_bare()
        self.commit("Preview")
        with patch.dict(os.environ, GIT_DIR=str(self.bare), GIT_CONFIG_COUNT="42"), \
                patch.object(subprocess, "run", wraps=subprocess.run) as run:
            self.assertEqual(forgejo.inspect_git_remotes(self.root)["ahead"], 1)
            self.assertEqual(forgejo.select_git_remote_summary(self.root)["ahead"], 1)
        for args, kwargs in run.call_args_list:
            argv, = args
            self.assertEqual(argv[:5], ["git", "-C", str(self.root), "-c", "core.hooksPath=" + os.devnull])
            self.assertIn(argv[5], ("remote", "rev-parse", "symbolic-ref", "show-ref", "for-each-ref",
                                    "check-ref-format", "rev-list", "log"))
            if argv[5] == "remote" and len(argv) > 6:
                self.assertEqual(argv[6], "get-url")
            self.assertFalse(kwargs["shell"])
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            env = kwargs["env"]
            self.assertNotIn("GIT_DIR", env)
            self.assertNotIn("GIT_CONFIG_COUNT", env)
            self.assertEqual(env["LC_ALL"], "C")
            self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
            self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
            self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "")
            self.assertEqual(env["GIT_NO_LAZY_FETCH"], "1")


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
                "repos": [SLUG], "version": "10.0.1", "provider": "forgejo", "error": None,
            })
        self.assertEqual(self.server.calls, [(VERSION, True)])

    def test_auto_provider_for_status_and_summary(self):
        for version, expected in (("1.23.0+Gitea", "gitea"), ("FORGEJO 9", "forgejo"),
                                  ("1.2.3", "forgejo")):
            with self.subTest(version=version):
                self.server.routes[VERSION] = (200, {"version": version}, {})
                self.assertEqual(self.client.summary(force=True)["provider"], expected)
                self.assertEqual(self.client.status()["provider"], expected)
        del self.server.routes[VERSION]
        summary = self.client.summary(force=True)
        self.assertEqual(summary["provider"], "forgejo")
        self.assertTrue(summary["reachable"])
        self.assertIsNone(summary["error"])

    def test_explicit_provider_overrides_version_without_extra_summary_probe(self):
        for provider, version in (("forgejo", "Gitea 1"), ("gitea", "Forgejo 9")):
            with self.subTest(provider=provider):
                self.server.routes[VERSION] = (200, {"version": version}, {})
                client = forgejo.ForgejoClient(self.url, self.path, [SLUG], provider=provider)
                self.assertEqual(client.status()["provider"], provider)
                self.server.calls.clear()
                self.assertEqual(client.summary()["provider"], provider)
                self.assertNotIn((VERSION, True), self.server.calls)

    def test_gitea_run_envelopes_and_commit_status(self):
        self.server.routes[VERSION] = (200, {"version": "gitea 1.23"}, {})
        self.server.routes[REPO + "/commits/" + SHA + "/status"] = (200, {
            "status": "pending", "statuses": [{"context": "lint", "status": "success"}],
        }, {})
        run = {"id": 12, "display_title": "Test", "head_sha": SHA, "status": "queued"}
        for envelope in ("workflow_runs", "runs", "tasks"):
            with self.subTest(envelope=envelope):
                self.server.routes[REPO + "/actions/runs?limit=5"] = (200, {envelope: [run]}, {})
                repo, = self.client.summary(force=True)["repos"]
                self.assertIsNone(repo["error"])
                self.assertEqual(repo["ci_state"], "pending")
                self.assertEqual(repo["checks"][0]["state"], "success")
                self.assertEqual(repo["runs"], [
                    {"id": 12, "title": "Test", "commit_sha": SHA, "status": "queued"},
                ])

    def test_gitea_falls_back_to_tasks_and_tolerates_missing_actions(self):
        client = forgejo.ForgejoClient(self.url, self.path, [SLUG], provider="gitea")
        self.assertEqual(client.repo_summary(SLUG)["runs"], [])
        self.server.routes[REPO + "/actions/tasks?limit=5"] = (200, {
            "tasks": [{"id": 2, "name": "Tests", "state": "running"}],
        }, {})
        repo, = client.summary()["repos"]
        self.assertIsNone(repo["error"])
        self.assertEqual(repo["runs"][0]["status"], "running")
        self.assertEqual(self.server.calls[-2:], [
            (REPO + "/actions/runs?limit=5", True), (REPO + "/actions/tasks?limit=5", True),
        ])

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
            # Each uncached auto summary probes the version once per selection.
            self.assertEqual(len(self.server.calls), 6)
            self.client.summary(force=True)
            self.assertEqual(len(self.server.calls), 12)
            clock.return_value = 30
            self.client.summary()
            self.assertEqual(len(self.server.calls), 18)
            self.path.write_text("replacement", encoding="ascii")
            self.client.summary()
            self.assertEqual(len(self.server.calls), 24)
            self.assertFalse(self.client.summary(["team/missing"])["reachable"])
            self.assertEqual(len(self.server.calls), 26)
            self.assertEqual([auth for path, auth in self.server.calls if path == VERSION],
                             [True, True, True, False, False])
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
