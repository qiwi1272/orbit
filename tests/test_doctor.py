"""Offline doctor checks using a private directory and stubbed integrations."""
from __future__ import annotations

from contextlib import ExitStack
import importlib.util
import sys
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import call, patch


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


doctor = sibling("orbit_doctor")
store = doctor.store
OFFLINE = {
    "db_integrity": "database", "db_permissions": "database", "stale_sessions": "sessions",
    "orphaned_worktrees": "worktrees", "harnesses": "harnesses", "shared_servers": "harnesses",
    "forgejo_token": "integrations", "lan_viewer_config": "integrations", "web_assets": "web",
    "module_shadowing": "installation",
}


class DoctorTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.path = self.root / "accounts.sqlite3"
        self.db = stack.enter_context(store.open_directory(self.path))
        self.token = self.root / "forgejo.token"
        self.token.touch(mode=0o600)
        stack.enter_context(patch.dict(os.environ, {
            "ORBIT_FORGEJO_TOKEN_FILE": str(self.token),
            "ORBIT_FORGEJO_URL": "http://127.0.0.1:3000",
            "ORBIT_LAN_VIEWER_URL": "http://127.0.0.1:8080",
        }, clear=True))
        self.probe = stack.enter_context(patch.object(doctor.harnesses, "probe_harnesses", return_value={
            "agy": "/bin/agy", "codex": "/bin/codex", "shell": "/bin/sh",
        }))
        self.shared_probe = stack.enter_context(patch.object(doctor.shared, "probe_codex_daemon", return_value={
            "available": True, "running": True, "status": "running", "error": None,
        }))
        self.forgejo = stack.enter_context(patch.object(doctor.forgejo, "ForgejoClient"))
        self.viewer = stack.enter_context(patch.object(doctor.lan_viewer, "LanViewerClient"))
        self.lib = self.root / "orbit_lib"
        self.lib.mkdir()
        self.web = self.root / "web"
        (self.web / "vendor").mkdir(parents=True)
        for name in ("index.html", "app.js", "app.css", "vendor/xterm.js",
                     "vendor/xterm.css", "vendor/addon-fit.js"):
            (self.web / name).write_text("/* local */", encoding="utf-8")

    def report(self, **options):
        options.setdefault("db_path", self.path)
        options.setdefault("web_root", self.web)
        options.setdefault("repo_root", self.root)
        return doctor.run_doctor(self.db, **options)

    def check(self, name, status, **options):
        report = self.report(**options)
        row, = [row for row in report["checks"] if row["id"] == name]
        self.assertEqual(row["status"], status, name)
        self.assertEqual(report["ok"], report["summary"]["fail"] == 0)
        if status != "ok":
            self.assertTrue(row["remediation"])
        return row["message"]

    def test_healthy_report_contract_and_read_only_connection(self):
        self.db.execute("PRAGMA query_only=ON")
        self.db.execute("BEGIN")
        before = self.db.total_changes
        report = self.report(active_session_ids=set())
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(self.db.total_changes, before)
        self.assertEqual(set(report), {"ok", "checked_at", "summary", "checks"})
        self.assertIs(report["ok"], True)
        self.assertIs(type(report["checked_at"]), int)
        self.assertEqual(report["summary"], {"ok": 10, "warn": 0, "fail": 0, "total": 10})
        self.assertEqual({row["id"]: row["category"] for row in report["checks"]}, OFFLINE)
        for row in report["checks"]:
            self.assertEqual(set(row), {"id", "category", "status", "message", "remediation"})
            self.assertEqual(row["status"], "ok")
            self.assertTrue(row["message"].strip())
            self.assertIsNone(row["remediation"])
        self.probe.assert_called_with()
        self.assertEqual(json.loads(json.dumps(report)), report)

    def test_defaults_use_packaged_assets_and_skip_optional_inputs(self):
        rows = {row["id"]: row for row in doctor.run_doctor(self.db)["checks"]}
        for name in ("db_permissions", "stale_sessions"):
            self.assertEqual(rows[name]["status"], "ok")
            self.assertIn("skipped", rows[name]["message"].lower())
        self.assertEqual(rows["web_assets"]["status"], "ok")
        self.assertEqual(rows["module_shadowing"]["status"], "ok")

    def test_module_shadowing_clean_root(self):
        (self.lib / "orbit_db.py").touch()
        (self.web / "orbit_db.py").touch()
        for directory in (self.root, self.lib):
            (directory / "helper.py").touch()
            (directory / "orbit_db.py.bak").touch()
        self.check("module_shadowing", "ok")

    def test_module_shadowing_reports_only_sorted_filenames_without_changes(self):
        names = ("orbit_worktrees.py", "orbit_auth.py")
        for name in names:
            (self.lib / name).touch()
            (self.root / name).write_text("# stale copy", encoding="utf-8")
        (self.root / "orbit_ctl.py").touch()
        report = self.report()
        row, = [row for row in report["checks"] if row["id"] == "module_shadowing"]
        self.assertFalse(report["ok"])
        self.assertEqual(row["status"], "fail")
        self.assertEqual(row["message"], "orbit_auth.py, orbit_worktrees.py")
        self.assertIn("remove", row["remediation"].lower())
        self.assertIn("re-extract", row["remediation"].lower())
        self.assertNotIn(str(self.root), json.dumps(report))
        self.assertNotIn(str(self.root), doctor.format_doctor_report(report))
        for name in names:
            self.assertEqual((self.root / name).read_text(encoding="utf-8"), "# stale copy")

    def test_module_shadowing_allows_distinct_root_entrypoints(self):
        (self.lib / "orbit_doctor.py").touch()
        for name in ("orbit_ctl.py", "orbit_hub.py", "orbit_workspace.py", "orbit_runtimes.py"):
            (self.root / name).touch()
        self.check("module_shadowing", "ok")

    def test_corrupt_database_does_not_cancel_other_checks(self):
        path = self.root / "corrupt.sqlite3"
        path.write_bytes(b"not a SQLite database")
        path.chmod(0o600)
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        report = doctor.run_doctor(db, db_path=path, web_root=self.web, active_session_ids=[])
        rows = {row["id"]: row["status"] for row in report["checks"]}
        self.assertFalse(report["ok"])
        self.assertEqual(set(rows), set(OFFLINE))
        self.assertEqual(rows["db_integrity"], "fail")
        self.assertEqual(rows["web_assets"], "ok")

    def test_disabled_pragmas_are_reported_without_enabling_them(self):
        for name in ("foreign_keys", "secure_delete"):
            with self.subTest(pragma=name):
                self.db.execute(f"PRAGMA {name}=OFF")
                self.assertIn(name, self.check("db_integrity", "fail"))
                self.assertEqual(self.db.execute(f"PRAGMA {name}").fetchone()[0], 0)
                self.db.execute(f"PRAGMA {name}=ON")

    def test_private_database_and_parent_required(self):
        for path, mode in ((self.path, 0o640), (self.root, 0o701)):
            with self.subTest(mode=mode):
                original = path.stat().st_mode & 0o777
                path.chmod(mode)
                self.check("db_permissions", "fail")
                self.assertEqual(path.stat().st_mode & 0o777, mode)
                path.chmod(original)
        self.check("db_permissions", "fail", db_path=self.root)
        self.check("db_permissions", "warn", db_path=self.root / "absent")

    def test_database_symlinks_including_parent_and_dangling_link(self):
        link = self.root / "link"
        for target in (self.path, self.root / "absent"):
            link.symlink_to(target)
            self.check("db_permissions", "fail", db_path=link)
            link.unlink()
        link.symlink_to(self.root, target_is_directory=True)
        self.check("db_permissions", "fail", db_path=link / self.path.name)

    def test_stale_sessions_count_only_unmatched_active_rows(self):
        pid = store.create_project(self.db, "test", str(self.root))["id"]
        states = ("starting", "running", "waiting", "idle", "exited", "error", "running")
        ids = [store.create_session(self.db, pid, state=state)["id"] for state in states]
        before = store.list_sessions(self.db)
        self.assertIn("3", self.check("stale_sessions", "warn", active_session_ids={ids[-1]}))
        self.assertIn("4", self.check("stale_sessions", "warn", active_session_ids=[]))
        self.check("stale_sessions", "ok", active_session_ids=ids)
        self.assertEqual(store.list_sessions(self.db), before)

    def test_worktrees_use_project_sessions_and_continue_past_invalid_roots(self):
        old = store.create_project(self.db, "old", str(self.root / "old"))
        store.update_project(self.db, old["id"], archived=True)
        bad = store.create_project(self.db, "gone", str(self.root / "gone"))
        current = store.create_project(self.db, "current", str(self.root))
        session = store.create_session(self.db, current["id"], state="running")
        rows = [{"orphaned": True}, {"orphaned": False}, {"orphaned": True}]
        with patch.object(doctor.worktrees, "list_worktrees",
                          side_effect=[ValueError("private-path"), rows]) as inspect:
            message = self.check("orphaned_worktrees", "warn")
        self.assertEqual(inspect.call_args_list, [
            call(bad["root_path"], sessions=[]), call(current["root_path"], sessions=[session]),
        ])
        self.assertIn("2", message)
        self.assertNotIn("private-path", message)

    def test_orphaned_worktrees_warn_even_when_all_projects_are_readable(self):
        store.create_project(self.db, "current", str(self.root))
        with patch.object(doctor.worktrees, "list_worktrees", return_value=[{"orphaned": True}]):
            self.assertIn("1 orphaned worktree", self.check("orphaned_worktrees", "warn"))

    def test_harness_availability(self):
        for missing, status in (("agy", "warn"), ("codex", "warn"), ("shell", "fail")):
            with self.subTest(missing=missing), patch.dict(self.probe.return_value, {missing: None}):
                self.assertIn(missing, self.check("harnesses", status).lower())

    def test_token_metadata_only(self):
        # Even an empty private file passes the metadata check.
        with patch.object(doctor.forgejo, "load_token") as load, \
                patch("os.open", wraps=os.open) as opened, patch("builtins.open", wraps=open) as files, \
                patch("io.open", wraps=open) as streams:
            self.check("forgejo_token", "ok")
            self.token.chmod(0o644)
            self.check("forgejo_token", "fail")
            self.assertEqual(self.token.stat().st_mode & 0o777, 0o644)
            self.token.unlink()
            self.check("forgejo_token", "warn")
            self.token.symlink_to(self.path)
            self.check("forgejo_token", "fail")
            self.token.unlink()
            self.token.mkdir(mode=0o700)
            self.check("forgejo_token", "fail")
        load.assert_not_called()
        for opened_file in opened.call_args_list + files.call_args_list + streams.call_args_list:
            self.assertNotEqual(str(opened_file.args[0]), str(self.token))

    def test_web_scan_never_opens_a_hard_link_to_a_private_file(self):
        alias = self.web / "extra.js"
        for private in (self.token, self.path):
            with self.subTest(file=private.name), patch("os.open", wraps=os.open) as opened:
                os.link(private, alias)
                self.check("web_assets", "fail")
                self.assertNotIn(str(alias), [str(item.args[0]) for item in opened.call_args_list])
                alias.unlink()

    def test_invalid_forgejo_configuration_does_not_leak_or_cancel_checks(self):
        os.environ["ORBIT_FORGEJO_URL"] = "https://private-user@localhost"
        self.check("forgejo_token", "fail")
        report = self.report(check_network=True)
        self.assertNotIn("private-user", json.dumps(report))
        self.forgejo.assert_not_called()
        self.viewer.return_value.summary.assert_called_once_with(force=True)

    def test_lan_config_shows_only_validated_origin(self):
        os.environ["ORBIT_LAN_VIEWER_URL"] = "http://127.0.0.1:8010/private-path"
        message = self.check("lan_viewer_config", "ok")
        self.assertIn("http://127.0.0.1:8010", message)
        self.assertNotIn("private-path", message)
        os.environ["ORBIT_LAN_VIEWER_URL"] = "http://private-user@127.0.0.1"
        self.check("lan_viewer_config", "fail")
        self.assertNotIn("private-user", json.dumps(self.report()))

    def test_web_requires_all_assets_but_does_not_audit_vendor_source(self):
        (self.web / "vendor/xterm.js").write_text("node.innerHTML = 'https://example.invalid'")
        self.check("web_assets", "ok")
        for path in [*self.web.glob("*.*"), *self.web.glob("vendor/*")]:
            with self.subTest(name=path.name):
                path.unlink()
                self.assertIn(path.name, self.check("web_assets", "fail"))
                path.touch()
        (self.web / "extra.js").symlink_to(self.token)
        self.check("web_assets", "fail")

    def test_web_scans_all_first_party_js_for_html_sinks(self):
        for sink in ("node.innerHTML", "node.outerHTML", "node.insertAdjacentHTML",
                     "document.write", "document . writeln", 'document["write"]'):
            with self.subTest(sink=sink):
                (self.web / "extra.js").write_text(sink, encoding="utf-8")
                self.assertIn("sink", self.check("web_assets", "fail"))

    def test_web_rejects_external_assets_and_imports(self):
        for suffix, source in (
            ("html", '<script src="//cdn.invalid/a"></script>'),
            ("html", '<img src="http://www.w3.org/2000/svg">'),
            ("js", 'fetch("HTTPS://example.invalid")'),
            ("js", 'new WebSocket("ws://example.invalid")'),
            ("js", 'new WebSocket("wss://example.invalid")'),
            ("css", 'body {background:url(//cdn.invalid/a)}'),
            ("css", '@import "local.css"'),
        ):
            with self.subTest(source=source):
                path = self.web / ("extra." + suffix)
                path.write_text(source, encoding="utf-8")
                self.assertIn("External", self.check("web_assets", "fail"))
                path.unlink()

    def test_offline_never_constructs_clients_or_opens_sockets(self):
        with patch("socket.socket") as socket:
            for options in ({}, {"check_network": False}):
                self.assertEqual(self.report(**options)["summary"]["total"], 10)
            socket.assert_not_called()
        self.forgejo.assert_not_called()
        self.viewer.assert_not_called()

    def test_opt_in_network_uses_existing_clients(self):
        self.forgejo.return_value.status.return_value = {"reachable": True}
        self.viewer.return_value.summary.return_value = {"reachable": True}
        report = self.report(check_network=True)
        self.assertEqual(report["summary"], {"ok": 12, "warn": 0, "fail": 0, "total": 12})
        self.assertEqual({row["id"] for row in report["checks"]} - OFFLINE.keys(),
                         {"forgejo_reachability", "lan_viewer_reachability"})
        self.forgejo.assert_called_once_with(**doctor.forgejo.load_config())
        self.viewer.assert_called_once_with(**doctor.lan_viewer.load_config())
        self.forgejo.return_value.status.assert_called_once_with()
        self.viewer.return_value.summary.assert_called_once_with(force=True)

    def test_network_failures_do_not_disclose_responses_or_exceptions(self):
        self.forgejo.return_value.status.side_effect = OSError("private-detail")
        self.viewer.return_value.summary.return_value = {"reachable": False, "error": "private-detail"}
        report = self.report(check_network=True)
        self.assertEqual(report["summary"]["warn"], 2)
        self.assertTrue(report["ok"])
        self.assertNotIn("private-detail", json.dumps(report))

    def test_format_includes_counts_messages_and_fixes(self):
        self.assertIn("[OK]", doctor.format_doctor_report(self.report()).splitlines()[0])
        self.token.unlink()
        self.path.chmod(0o644)
        report = self.report()
        output = doctor.format_doctor_report(report)
        for part in ("[FAIL]", "10 checks", "8 OK", "1 WARN", "1 FAIL"):
            self.assertIn(part, output.splitlines()[0])
        for row in report["checks"]:
            self.assertIn(f"[{row['status'].upper()}] {row['id']}", output)
            self.assertIn(row["message"], output)
            if row["remediation"]:
                self.assertIn(row["remediation"], output)

    def test_shared_servers_states(self):
        self.shared_probe.return_value = {"available": True, "running": False, "status": "stopped", "error": None}
        self.assertIn("not running", self.check("shared_servers", "warn"))
        self.probe.return_value = {"agy": "/bin/agy", "codex": None, "shell": "/bin/sh"}
        self.assertIn("skipped", self.check("shared_servers", "ok"))


if __name__ == "__main__":
    unittest.main()
