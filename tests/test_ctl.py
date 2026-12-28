"""Headless checks for orbit-ctl's command line and orbitd wire format."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import orbit_ctl as ctl


BASE = "http://127.0.0.1:4780"
GROUP = {"group": {"id": 4, "project_id": 3, "use_worktrees": False, "coordinator_session_id": None},
         "sessions": [], "events": []}
SESSION = {"session": {"id": 9, "harness": "codex", "state": "running",
                       "group_id": 4, "title": "Build", "role": "worker"},
           "runtime": {"pid": 123, "state": "running", "seq": 2}}


class OrbitCtlTests(unittest.TestCase):
    def invoke(self, argv, *replies, env=None, success=True, human=False, expected=None):
        opener = Mock()
        opener.open.side_effect = [
            item if isinstance(item, Exception) else io.BytesIO(json.dumps(item).encode())
            for item in replies
        ]
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env or {}, clear=True), \
                patch.object(ctl.urllib.request, "build_opener", return_value=opener), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                code = ctl.main(argv if human else [*argv, "--json"])
            except SystemExit as exc:
                code = exc.code
        self.assertEqual(code == 0, success, err.getvalue())
        if success and not human:
            self.assertEqual(json.loads(out.getvalue()), replies[-1] if expected is None else expected)
        self.output = out.getvalue() + err.getvalue()
        return [call.args[0] for call in opener.open.call_args_list]

    def post_body(self, request, path):
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, BASE + path)
        self.assertEqual(request.get_header("Content-type"), "application/json; charset=utf-8")
        return json.loads(request.data)

    def test_isolated_help(self):
        script = Path(ctl.__file__).resolve()
        result = subprocess.run([sys.executable, "-I", "-B", str(script), "--help"],
                                cwd="/", env={}, capture_output=True, text=True, check=True)
        for subcommand in ("spawn", "send", "status", "summary", "board", "settings", "git-remotes", "files",
                           "cloud-batch", "hub-publish"):
            self.assertIn(subcommand, result.stdout)

    def test_status_environment_and_flag_precedence(self):
        env = {"ORBIT_DAEMON_URL": "http://127.0.0.1:5555/", "ORBIT_GROUP_ID": "4",
               "ORBIT_TOKEN": "fake-bearer"}
        request, = self.invoke(["status"], GROUP, env=env)
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.full_url, "http://127.0.0.1:5555/api/groups/4")
        self.assertEqual(request.get_header("Authorization"), "Bearer fake-bearer")
        self.assertNotIn("fake-bearer", self.output)
        request, = self.invoke(["status", "--url", BASE, "--group", "2", "--token", "other"],
                               GROUP, env=env)
        self.assertEqual(request.full_url, BASE + "/api/groups/2")
        self.assertEqual(request.get_header("Authorization"), "Bearer other")

    def test_status_project(self):
        request, = self.invoke(["status", "--project", "3"], {"sessions": []},
                               env={"ORBIT_GROUP_ID": "4"})
        self.assertEqual(request.full_url, BASE + "/api/sessions?project_id=3")
        self.assertIsNone(request.get_header("Authorization"))

    def test_spawn_resolves_project_and_preserves_prompt(self):
        lookup, spawn = self.invoke(
            ["spawn", "--harness", "codex", "--mode", "structured", "--title", "Build",
             "--prompt", "Check π\nthen report", "--model", "m", "--effort", "high"],
            GROUP, SESSION, env={"ORBIT_GROUP_ID": "4"})
        self.assertEqual(lookup.full_url, BASE + "/api/groups/4")
        body = self.post_body(spawn, "/api/sessions")
        expected = {"project_id": 3, "group_id": 4, "harness": "codex", "role": "worker",
                    "mode": "structured", "prompt": "Check π\nthen report", "title": "Build",
                    "model": "m", "effort": "high"}
        self.assertEqual({key: body[key] for key in expected}, expected)

    def test_spawn_shell_explicit_project_and_cwd(self):
        spawn, = self.invoke(
            ["spawn", "--harness", "shell", "--project", "3", "--cwd", "/tmp",
             "--role", "standalone", "--mode", "pty"], SESSION)
        body = self.post_body(spawn, "/api/sessions")
        self.assertEqual((body["harness"], body["role"], body["mode"], body["cwd"]),
                         ("shell", "standalone", "pty", "/tmp"))

    def test_coordinator_link_and_conflict(self):
        args = ["--group", "4", "spawn", "--harness", "agy", "--role", "coordinator"]
        linked = {"group": dict(GROUP["group"], coordinator_session_id=9)}
        lookup, spawn, recheck, link = self.invoke(args, GROUP, SESSION, GROUP, linked, expected=SESSION)
        self.assertEqual(self.post_body(spawn, "/api/sessions")["role"], "coordinator")
        for request in (lookup, recheck, link):
            self.assertEqual(request.full_url, BASE + "/api/groups/4")
        self.assertEqual(link.get_method(), "PATCH")
        self.assertEqual(json.loads(link.data), {"coordinator_session_id": 9})
        self.assertEqual(len(self.invoke(args, linked, success=False)), 1)

    def test_spawn_worktree_uses_existing_session_fields(self):
        path = "/tmp/repo/.orbit-worktrees/worker"
        with patch.object(ctl.groups, "WorktreeManager") as manager:
            manager.return_value.create_worktree.return_value = path
            project, spawn = self.invoke(
                ["spawn", "--harness", "agy", "--project", "3", "--prompt", "Go", "--worktree"],
                {"project": {"id": 3, "root_path": "/tmp/repo"}}, SESSION)
            self.assertEqual(project.full_url, BASE + "/api/projects/3")
            manager.return_value.create_worktree.assert_called_once()
        body = self.post_body(spawn, "/api/sessions")
        self.assertEqual((body["cwd"], body["worktree_path"]), (path, path))
        self.assertNotIn("worktree", body)
        self.assertNotIn("use_worktrees", body)

    def test_group_isolation_cleanup_only_on_definite_rejection(self):
        group = {"group": dict(GROUP["group"], use_worktrees=True)}
        project = {"project": {"id": 3, "root_path": "/tmp/repo"}}
        path = "/tmp/repo/.orbit-worktrees/worker"
        args = ["spawn", "--group", "4", "--harness", "agy"]
        refusal = HTTPError(BASE + "/api/sessions", 403, "Forbidden", {}, io.BytesIO(b"{}"))
        with patch.object(ctl.groups, "WorktreeManager") as manager:
            manager.return_value.create_worktree.return_value = path
            self.invoke(args, group, project, refusal, success=False)
            manager.return_value.remove_worktree.assert_called_once_with("/tmp/repo", path)
            manager.return_value.remove_worktree.reset_mock()
            self.invoke(args, group, project, TimeoutError("timeout"), success=False)
            manager.return_value.remove_worktree.assert_not_called()
            self.assertIn(path, self.output)

    def test_send_session_flags_and_shortcut(self):
        for args, submit in [(["9", "Go"], True),
                             (["--session", "9", "--prompt", "Go", "--no-submit"], False)]:
            with self.subTest(args=args):
                request, = self.invoke(["send", *args], {"session_id": 9, "bytes_written": 2})
                self.assertEqual(self.post_body(request, "/api/sessions/9/input"),
                                 {"text": "Go", "submit": submit})

    def test_send_dispatch(self):
        env = {"ORBIT_GROUP_ID": "4", "ORBIT_SESSION_ID": "7"}
        for target in ("all_workers", "coordinator"):
            with self.subTest(target=target):
                request, = self.invoke(["send", "--target", target, "--prompt", "Review"],
                                       {"group_id": 4, "results": []}, env=env)
                self.assertEqual(self.post_body(request, "/api/groups/4/dispatch"),
                                 {"target": target, "prompt": "Review", "submit": True,
                                  "sender_session_id": 7, "kind": "dispatch"})

    def test_summary_targets(self):
        env = {"ORBIT_GROUP_ID": "4", "ORBIT_SESSION_ID": "7"}
        for args in (["--session", "9", "--lines", "3"], ["9"]):
            request, = self.invoke(["summary", *args], SESSION, env=env)
            self.assertEqual(request.full_url, BASE + "/api/sessions/9")
        request, = self.invoke(["summary"], {"events": []}, env=env)
        self.assertEqual(request.full_url.split("?")[0], BASE + "/api/groups/4/events")

    def test_summary_runtime_lines_and_event_pagination(self):
        self.invoke(["summary", "9", "--lines", "2"], SESSION, human=True)
        self.assertEqual(self.output.splitlines(), ["#9 codex worker running  Build", "  pid = 123"])
        page = [{"id": i, "kind": "board", "summary": "old"} for i in range(1, 1001)]
        latest = {"id": 1001, "kind": "handoff", "session_id": 9, "summary": "Latest"}
        first, last = self.invoke(["summary", "--group", "4", "--lines", "1"],
                                  {"events": page}, {"events": [latest]}, human=True)
        self.assertEqual(first.full_url, BASE + "/api/groups/4/events?limit=1000")
        self.assertEqual(last.full_url, first.full_url + "&after_id=1000")
        self.assertEqual(self.output.strip(), "[1001 handoff #9] Latest")

    def test_late_attachment_inherits_group_from_session(self):
        lookup, post = self.invoke(["board", "Ready"], SESSION, {"event": {"id": 1}},
                                   env={"ORBIT_SESSION_ID": "9"})
        self.assertEqual(lookup.full_url, BASE + "/api/sessions/9")
        self.assertEqual(self.post_body(post, "/api/groups/4/events")["session_id"], 9)

    def test_board_cursor_and_posts(self):
        env = {"ORBIT_GROUP_ID": "4", "ORBIT_SESSION_ID": "7"}
        request, = self.invoke(["board", "--after-id", "8"], {"events": []}, env=env)
        self.assertEqual(request.full_url, BASE + "/api/groups/4/events?after_id=8")
        for args, kind in [(["Done"], "board"), (["--post", "Done", "--kind", "handoff"], "handoff")]:
            post, = self.invoke(["board", *args], {"event": {"id": 9}}, env=env)
            self.assertEqual(self.post_body(post, "/api/groups/4/events"),
                             {"session_id": 7, "kind": kind, "summary": "Done"})

    def test_invalid_arguments_never_reach_http(self):
        for args in (["send", "--session", "0", "--prompt", "Go"],
                     ["send", "--session", "9", "--target", "coordinator", "--prompt", "Go"],
                     ["spawn", "--harness", "other"], ["board", "--group", "-1"],
                     ["status", "--url", "http://example.org"]):
            with self.subTest(args=args):
                self.assertEqual(self.invoke(args, success=False), [])

    def test_http_error_is_nonzero_and_token_is_private(self):
        data = b'{"error":{"code":"forbidden","message":"Read only (fake-bearer)"}}'
        error = HTTPError(BASE + "/api/sessions", 403, "Forbidden", {}, io.BytesIO(data))
        self.invoke(["status"], error, env={"ORBIT_TOKEN": "fake-bearer"}, success=False)
        self.assertIn("Read only", self.output)
        self.assertNotIn("fake-bearer", self.output)

    def test_tail_and_kill_commands(self):
        tail_reply = {"session_id": 9, "state": "running", "seq": 12, "lines": 20, "text": "hello\nworld"}
        req, = self.invoke(["tail", "9", "--lines", "20", "--raw"], tail_reply, human=True)
        self.assertEqual(req.full_url, BASE + "/api/sessions/9/tail?lines=20&raw=1")
        self.assertEqual(self.output.strip(), "hello\nworld")

        kill_reply = {"session_id": 9, "state": "exited"}
        req, = self.invoke(["kill", "9", "--signal", "SIGINT"], kill_reply, human=True)
        self.assertEqual(self.post_body(req, "/api/sessions/9/kill"), {"signal": "SIGINT"})
        self.assertEqual(self.output.strip(), "#9 exited")

    def test_status_runtime_attaches_pid_and_seq(self):
        group_reply = {
            "group": {"id": 4, "project_id": 3, "name": "Wave", "status": "active",
                      "use_worktrees": False, "coordinator_session_id": None},
            "sessions": [{"id": 9, "harness": "codex", "role": "worker",
                          "state": "running", "title": "Build"}],
            "events": [],
        }
        reqs = self.invoke(["status", "--group", "4", "--runtime"], group_reply, SESSION, human=True)
        self.assertEqual(reqs[0].full_url, BASE + "/api/groups/4")
        self.assertEqual(reqs[1].full_url, BASE + "/api/sessions/9")
        self.assertIn("pid=123 seq=2 size=NonexNone", self.output)

    def test_wait_matches_distinct_sessions_and_times_out(self):
        events_1 = {"events": [
            {"id": 10, "kind": "info", "session_id": 9, "summary": "skip"},
            {"id": 11, "kind": "handoff", "session_id": 9, "summary": "W1 done"},
            {"id": 12, "kind": "handoff", "session_id": 9, "summary": "W1 dup"},
        ]}
        events_2 = {"events": [
            {"id": 13, "kind": "handoff", "session_id": 10, "summary": "W2 done"},
        ]}
        want = {
            "group_id": 4,
            "matched": [events_1["events"][1], events_2["events"][0]],
            "timed_out": False,
            "last_id": 13,
        }
        with patch.object(ctl.time, "sleep") as sleep_mock:
            reqs = self.invoke(
                ["wait", "--group", "4", "--kind", "handoff", "--after-id", "5",
                 "--count", "2", "--distinct-sessions", "--interval", "0.2", "--timeout", "10"],
                events_1, events_2, expected=want,
            )
            self.assertEqual(reqs[0].full_url, BASE + "/api/groups/4/events?after_id=5&limit=100")
            self.assertEqual(reqs[1].full_url, BASE + "/api/groups/4/events?after_id=12&limit=100")
            sleep_mock.assert_called_once()

        # Timeout exits with status 1 while emitting JSON
        with patch.object(ctl.time, "monotonic", side_effect=[0.0, 2.0]):
            self.invoke(
                ["wait", "--group", "4", "--kind", "handoff", "--timeout", "1", "--interval", "0.2"],
                {"events": []}, success=False,
                expected={"group_id": 4, "matched": [], "timed_out": True, "last_id": 0},
            )

    def test_worktrees_and_forgejo_commands(self):
        wt_reply = {
            "project_id": 1,
            "worktrees": [{
                "name": "wt-1", "branch": "orbit/wt-1", "short_sha": "abc1234",
                "ahead": 2, "behind": 0, "dirty": False, "orphaned": True,
                "session_id": None, "session_state": None,
            }],
        }
        req, = self.invoke(["worktrees", "--project", "1"], wt_reply, human=True)
        self.assertEqual(req.full_url, BASE + "/api/projects/1/worktrees")
        self.assertIn("orbit/wt-1", self.output)
        self.assertIn("orphaned", self.output)

        fg_reply = {
            "configured": True, "reachable": True, "base_url": "http://192.168.1.20:3000",
            "fetched_at": 1700000000,
            "repos": [{
                "repo": "owner/app", "ci_state": "success",
                "head": {"short_sha": "723617d"}, "open_prs": [{}],
            }],
        }
        req, = self.invoke(["forgejo", "--refresh"], fg_reply, human=True)
        self.assertEqual(req.full_url, BASE + "/api/forgejo/summary?refresh=1")
        self.assertIn("owner/app", self.output)
        self.assertIn("ci=success", self.output)

    def test_settings_default_show_and_effective_overrides(self):
        saved = {"forgejo_provider": "auto", "forgejo_repos": ["team/app", "team/lib"],
                 "default_harness": "shell", "use_mullvad_exclude": False}
        reply = {"schema": 1, "settings": saved, "effective": dict(saved, forgejo_provider="gitea"),
                 "overrides": ["forgejo_provider"], "path": "/tmp/settings.json"}
        for args, human in [(["settings"], False), (["settings", "show"], True)]:
            request, = self.invoke(args, reply, human=human)
            self.assertEqual(request.full_url, BASE + "/api/settings")
            self.assertEqual(request.get_method(), "GET")
            self.assertIsNone(request.data)
        self.assertIn("forgejo_provider = gitea", self.output)
        self.assertIn("environment override, saved = auto", self.output)
        self.assertIn("team/app, team/lib", self.output)
        self.assertIn("use_mullvad_exclude = no", self.output)

    def test_settings_set_wire_fields(self):
        fields = {
            "forgejo_url": "http://localhost:3000", "forgejo_repos": ["team/app", "team/lib"],
            "forgejo_provider": "forgejo", "forgejo_token_path": "/run/orbit/forgejo.token",
            "use_mullvad_exclude": True, "lan_viewer_url": "http://localhost:8080",
            "default_harness": "codex", "default_codex_profile": "review",
        }
        request, = self.invoke(
            ["--group", "4", "settings", "--session", "9", "set",
             "--forgejo-url", fields["forgejo_url"], "--forgejo-repos", "team/app, team/lib ",
             "--forgejo-provider", "forgejo", "--forgejo-token-path", fields["forgejo_token_path"],
             "--mullvad-exclude", "--lan-viewer-url", fields["lan_viewer_url"],
             "--default-harness", "codex", "--default-codex-profile", "review"],
            {"schema": 1, "settings": fields, "effective": fields, "overrides": []},
            env={"ORBIT_TOKEN": "test-auth"},
        )
        self.assertEqual(request.get_method(), "PATCH")
        self.assertEqual(request.full_url, BASE + "/api/settings")
        self.assertEqual(request.get_header("Content-type"), "application/json; charset=utf-8")
        self.assertEqual(json.loads(request.data), fields)
        self.assertNotIn("test-auth", self.output)

    def test_settings_set_preserves_omissions_empty_strings_and_false(self):
        for flags, expected in [
            (["--default-harness", "agy"], {"default_harness": "agy"}),
            (["--no-mullvad-exclude"], {"use_mullvad_exclude": False}),
            (["--forgejo-repos", "", "--default-codex-profile", "", "--forgejo-token-path", ""],
             {"forgejo_repos": [], "default_codex_profile": "", "forgejo_token_path": ""}),
        ]:
            with self.subTest(flags=flags):
                request, = self.invoke(["settings", "set", *flags], {"settings": expected})
                self.assertEqual(request.get_method(), "PATCH")
                self.assertEqual(json.loads(request.data), expected)

    def test_settings_invalid_updates_are_local_and_private(self):
        client = Mock()
        with self.assertRaisesRegex(ValueError, "at least one"):
            ctl.run(client, ctl.build_parser().parse_args(["settings", "set"]))
        client.request.assert_not_called()
        for flags in (
            ["--forgejo-token", "fictional"], ["--forgejo-token=fictional"], ["--token", "fictional"],
            ["--forgejo-token-path", "fictional"], ["--forgejo-url", "http://user:fictional@localhost"],
            ["--default-codex-profile", "token=fictional"], ["--forgejo-provider", "other"],
            ["--default-harness", "other"], ["--mullvad-exclude", "--no-mullvad-exclude"],
        ):
            with self.subTest(option=flags[0].split("=")[0]):
                self.assertEqual(self.invoke(["settings", "set", *flags], success=False), [])
                self.assertNotIn("fictional", self.output)
        self.assertEqual(self.invoke(["settings", "show", "--default-harness", "shell"], success=False), [])

    def test_project_reads_precedence_and_session_lookup(self):
        for command in ("git-remotes", "files", "worktrees"):
            with self.subTest(command=command):
                env = {"ORBIT_PROJECT_ID": "5", "ORBIT_SESSION_ID": "9"}
                request, = self.invoke([command, "--project", "3"], {}, env=env)
                self.assertEqual(request.full_url, BASE + f"/api/projects/3/{command}")
                request, = self.invoke([command, "--session", "8"], {}, env=env)
                self.assertEqual(request.full_url, BASE + f"/api/projects/5/{command}")
                for options, sid in [([], 9), (["--session", "8"], 8)]:
                    lookup, request = self.invoke([command, *options], {"session": {"project_id": 6}}, {},
                                                  env={"ORBIT_SESSION_ID": "9"})
                    self.assertEqual(lookup.full_url, BASE + f"/api/sessions/{sid}")
                    self.assertEqual(request.full_url, BASE + f"/api/projects/6/{command}")
                    self.assertEqual(request.get_method(), "GET")
                self.assertEqual(self.invoke([command], success=False), [])
                self.assertIn("--project", self.output)

    def test_git_remotes_selected_branch_and_human_summary(self):
        reply = {
            "project_id": 3, "branch": "topic/a+b", "current_branch": "local", "short_sha": "abc12345",
            "remote": "fork&one", "upstream": "fork&one/topic/a+b", "ahead": 1, "behind": 2,
            "remotes": [{"name": "fork&one", "fetch_url": "https://example.org/a/b.git",
                         "push_url": "ssh://example.org/a/b.git", "is_local_or_lan": False}],
            "unpushed_commits": [{"short_sha": "abc12345", "subject": "Fix the parser"}],
        }
        argv = ["git-remotes", "--project", "3", "--remote", "fork&one", "--branch", "topic/a+b"]
        for human in (False, True):
            request, = self.invoke(argv, reply, human=human)
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(request.full_url, BASE + "/api/projects/3/git-remotes?remote=fork%26one&branch=topic%2Fa%2Bb")
        for item in ("branch=local", "HEAD=abc12345", "upstream=fork&one/topic/a+b", "ahead=1", "behind=2",
                     "https://example.org/a/b.git", "push=ssh://example.org/a/b.git", "Fix the parser"):
            self.assertIn(item, self.output)

    def test_git_remotes_without_upstream(self):
        reply = {"project_id": 3, "branch": None, "short_sha": "abc12345", "upstream": None,
                 "remotes": [], "unpushed_commits": [], "ahead": 0, "behind": 0}
        request, = self.invoke(["git-remotes", "--project", "3"], reply, human=True)
        self.assertEqual(request.full_url, BASE + "/api/projects/3/git-remotes")
        self.assertIn("detached", self.output)
        self.assertIn("upstream=(none)", self.output)
        self.assertIn("Remotes (0)", self.output)
        self.assertNotIn("None", self.output)

        reply.update(current_branch="local", remote="origin", branch="main", remote_sha=None)
        request, = self.invoke(["git-remotes", "--project", "3", "--remote", "origin"], reply, human=True)
        self.assertEqual(request.full_url, BASE + "/api/projects/3/git-remotes?remote=origin")
        self.assertIn("branch=local", self.output)
        self.assertIn("target=origin/main (no local tracking ref)", self.output)

    def test_files_list_and_implicit_list(self):
        reply = {
            "project_id": 3, "worktree": "wt-1", "root": "/tmp/project", "path": "docs/a & b",
            "truncated": True, "entries": [
                {"name": "src", "kind": "dir", "size": 4096, "git_status": None},
                {"name": ".notes", "kind": "file", "size": 12, "git_status": "M"},
            ],
        }
        for action, human in [([], False), (["list"], True)]:
            request, = self.invoke(
                ["files", "--project", "3", *action, "--worktree", "wt-1", "--path", "docs/a & b",
                 "--hidden", "--limit", "2"], reply, human=human,
            )
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(request.full_url, BASE + "/api/projects/3/files?"
                             "path=docs%2Fa+%26+b&worktree=wt-1&include_hidden=1&limit=2")
        for item in ("worktree=wt-1", "docs/a & b", "[truncated]", "src", ".notes", "12 B", "M "):
            self.assertIn(item, self.output)
        self.assertNotIn(reply["root"], self.output)

    def test_files_preview_query_and_text(self):
        reply = {"project_id": 3, "worktree": "wt-2", "path": "src/π +#.py", "binary": False,
                 "size": 100, "lines": 2, "truncated": True, "content": "First\ntoken=[redacted]\n"}
        for human in (False, True):
            request, = self.invoke(
                ["files", "preview", "--project", "3", reply["path"], "--worktree", "wt-2",
                 "--max-bytes", "64", "--max-lines", "2"], reply, human=human,
            )
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(request.full_url, BASE + "/api/projects/3/file-preview?"
                             "path=src%2F%CF%80+%2B%23.py&worktree=wt-2&max_bytes=64&max_lines=2")
        self.assertIn("worktree=wt-2", self.output)
        self.assertIn("src/π +#.py", self.output)
        self.assertIn("[truncated]", self.output)
        self.assertTrue(self.output.endswith(reply["content"]))

    def test_files_preview_binary_and_session_fallback(self):
        reply = {"project_id": 3, "path": "image.bin", "binary": True, "size": 42,
                 "lines": 0, "content": None, "worktree": None, "truncated": False}
        lookup, request = self.invoke(
            ["files", "preview", "image.bin"], {"session": {"project_id": 3}}, reply,
            env={"ORBIT_SESSION_ID": "9"}, human=True,
        )
        self.assertEqual(lookup.full_url, BASE + "/api/sessions/9")
        self.assertEqual(request.full_url, BASE + "/api/projects/3/file-preview?path=image.bin")
        self.assertIn("image.bin", self.output)
        self.assertIn("binary", self.output)
        self.assertNotIn("None", self.output)

    def test_files_limits_and_actions_checked_before_lookup(self):
        for flags in (
            ["list", "--limit", "0"], ["--limit", "501"], ["list", "extra"],
            ["preview"], ["preview", ""], ["preview", "x", "--max-bytes", "262145"],
            ["preview", "x", "--max-lines", "2001"], ["preview", "x", "--max-lines", "-1"],
            ["preview", "x", "--path", "extra"], ["--hidden", "preview", "x"],
            ["list", "--max-bytes", "10"],
        ):
            with self.subTest(flags=flags):
                self.assertEqual(self.invoke(["files", *flags], env={"ORBIT_SESSION_ID": "9"},
                                             success=False), [])
        request, = self.invoke(["files", "preview", "x", "--project", "3",
                                "--max-bytes", "262144", "--max-lines", "2000"], {})
        self.assertEqual(request.full_url, BASE + "/api/projects/3/file-preview?path=x&max_bytes=262144&max_lines=2000")

    def test_sensitive_text_masked_in_human_and_json_output(self):
        replies = [
            (["settings"], {"settings": {}, "effective": {"forgejo_token": "fictional"}}),
            (["git-remotes"], {"project_id": 3, "branch": "main", "remotes": [
                {"name": "origin", "fetch_url": "https://user:fictional@example.org/repo?key=fictional"}],
                "unpushed_commits": [{"short_sha": "abc12345", "subject": "Update password=fictional"}]}),
            (["files", "preview", "x"], {"project_id": 3, "path": "x", "binary": False, "size": 42,
                                        "lines": 1, "content": "\x1b[31mtoken=fictional\x1b[0m test-auth"}),
        ]
        for argv, reply in replies:
            for prefix in ([], ["--json"]):
                with self.subTest(argv=argv, prefix=prefix):
                    self.invoke([*prefix, *argv], reply, env={"ORBIT_PROJECT_ID": "3", "ORBIT_TOKEN": "test-auth"},
                                human=True)
                    if prefix:
                        self.assertIsInstance(json.loads(self.output), dict)
                    self.assertNotIn("fictional", self.output)
                    self.assertNotIn("test-auth", self.output)
                    self.assertNotIn("\x1b", self.output)

    def test_project_read_errors_do_not_echo_credentials(self):
        body = b'{"error":{"message":"Preview blocked: password=fictional"}}'
        error = HTTPError(BASE + "/api/projects/3/file-preview", 403, "Forbidden", {}, io.BytesIO(body))
        self.invoke(["files", "preview", "x", "--project", "3"], error, success=False)
        self.assertIn("HTTP 403", self.output)
        self.assertNotIn("fictional", self.output)

    def test_cloud_batch_status(self):
        reply = {
            "schema": 1, "enabled": False, "runner_configured": False, "runner_name": None,
            "snapshot_dir_configured": True,
            "limits": {"max_budget_usd": 1.0, "max_gb": 100, "max_tasks": 32, "max_workers": 8},
        }
        request, = self.invoke(["cloud-batch", "status"], reply)
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.full_url, BASE + "/api/cloud-batch/status")
        self.invoke(["cloud-batch", "status"], reply, human=True)
        self.assertIn("dry-run only", self.output)
        self.assertIn("100 GB", self.output)
        self.invoke(["cloud-batch", "status"], dict(reply, enabled=True, runner_configured=True,
                                                    runner_name="runner.py"), human=True)
        self.assertIn("live runner ready", self.output)
        self.assertIn("runner.py", self.output)

    def test_cloud_batch_request_timeout_and_malformed_result(self):
        status_reply = {
            "schema": 1, "enabled": False, "runner_configured": False, "runner_name": None,
            "snapshot_dir_configured": True,
            "limits": {"max_budget_usd": 1.0, "max_gb": 100, "max_tasks": 32, "max_workers": 8},
        }
        run_reply = {
            "schema": 1, "provider": "cloud", "group_id": 4, "state": "done", "dry_run": True,
            "bucket": "free", "task_count": 1, "workers": 3, "snapshot_published": False,
            "results": [{"id": "a"}], "board_summary": "Done",
        }
        opener = Mock()
        opener.open.side_effect = [
            io.BytesIO(json.dumps(status_reply).encode()),
            io.BytesIO(json.dumps(run_reply).encode()),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "tasks.json"
            manifest.write_text(json.dumps([{"prompt": "Check timeout"}]), encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True), \
                    patch.object(ctl.urllib.request, "build_opener", return_value=opener), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(ctl.main(["cloud-batch", "status", "--json"]), 0)
                self.assertEqual(
                    ctl.main(["cloud-batch", "run", "--group", "4", "--manifest", str(manifest), "--json"]),
                    0,
                )
        self.assertEqual(opener.open.call_args_list[0].kwargs["timeout"], 15)
        self.assertEqual(opener.open.call_args_list[1].kwargs["timeout"], 150)

    def test_cloud_batch_dry_run_and_live_options(self):
        tasks = [{"id": "a", "title": "Review", "prompt": "Check π\nthen report", "kind": "review"}]
        reply = {
            "schema": 1, "provider": "cloud", "group_id": 4, "state": "dry_run", "dry_run": True,
            "bucket": "free", "task_count": 1, "workers": 3, "snapshot_published": False,
            "usage": {"estimated_usd": 0.01, "spent_usd": 0, "scanned_gb": 0},
            "results": [{"id": "a", "state": "dry_run", "summary": "Ready"}], "board_summary": "Plan ready",
        }
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "tasks.json"
            args = ["cloud-batch", "run", "--manifest", str(manifest)]
            # Neither a manifest nor an inherited group can authorize execution.
            manifest.write_text(json.dumps({"tasks": tasks, "dry_run": False, "total_budget_usd": 1,
                                            "publish_snapshot": True}), encoding="utf-8")
            self.assertEqual(self.invoke(args, env={"ORBIT_GROUP_ID": "9"}, success=False), [])
            request, = self.invoke([*args, "--group", "4"], reply, env={"ORBIT_GROUP_ID": "9"})
            self.assertEqual(self.post_body(request, "/api/groups/4/cloud-batch"), {
                "schema": 1, "provider": "cloud", "tasks": tasks, "bucket": "free", "dry_run": True,
                "total_budget_usd": 0.05, "max_gb": 25, "workers": 3, "post_board": True,
                "publish_snapshot": False, "snapshot_name": "cloud_batch_telemetry",
            })
            manifest.write_text(json.dumps(tasks, ensure_ascii=False), encoding="utf-8")
            request, = self.invoke(
                ["--group", "4", *args, "--bucket", "radar", "--budget-usd", "0.25", "--max-gb", "75",
                 "--workers", "8", "--live", "--no-board", "--publish-snapshot", "--snapshot-name", "usage"],
                dict(reply, state="done", dry_run=False, bucket="radar", snapshot_published=True,
                     results=[{"id": "a", "state": "done", "summary": "OK"}], board_summary="All done"),
                human=True,
            )
            self.assertEqual(self.post_body(request, "/api/groups/4/cloud-batch"), {
                "schema": 1, "provider": "cloud", "tasks": tasks, "bucket": "radar", "dry_run": False,
                "total_budget_usd": 0.25, "max_gb": 75, "workers": 8, "post_board": False,
                "publish_snapshot": True, "snapshot_name": "usage",
            })
            self.assertIn("All done", self.output)
            self.assertIn("radar", self.output)
            self.assertNotIn(tasks[0]["prompt"], self.output)

    def test_cloud_batch_bounds_checked_before_http(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "tasks.json"
            args = ["cloud-batch", "run", "--group", "4", "--manifest", str(manifest)]
            valid = b'[{"prompt":"Check"}]'.ljust(256 * 1024)
            manifest.write_bytes(valid)
            self.invoke(args, {"provider": "cloud", "state": "dry_run"})
            for flags in (["--budget-usd", "nan"], ["--budget-usd", "1.01"], ["--budget-usd", "0"],
                          ["--max-gb", "-1"], ["--max-gb", "101"], ["--workers", "0"], ["--workers", "9"],
                          ["--bucket", "unknown"]):
                with self.subTest(flags=flags):
                    self.assertEqual(self.invoke([*args, *flags], success=False), [])
            for raw in (valid + b" ", b"fictional", b"{}", b"[]", b'{"tasks":{}}', b"[null]",
                        b'[{"prompt":" "}]', b'[{"prompt":"Check","id":NaN}]',
                        json.dumps([{"prompt": "Check"}] * 33).encode()):
                with self.subTest(size=len(raw)):
                    manifest.write_bytes(raw)
                    self.assertEqual(self.invoke(args, success=False), [])
                    self.assertNotIn("fictional", self.output)

    def test_cloud_batch_redacts_results_and_fails_on_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "tasks.json"
            manifest.write_bytes(b'[{"prompt":"Check"}]')
            args = ["cloud-batch", "run", "--group", "4", "--manifest", str(manifest)]
            reply = {"provider": "cloud", "state": "error", "board_summary": "Failed token=fictional",
                     "results": [{"id": "a", "state": "error", "summary": "Bearer fictional",
                                  "api_key": "fictional"}]}
            for human in (False, True):
                with self.subTest(human=human):
                    self.invoke(args, reply, human=human, success=False)
                    self.assertNotIn("fictional", self.output)
                    self.assertIn("[redacted]", self.output)
                    if not human:
                        self.assertEqual(json.loads(self.output)["results"][0]["state"], "error")
            error = HTTPError(BASE, 403, "Forbidden", {},
                              io.BytesIO(b'{"error":{"message":"Disabled password=fictional"}}'))
            self.invoke([*args, "--live"], error, success=False)
            self.assertIn("HTTP 403", self.output)
            self.assertNotIn("fictional", self.output)

    def test_hub_publish_file_and_stdin_replace_locally(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "input.json"
            source.write_bytes(b'{"kind":"telemetry","api_key":"fictional","summary":"OK token=fictional"}')
            directory = Path(tmp) / "snapshots"
            target = directory / "usage.json"
            args = ["hub-publish", "--snapshot-dir", str(directory), "--name", "usage"]
            with patch.object(ctl, "Client") as client:
                self.assertEqual(self.invoke([*args, "--input", str(source), "--json"], human=True), [])
                client.assert_not_called()
            self.assertEqual(json.loads(self.output), {"ok": True, "name": "usage", "path": str(target),
                                                       "bytes": target.stat().st_size})
            self.assertEqual(json.loads(target.read_bytes()), {
                "schema": 1, "kind": "telemetry", "api_key": "[redacted]", "summary": "OK token=[redacted]",
            })
            with patch.object(sys, "stdin", io.StringIO('{"schema":1,"title":"Δ"}')), \
                    patch.object(os, "replace", wraps=os.replace) as replace:
                self.assertEqual(self.invoke(args, human=True), [])
            replace.assert_called_once()
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(target.read_bytes()), {"schema": 1, "title": "Δ"})
            self.assertEqual(list(directory.iterdir()), [target])
            self.assertIn(str(target), self.output)
            self.assertIn(f"{target.stat().st_size} bytes", self.output)

    def test_hub_publish_rejects_invalid_input_before_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "usage.json"
            target.write_bytes(b'{"schema":1}')
            args = ["hub-publish", "--snapshot-dir", tmp, "--name"]
            for name, raw in ((".usage", b"{}"), ("usage", b"[]"), ("usage", b'{"schema":2}'),
                              ("usage", b"fictional"), ("usage", b"{}".ljust(256 * 1024 + 1))):
                with self.subTest(name=name, size=len(raw)), patch.object(sys, "stdin", io.BytesIO(raw)):
                    self.assertEqual(self.invoke([*args, name], success=False), [])
                    self.assertNotIn("fictional", self.output)
                    self.assertEqual(target.read_bytes(), b'{"schema":1}')

    def test_lan_snapshot_and_restart_commands(self):
        lan_reply = {
            "configured": True, "reachable": True, "base_url": "http://192.168.1.20:8080",
            "fetched_at": 1700000000,
            "hosts": [{"name": "dev", "state": "ok"}],
            "venues": [{"name": "base", "state": "healthy"}],
            "error": None,
        }
        req, = self.invoke(["lan", "--refresh"], lan_reply, human=True)
        self.assertEqual(req.full_url, BASE + "/api/lan-viewer/summary?refresh=1")
        self.assertIn("host dev: ok", self.output)
        self.assertIn("venue base: healthy", self.output)

        snap_reply = {"group": {"id": 4}, "sessions": [], "handoffs": [], "markdown": "# Snapshot\n\nAll good.\n"}
        req, = self.invoke(["snapshot", "--group", "4", "--max-events", "10"], snap_reply, human=True)
        self.assertEqual(req.full_url, BASE + "/api/groups/4/snapshot?max_events=10")
        self.assertEqual(self.output.strip(), "# Snapshot\n\nAll good.")

        restart_reply = {"session": {"id": 22}, "runtime": {"pid": 999}, "replaced_session_id": 9, "cwd_fallback": True}
        req, = self.invoke(["restart", "9", "--no-resume"], restart_reply, human=True)
        self.assertEqual(self.post_body(req, "/api/sessions/9/restart"), {"resume": False})
        self.assertEqual(self.output.strip(), "Restarted #9 -> #22 (cwd fallback)")

    def test_health_and_digest_commands(self):
        health_reply = {
            "group_id": 4, "group_name": "astra-maxxing", "status": "active",
            "counts": {"total": 2, "running": 2, "exited": 0, "error": 0, "workers": 1, "coordinators": 1},
            "last_dispatch_id": 10, "handoffs_since_dispatch": 1, "pending_workers": [],
            "sessions": [{
                "session_id": 14, "title": "W4-A", "role": "worker", "harness": "codex",
                "mode": "pty", "state": "running", "pid": 123, "seq": 456,
                "has_handoff_since_dispatch": True, "last_event_kind": "handoff", "last_event_id": 11,
            }],
        }
        req, = self.invoke(["health", "--group", "4"], health_reply, human=True)
        self.assertEqual(req.full_url, BASE + "/api/groups/4/health")
        self.assertIn("handoffs=1", self.output)
        self.assertIn("[handoff]", self.output)

        events_reply = {
            "events": [
                {"id": 10, "kind": "dispatch", "session_id": 7, "summary": "Go"},
                {"id": 11, "kind": "handoff", "session_id": 14, "summary": "Done token=supersecret"},
            ]
        }
        expected = {
            "group_id": 4, "since_id": 10,
            "digest": "[#11 handoff s14] Done token=[redacted]",
        }
        req, = self.invoke(["digest", "--group", "4", "--since-id", "10", "--limit", "5"],
                           events_reply, expected=expected, human=True)
        self.assertEqual(req.full_url, BASE + "/api/groups/4/events?limit=1000")
        self.assertEqual(self.output.strip(), "[#11 handoff s14] Done token=[redacted]")

    def test_doctor_and_prune_commands(self):
        doc_reply = {
            "ok": True, "checked_at": 1700000000,
            "summary": {"ok": 1, "warn": 0, "fail": 0, "total": 1},
            "checks": [{"id": "db_integrity", "category": "database", "status": "ok",
                        "message": "integrity ok", "remediation": None}],
        }
        req, = self.invoke(["doctor", "--network"], doc_reply, human=True)
        self.assertEqual(req.full_url, BASE + "/api/doctor?network=1")
        self.assertIn("db_integrity", self.output)

        prune_reply = {
            "project_id": 1, "dry_run": False,
            "candidates": ["/tmp/wt-clean"], "removed": ["/tmp/wt-clean"], "skipped_dirty": [],
        }
        req, = self.invoke(["prune", "--project", "1", "--apply"], prune_reply, human=True)
        self.assertEqual(self.post_body(req, "/api/projects/1/worktrees/prune"), {"dry_run": False})
        self.assertIn("removed=1", self.output)

    def test_search_log_and_timeline_commands(self):
        search_reply = {
            "query": "wave 6", "total": 1, "projects": [], "groups": [], "sessions": [],
            "events": [{"id": 25, "kind": "handoff", "summary": "wave 6 ok"}],
        }
        req, = self.invoke(["search", "wave 6", "--group", "4", "--kinds", "events", "--limit", "5"],
                           search_reply, human=True)
        self.assertEqual(req.full_url, BASE + "/api/search?q=wave+6&limit=5&group_id=4&kinds=events")
        self.assertIn("wave 6 ok", self.output)

        log_reply = {"session_id": 30, "lines": 1, "truncated": False, "text": "hello log"}
        req, = self.invoke(["log", "30", "--lines", "10"], log_reply, human=True)
        self.assertEqual(req.full_url, BASE + "/api/sessions/30/log?lines=10")
        self.assertEqual(self.output.strip(), "hello log")

        tl_reply = {
            "group": {"id": 4, "name": "astra-maxxing"}, "active_count": 3,
            "event_counts_by_kind": {"handoff": 1}, "handoffs_by_session": {"30": 1},
            "entries": [{"type": "event", "id": 25, "kind": "handoff", "session_id": 30, "summary": "ready"}],
        }
        req, = self.invoke(["timeline", "--group", "4", "--limit", "20"], tl_reply, human=True)
        self.assertEqual(req.full_url, BASE + "/api/groups/4/timeline?limit=20")
        self.assertIn("astra-maxxing", self.output)
        self.assertIn("ready", self.output)

    def test_export_import_and_remotes_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "bundle.json"
            bundle = {
                "schema": 1, "exported_at": 1700000000, "orbit_version": "0.15.0",
                "accounts": [], "preferences": {}, "projects": [], "groups": [],
                "sessions": [], "events": [], "conversations": [],
            }
            expected_exp = {"exported": True, "path": str(out_path), "schema": 1}
            req, = self.invoke(["export", "--out", str(out_path)], bundle, expected=expected_exp, human=True)
            self.assertEqual(
                req.full_url,
                BASE + "/api/export?include_events=1&include_sessions=1&include_conversations=0&include_host_paths=0",
            )
            self.assertTrue(out_path.is_file())
            self.assertEqual(out_path.stat().st_mode & 0o077, 0)

            imp_reply = {
                "ok": True, "dry_run": True, "mode": "merge",
                "counts": {"projects": {"added": 0, "matched": 0}}, "warnings": [],
            }
            req, = self.invoke(
                ["import", "--file", str(out_path), "--remap", "/a=/b"],
                imp_reply, human=True,
            )
            self.assertEqual(
                self.post_body(req, "/api/import"),
                {"bundle": bundle, "mode": "merge", "remaps": [["/a", "/b"]], "dry_run": True},
            )
            self.assertIn("dry-run", self.output)

        rem_reply = {"current_host": "127.0.0.1:4780", "profiles": [{"name": "dev", "url": "http://127.0.0.1:4781"}]}
        req, = self.invoke(["remotes", "list"], rem_reply, human=True)
        self.assertEqual(req.full_url, BASE + "/api/remotes")
        self.assertIn("dev: http://127.0.0.1:4781", self.output)

    def test_wave8_shared_fleet_capabilities_and_codex_profile(self):
        shared_reply = {
            "checked_at": 1700000000,
            "codex": {"status": "running", "running": True},
            "agy": {"status": "inactive", "running": False},
            "default_config": {"model": "gpt-6.3-astra", "model_reasoning_effort": "ultra"},
            "profiles": [{"name": "fast", "model": "gpt-6.3-astra", "model_reasoning_effort": "high"}],
            "capacity": {"mode": "shared", "active_workers": 3, "recommended_max_workers": 32,
                         "per_worker_mb": 150, "mem_available_mb": 16000},
            "warnings": [],
        }
        req, = self.invoke(["shared"], shared_reply, human=True)
        self.assertEqual(req.full_url, BASE + "/api/shared-servers")
        self.assertIn("codex=running", self.output)
        self.assertIn("-p fast", self.output)

        start_reply = {"harness": "codex", "result": {"running": True, "status": "running"}, "summary": shared_reply}
        req, = self.invoke(["shared", "--start", "codex"], start_reply, human=True)
        self.assertEqual(self.post_body(req, "/api/shared-servers/start"), {"harness": "codex"})
        self.assertIn("Started codex shared server (running)", self.output)

        fleet_reply = {
            "schema": 1, "totals": {"daemons_online": 1, "daemons_total": 2, "active_sessions": 3},
            "daemons": [{"name": "local", "reachable": True, "version": "0.15.0", "active_sessions": 3, "url": ""}],
        }
        req, = self.invoke(["fleet", "--refresh"], fleet_reply, human=True)
        self.assertEqual(req.full_url, BASE + "/api/fleet?refresh=1")
        self.assertIn("1/2 online", self.output)

        caps_reply = {
            "schema": 1, "daemon_id": "a" * 32, "version": "0.15.0", "bind_mode": "loopback",
            "role": "controller", "bundle_schema": 1, "active_sessions": 3, "features": ["fleet", "shared_servers"],
        }
        req, = self.invoke(["capabilities"], caps_reply, human=True)
        self.assertEqual(req.full_url, BASE + "/api/capabilities")
        self.assertIn("fleet,shared_servers", self.output)

        req, = self.invoke(
            ["spawn", "--project", "1", "--harness", "codex", "--codex-profile", "fast"],
            {"session": {"id": 9, "harness": "codex", "role": "standalone", "state": "running", "title": ""}},
        )
        self.assertEqual(self.post_body(req, "/api/sessions")["profile"], "fast")

    def test_wave10_context_and_install_kit(self):
        caps_reply = {
            "schema": 1, "daemon_id": "a" * 32, "version": "0.15.0", "bind_mode": "loopback",
            "role": "controller", "bundle_schema": 1, "active_sessions": 2, "features": ["shared_servers"],
        }
        shared_reply = {
            "codex": {"status": "running", "running": True},
            "agy": {"status": "inactive", "running": False},
            "default_config": {"model": "gpt-6.3-astra", "model_reasoning_effort": "ultra"},
            "profiles": [],
            "capacity": {"mode": "shared", "active_workers": 2, "headroom_workers": 14},
            "warnings": [],
        }
        remotes_list = [{"name": "dev", "url": "http://127.0.0.1:4781",
                         "ssh_host": "user@192.168.1.20", "local_port": 4781, "remote_port": 4780}]
        rem_mod = ctl.groups.sibling("orbit_remotes")
        with patch.object(rem_mod, "load_profiles", return_value=remotes_list):
            # Also patch sibling lookup inside _context so load_profiles returns fixture data.
            real_sibling = ctl.groups.sibling
            def fake_sibling(name):
                return rem_mod if name == "orbit_remotes" else real_sibling(name)
            with patch.object(ctl.groups, "sibling", side_effect=fake_sibling):
                out, err = io.StringIO(), io.StringIO()
                opener = Mock()
                opener.open.side_effect = [
                    io.BytesIO(json.dumps(caps_reply).encode()),
                    io.BytesIO(json.dumps(shared_reply).encode()),
                    io.BytesIO(json.dumps(GROUP).encode()),
                ]
                with patch.dict(os.environ, {
                    "ORBIT_GROUP_ID": "4", "ORBIT_SESSION_ID": "9", "ORBIT_TOKEN": "super-secret",
                }, clear=True), patch.object(ctl.urllib.request, "build_opener", return_value=opener), \
                        redirect_stdout(out), redirect_stderr(err):
                    code = ctl.main(["context", "--json"])
                self.assertEqual(code, 0, err.getvalue())
                payload = json.loads(out.getvalue())
                self.assertTrue(payload["reachable"])
                self.assertEqual(payload["session"]["group_id"], 4)
                self.assertEqual(payload["session"]["session_id"], 9)
                self.assertEqual(payload["commands"]["remote_context"], "orbit-ctl --profile dev context")
                self.assertNotIn("super-secret", out.getvalue())

                out, err = io.StringIO(), io.StringIO()
                opener.open.side_effect = OSError("connection refused")
                with patch.dict(os.environ, {}, clear=True), \
                        patch.object(ctl.urllib.request, "build_opener", return_value=opener), \
                        redirect_stdout(out), redirect_stderr(err):
                    code = ctl.main(["context"])
                self.assertEqual(code, 0, err.getvalue())
                self.assertIn("[offline]", out.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bin_dir = base / "bin"
            s1, s2 = base / "s1", base / "s2"
            agents = base / "AGENTS.md"
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = ctl.main([
                    "install-kit", "--dry-run", "--json",
                    "--bin-dir", str(bin_dir), "--skill-dir", str(s1), "--skill-dir", str(s2),
                    "--agents-md", str(agents),
                ])
            self.assertEqual(code, 0, err.getvalue())
            dry = json.loads(out.getvalue())
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["launcher"]["status"], "would_install")

            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = ctl.main([
                    "install-kit", "--status", "--json",
                    "--bin-dir", str(bin_dir), "--skill-dir", str(s1), "--skill-dir", str(s2),
                    "--agents-md", str(agents),
                ])
            self.assertEqual(code, 1)
            status = json.loads(out.getvalue())
            self.assertFalse(status["ok"])
            self.assertEqual(status["launcher"]["status"], "missing")
