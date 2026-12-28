"""Headless checks for orbit-ctl's command line and orbitd wire format."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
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
        for subcommand in ("spawn", "send", "status", "summary", "board"):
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
        import tempfile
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
        import tempfile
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
