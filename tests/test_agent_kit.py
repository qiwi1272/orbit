"""Offline tests for coordinator briefings and local agent kit installation."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from orbit_lib import orbit_agent_kit as kit
import orbit_ctl


URL = "http://127.0.0.1:4780"
REMOTE = {"name": "dev", "url": "http://127.0.0.1:4781", "ssh_host": "user@192.168.1.20",
          "local_port": 4781, "remote_port": 4780}


class ContextTests(unittest.TestCase):
    def test_coordinator_context_and_commands_match_cli(self):
        env = {"ORBIT_SESSION_ID": "65", "ORBIT_GROUP_ID": "1", "ORBIT_CTL": "/src/orbit_ctl.py"}
        capabilities = {"daemon_id": "a" * 32, "version": "0.15.0", "role": "controller",
                        "bind_mode": "loopback", "features": ["fleet", "shared_servers"]}
        group = {"id": 6, "name": "Wave Ten", "project_id": 13}
        shared = {
            "codex": {"available": True, "running": True, "status": "running",
                      "cli_version": "1.0", "app_server_version": "1.0", "backend": "systemd"},
            "agy": {"available": False, "running": False, "status": "unavailable", "error": None},
            "capacity": {"mode": "shared", "headroom_workers": 3, "recommended_max_workers": 5,
                         "active_workers": 2, "mem_available_mb": 3000},
            "default_config": {"model": "example", "model_reasoning_effort": "high"},
            "profiles": [{"name": "quick", "model": "example"}], "warnings": ["Check RAM."],
        }
        ctx = kit.build_context(url=URL, env=env, capabilities=capabilities, group={"group": group},
                                shared=shared, remotes=[REMOTE, {"name": "other", "url": URL}])
        self.assertEqual(ctx["schema"], 1)
        self.assertTrue(ctx["reachable"])
        self.assertIsNone(ctx["error"])
        self.assertEqual(ctx["target"], dict(capabilities, url=URL, profile=None))
        self.assertEqual(ctx["session"], {"project_id": 13, "group_id": 6, "group_name": "Wave Ten",
                                          "session_id": 65, "orbit_ctl": env["ORBIT_CTL"]})
        self.assertEqual(ctx["shared"], shared)
        self.assertIsNone(ctx["remotes"][1]["ssh_command"])
        self.assertEqual(shlex.split(ctx["remotes"][0]["ssh_command"]),
                         ["ssh", "-N", "-o", "ExitOnForwardFailure=yes", "-L",
                          "127.0.0.1:4781:127.0.0.1:4780", "--", "user@192.168.1.20"])
        commands = ctx["commands"]
        self.assertEqual(commands["remote_context"], "orbit-ctl --profile dev context")
        self.assertNotIn("--effort", commands["spawn_codex_shared"])
        self.assertIn("--group 6 --session 65", commands["board_handoff"])
        parser = orbit_ctl.build_parser()
        parsed = {key: parser.parse_args(shlex.split(cmd)[1:]) for key, cmd in commands.items()
                  if key != "remote_context"}
        self.assertEqual(parsed["status"].group, 6)
        self.assertEqual(parsed["shared"].command, "shared")
        self.assertEqual(parsed["fleet"].command, "fleet")
        self.assertEqual(parsed["spawn_codex_shared"].harness, "codex")
        self.assertTrue(parsed["spawn_codex_shared"].worktree)
        self.assertEqual(parsed["board_handoff"].kind, "handoff")
        self.assertTrue(parsed["wait_handoffs"].distinct_sessions)
        self.assertEqual(json.loads(json.dumps(ctx)), ctx)
        report = kit.format_context(ctx)
        for text in ("reachable", "a" * 32, "Wave Ten", "Session 65", "codex=running",
                     "headroom=3", "quick", "Check RAM.", "user@192.168.1.20", *commands.values()):
            self.assertIn(text, report)
        self.assertLess(len(report.splitlines()), 25)

    def test_offline_environment_and_recovery(self):
        env = {"ORBIT_GROUP_ID": "6", "ORBIT_SESSION_ID": "65", "ORBIT_PROJECT_ID": "3",
               "ORBIT_CTL": "/opt/orbit ctl.py"}
        with patch.dict(os.environ, env, clear=True):
            ctx = kit.build_context(url=REMOTE["url"], profile="dev", reachable=False,
                                    error="Connection refused", remotes=[REMOTE])
        self.assertFalse(ctx["reachable"])
        self.assertEqual(ctx["session"], {"group_id": 6, "group_name": None, "project_id": 3,
                                          "session_id": 65, "orbit_ctl": "/opt/orbit ctl.py"})
        self.assertEqual(ctx["target"]["features"], [])
        self.assertIsNone(ctx["target"]["daemon_id"])
        self.assertEqual(ctx["shared"], {"codex": None, "agy": None, "capacity": None,
                                         "profiles": [], "default_config": None, "warnings": []})
        for cmd in ctx["commands"].values():
            self.assertTrue(cmd.startswith("orbit-ctl --profile dev "))
        self.assertIn("offline", kit.format_context(ctx))
        self.assertIn("Connection refused", kit.format_context(ctx))
        self.assertIn("--group 6 --session 65", ctx["commands"]["board_handoff"])

    def test_capabilities_fallback_group_aliases_and_missing_ids(self):
        shared = {"capacity": {"headroom_workers": 0}}
        ctx = kit.build_context(url=REMOTE["url"], capabilities={"shared_servers": shared},
                                group={"group_id": 4, "group_name": "Alpha", "project_id": "9"},
                                env={"ORBIT_SESSION_ID": "0"})
        self.assertEqual(ctx["shared"]["capacity"], shared["capacity"])
        self.assertEqual(ctx["session"]["group_id"], 4)
        self.assertEqual(ctx["session"]["group_name"], "Alpha")
        self.assertEqual(ctx["session"]["project_id"], 9)
        self.assertIsNone(ctx["session"]["session_id"])
        self.assertIn("--url " + REMOTE["url"], ctx["commands"]["shared"])
        self.assertIsNone(ctx["commands"]["remote_context"])
        ctx = kit.build_context(url=URL, env={"ORBIT_SESSION_ID": str(2**63), "ORBIT_GROUP_ID": "-2",
                                               "ORBIT_PROJECT_ID": "bad"})
        self.assertTrue(all(v is None for v in ctx["session"].values()))
        ctx = kit.build_context(url=URL, env={"ORBIT_SESSION_ID": "65"})
        self.assertIn("wait --session 65", ctx["commands"]["wait_handoffs"])

    def test_redacts_echoed_credentials_and_drops_untrusted_fields(self):
        token, other = "fake-auth-value", "second-private-value"
        env = {"ORBIT_TOKEN": token, "OTHER_API_KEY": other, "ORBIT_CTL": "/tmp/" + token}
        remote = dict(REMOTE, password="hidden-pass", notes="not-for-display",
                      token=token, ssh_command="ssh untrusted-command")
        shared = {"codex": {"status": "running", "token": token, "error": "Bearer header-value"},
                  "agy": {"error": {"nested": "private-diagnostic"}},
                  "capacity": {"headroom_workers": 2, "secret": "hidden-capacity"},
                  "profiles": [{"name": "safe", "password": "private-profile", "model": other}],
                  "default_config": {"api_key": other, "model": token},
                  "warnings": ["Cookie: sid=private-cookie", "retry " + token, "abcdef01" * 8,
                               "password='multi word pass'", "ORBIT_TOKEN", "hidden-pass"]}
        ctx = kit.build_context(url=URL, env=env, error="server echoed " + token, shared=shared,
                                capabilities={"role": other, "unknown": "discard-me",
                                              "features": ["fleet", token]},
                                group={"group_name": token}, remotes=[remote])
        self.assertEqual(set(ctx["remotes"][0]), set(REMOTE) | {"ssh_command"})
        self.assertEqual(ctx["shared"]["codex"]["status"], "running")
        self.assertEqual(ctx["shared"]["profiles"][0]["name"], "safe")
        self.assertEqual(remote["token"], token)
        self.assertTrue(ctx["error"])
        for text in (json.dumps(ctx), kit.format_context(ctx)):
            for value in (token, other, "ORBIT_TOKEN", "private-profile", "private-cookie",
                          "private-diagnostic", "header-value", "hidden-pass", "not-for-display",
                          "hidden-capacity", "multi word pass", "abcdef01" * 8, "untrusted-command",
                          "discard-me"):
                self.assertFalse(value in text, "Unexpected private value in coordinator briefing")

    def test_unsafe_urls_and_commands_are_not_forwarded(self):
        ctx = kit.build_context(url="http://user:fake-pass@localhost", env={},
                                remotes=[dict(REMOTE, url=URL + "?key=private-query",
                                              ssh_host="name@dev; echo unsafe")],
                                error="Authorization: Basic example-value", reachable=False)
        self.assertIsNone(ctx["remotes"][0]["ssh_command"])
        for value in ("fake-pass", "private-query", "unsafe", "example-value"):
            self.assertNotIn(value, json.dumps(ctx))

    def test_malformed_shared_metadata_keeps_recovery_hints_available(self):
        for shared in ("offline", {"profiles": 9}, {"profiles": [{"name": 3}, {}, None]}):
            ctx = kit.build_context(url=URL, env={}, capabilities={"shared_servers": shared})
            self.assertEqual(ctx["shared"]["profiles"], [])
            self.assertIn("orbit-ctl shared", kit.format_context(ctx))


class KitFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.source = self.base / "Orbit's source"
        self.ctl = self.source / "orbit_ctl.py"
        self.skill = self.source / "skills/orbit"
        self.files = {"SKILL.md": b"# Orbit\n", "references/cli.md": b"Usage\r\n",
                      "references/dev/steps.md": "Desktop ↔ dev".encode()}
        for key, data in self.files.items():
            file = self.skill / key
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
        (self.skill / "ignore.txt").write_bytes(b"excluded")
        self.ctl.write_text("raise AssertionError('must not be run')\n", encoding="utf-8")
        self.home = self.base / "home"
        self.bin = self.home / ".local/bin"
        self.launcher = self.bin / "orbit-ctl"
        self.targets = [self.home / parent / "skills/orbit" for parent in (".agents", ".codex")]
        self.agents = self.home / ".codex/AGENTS.md"
        self.options = dict(source_dir=self.source, bin_dir=self.bin, skill_dirs=self.targets,
                            agents_md_paths=[self.agents])

    def assertMode(self, path, mode):
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode, path)


class LauncherTests(KitFixture):
    def install(self, **kwargs):
        return kit.install_launcher(str(self.source), bin_dir=str(self.bin), **kwargs)

    def test_exact_launcher_dry_run_permissions_and_idempotence(self):
        expected = f'#!/usr/bin/env sh\nexec python3 -I {shlex.quote(str(self.ctl))} "$@"\n'.encode()
        info = dict(path=str(self.launcher), target=str(self.ctl), sha256=hashlib.sha256(expected).hexdigest())
        self.assertEqual(self.install(dry_run=True), dict(info, status="would_install"))
        self.assertFalse(self.home.exists())
        self.assertEqual(self.install(), dict(info, status="installed"))
        self.assertEqual(self.launcher.read_bytes(), expected)
        for path in (self.home, self.bin.parent, self.bin, self.launcher):
            self.assertMode(path, 0o700)
        with patch.object(kit.os, "replace", side_effect=AssertionError("unexpected rewrite")):
            self.assertEqual(self.install(), dict(info, status="unchanged"))
        self.launcher.chmod(0o600)
        self.assertEqual(self.install()["status"], "installed")
        self.assertMode(self.launcher, 0o700)

    def test_safe_atomic_replacement_and_cleanup(self):
        self.bin.mkdir(parents=True)
        original = self.base / "original"
        original.write_bytes(b"keep")
        os.link(original, self.launcher)
        with patch.object(kit.os, "replace", side_effect=OSError("failed")), self.assertRaises(OSError):
            self.install()
        self.assertEqual(list(self.bin.iterdir()), [self.launcher])
        self.assertEqual(self.launcher.read_bytes(), b"keep")
        with patch.object(kit.os, "open", wraps=os.open) as opened:
            self.install()
        self.assertTrue(all(call.args[1] & os.O_NOFOLLOW for call in opened.call_args_list))
        self.assertEqual(original.read_bytes(), b"keep")
        self.assertFalse(self.launcher.samefile(original))

    def test_missing_or_linked_ctl(self):
        self.ctl.unlink()
        with self.assertRaises(FileNotFoundError):
            self.install()
        self.ctl.symlink_to(self.skill / "SKILL.md")
        with self.assertRaises(PermissionError):
            self.install(dry_run=True)
        self.assertFalse(self.home.exists())

    def test_link_introduced_after_preview_is_refused(self):
        self.bin.mkdir(parents=True)
        original = self.ctl.read_bytes()
        sync = os.fsync

        def introduce_link(fd):
            sync(fd)
            self.launcher.symlink_to(self.ctl)

        with patch.object(kit.os, "fsync", side_effect=introduce_link), self.assertRaises(PermissionError):
            self.install()
        self.assertTrue(self.launcher.is_symlink())
        self.assertEqual(self.ctl.read_bytes(), original)
        self.assertEqual(list(self.bin.iterdir()), [self.launcher])

    def test_reject_launcher_and_parent_symlinks(self):
        outside = self.base / "outside"
        outside.mkdir()
        self.home.symlink_to(outside)
        with self.assertRaises(PermissionError):
            self.install()
        self.home.unlink()
        self.bin.mkdir(parents=True)
        self.launcher.symlink_to(outside / "missing")
        with self.assertRaises(PermissionError):
            self.install()
        self.assertTrue(self.launcher.is_symlink())
        self.assertEqual(list(outside.iterdir()), [])


class SkillTests(KitFixture):
    def install(self, **kwargs):
        return kit.install_skill(self.source, self.targets, **kwargs)

    def test_nested_files_hashes_and_stale_cleanup(self):
        preview = self.install(dry_run=True)
        self.assertFalse(self.home.exists())
        self.assertEqual(preview["source"], str(self.skill))
        self.assertEqual(preview["files"], {k: hashlib.sha256(v).hexdigest() for k, v in self.files.items()})
        for target, row in zip(self.targets, preview["targets"]):
            self.assertEqual(row, dict(path=str(target), status="would_install",
                                       written=sorted(self.files), removed=[]))
        result = self.install()
        self.assertEqual([r["status"] for r in result["targets"]], ["installed", "installed"])
        for target in self.targets:
            self.assertFalse((target / "ignore.txt").exists())
            for name, data in self.files.items():
                path = target / name
                self.assertEqual(path.read_bytes(), data)
                self.assertMode(path, 0o600)
                self.assertMode(path.parent, 0o700)
        one, two = self.targets
        (one / "references/stale.md").write_text("old")
        stale = one / ".old"
        os.link(self.ctl, stale)
        (one / "SKILL.md").write_text("wrong")
        (one / "references/cli.md").chmod(0o644)
        plan = self.install(dry_run=True)["targets"]
        self.assertEqual(plan[0]["removed"], [".old", "references/stale.md"])
        self.assertEqual(plan[0]["written"], ["SKILL.md", "references/cli.md"])
        self.assertEqual(plan[1], dict(path=str(two), status="unchanged", written=[], removed=[]))
        self.assertTrue(stale.exists())
        self.assertEqual((one / "SKILL.md").read_text(), "wrong")
        result = self.install()["targets"]
        self.assertEqual(result[0], dict(plan[0], status="installed"))
        self.assertFalse(stale.exists())
        self.assertFalse((one / "references/stale.md").exists())
        self.assertTrue(self.ctl.is_file())
        self.assertMode(one / "references/cli.md", 0o600)
        self.assertEqual([r["status"] for r in self.install()["targets"]], ["unchanged", "unchanged"])

    def test_refuses_links_anywhere_in_source_and_destination(self):
        outside = self.base / "outside"
        outside.mkdir()
        protected = outside / "protected.md"
        protected.write_bytes(b"safe")
        for name, dest in (("extra.md", protected), ("other", outside), ("references/link", protected)):
            link = self.skill / name
            link.symlink_to(dest)
            with self.subTest(source=name), self.assertRaises(PermissionError):
                self.install(dry_run=True)
            link.unlink()
        for name, dest in ((".", outside), ("SKILL.md", protected), ("references", outside),
                           ("references/stale.md", protected), (".hidden", outside / "missing")):
            link = self.targets[1] / name
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(dest)
            with self.subTest(target=name), self.assertRaises(PermissionError):
                self.install()
            self.assertTrue(link.is_symlink())
            self.assertFalse(self.targets[0].exists())
            link.unlink()
        self.assertEqual(list(outside.iterdir()), [protected])
        self.assertEqual(protected.read_bytes(), b"safe")

    def test_source_directory_links_traversal_and_overlaps(self):
        alias = self.base / "alias"
        alias.symlink_to(self.source)
        with self.assertRaises(PermissionError):
            kit.install_skill(alias, self.targets)
        for target in (self.home / ".." / "outside", self.skill, self.skill / "copy", self.source):
            with self.subTest(target=target), self.assertRaises(ValueError):
                kit.install_skill(self.source, [target])
        with self.assertRaises(ValueError):
            kit.install_skill(self.source, [self.home, self.targets[0]])
        self.assertFalse(self.home.exists())
        self.assertTrue(self.ctl.exists())

    def test_missing_entrypoint_special_file_and_directory_conflicts(self):
        target = self.targets[0]
        target.mkdir(parents=True)
        stale = target / "old.md"
        stale.write_bytes(b"old")
        conflict = target / "references"
        conflict.write_bytes(b"keep")
        with self.assertRaises(PermissionError):
            self.install()
        conflict.unlink()
        os.mkfifo(conflict)
        with self.assertRaises(PermissionError):
            self.install()
        conflict.unlink()
        (self.skill / "SKILL.md").unlink()
        with self.assertRaises(FileNotFoundError):
            self.install()
        self.assertEqual(stale.read_bytes(), b"old")
        self.assertFalse((target / "SKILL.md").exists())


class TriggerTests(KitFixture):
    def sync(self, **kwargs):
        return kit.sync_agents_md([self.agents], **kwargs)["targets"][0]["status"]

    def test_four_line_trigger_and_idempotence(self):
        self.assertEqual(self.sync(dry_run=True), "would_install")
        self.assertFalse(self.home.exists())
        self.assertEqual(self.sync(), "installed")
        self.assertMode(self.agents.parent, 0o700)
        self.assertMode(self.agents, 0o600)
        text = self.agents.read_text()
        lines = text.splitlines()
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[0], "<!-- orbit:coordinator:start -->")
        self.assertEqual(lines[-1], "<!-- orbit:coordinator:end -->")
        for required in ("ORBIT_DAEMON_URL", "local", "dev", "orbit-ctl context", "skill",
                         "when instructed", "--group", "--session", "Never spawn or kill peers"):
            self.assertIn(required, text)
        with patch.object(kit.os, "replace", side_effect=AssertionError("unexpected rewrite")):
            self.assertEqual(self.sync(), "unchanged")
            self.assertEqual(self.sync(dry_run=True), "unchanged")

    def test_append_and_replace_preserve_surrounding_bytes_verbatim(self):
        self.sync()
        block = self.agents.read_bytes().rstrip(b"\n")
        prefix = b"\xef\xbb\xbf# User\r\n\r\n  spaces   "
        suffix = b"\r\n\r\n# Tail\r\nend without newline  "
        self.agents.write_bytes(prefix)
        self.assertEqual(self.sync(dry_run=True), "would_update")
        self.assertEqual(self.agents.read_bytes(), prefix)
        self.assertEqual(self.sync(), "updated")
        self.assertEqual(self.agents.read_bytes(), prefix + b"\n" + block + b"\n")
        old = kit.MARKER_START.encode() + b"\r\nold content\r\n" + kit.MARKER_END.encode()
        self.agents.write_bytes(prefix + b"\r\n" + old + suffix)
        self.assertEqual(self.sync(), "updated")
        self.assertEqual(self.agents.read_bytes(), prefix + b"\r\n" + block + suffix)
        self.assertEqual(self.sync(), "unchanged")

    def test_malformed_or_duplicate_markers_do_not_discard_user_text(self):
        self.agents.parent.mkdir(parents=True)
        start, end = kit.MARKER_START, kit.MARKER_END
        for text in (start, end, end + start, start + end + "keep" + start + end):
            self.agents.write_text(text)
            with self.assertRaises(ValueError):
                self.sync()
            self.assertEqual(self.agents.read_text(), text)
            self.assertEqual(kit.verify_agent_kit(**self.options)["agents_md"][0]["status"], "outdated")

    def test_symlink_refusal_in_parent_and_file(self):
        self.home.symlink_to(self.base)
        with self.assertRaises(PermissionError):
            self.sync()
        self.home.unlink()
        self.agents.parent.mkdir(parents=True)
        self.agents.symlink_to(self.ctl)
        with self.assertRaises(PermissionError):
            self.sync()
        self.assertTrue(self.agents.is_symlink())
        self.assertNotIn(kit.MARKER_START, self.ctl.read_text())


class AgentKitTests(KitFixture):
    def test_overlaps_are_rejected_before_writes(self):
        for path in (self.ctl, self.skill / "AGENTS.md", self.launcher, self.launcher / "nested",
                     self.targets[0] / "rules", self.targets[0].parent):
            with self.subTest(path=path), self.assertRaises(ValueError):
                kit.install_agent_kit(**dict(self.options, agents_md_paths=[path]))
            self.assertFalse(self.home.exists())
        self.assertNotIn(kit.MARKER_START, self.ctl.read_text())

    def test_read_only_drift_report_and_repair(self):
        report = kit.verify_agent_kit(**self.options)
        self.assertFalse(report["ok"])
        self.assertEqual(report["launcher"]["status"], "missing")
        self.assertEqual(report["agents_md"][0]["status"], "missing")
        for row in report["skills"]:
            self.assertEqual(row["missing"], sorted(self.files))
            self.assertEqual(row["status"], "missing")
        self.assertFalse(self.home.exists())
        result = kit.install_agent_kit(**self.options)
        self.assertEqual(result["schema"], 1)
        self.assertFalse(result["dry_run"])
        self.assertEqual(result["source_dir"], str(self.source))
        self.assertTrue(kit.verify_agent_kit(**self.options)["ok"])
        self.launcher.chmod(0o644)
        target = self.targets[0]
        (target / "references/cli.md").unlink()
        (target / "obsolete").write_bytes(b"extra")
        (target / "SKILL.md").write_bytes(b"drift")
        self.agents.write_text(self.agents.read_text().replace("orbit-ctl context", "obsolete"))
        report = kit.verify_agent_kit(**self.options)
        self.assertFalse(report["ok"])
        self.assertEqual(report["launcher"]["status"], "outdated")
        self.assertEqual(report["agents_md"][0]["status"], "outdated")
        self.assertEqual(report["skills"][0], {"path": str(target), "status": "outdated",
                                               "missing": ["references/cli.md"], "extra": ["obsolete"],
                                               "outdated": ["SKILL.md"]})
        self.assertEqual(report["skills"][1]["status"], "ok")
        self.assertEqual((target / "SKILL.md").read_bytes(), b"drift")
        kit.install_agent_kit(**self.options)
        self.assertTrue(kit.verify_agent_kit(**self.options)["ok"])
        (target / "references").chmod(0o755)
        self.assertFalse(kit.verify_agent_kit(**self.options)["ok"])
        kit.install_agent_kit(**self.options)
        self.assertMode(target / "references", 0o700)
        self.assertTrue(kit.verify_agent_kit(**self.options)["ok"])

    def test_preflight_all_targets_and_skip_agents(self):
        self.agents.parent.mkdir(parents=True)
        self.agents.symlink_to(self.ctl)
        with self.assertRaises(PermissionError):
            kit.install_agent_kit(**self.options)
        self.assertFalse(self.bin.exists())
        self.assertFalse(self.targets[0].exists())
        result = kit.install_agent_kit(**self.options, update_agents_md=False)
        self.assertIsNone(result["agents_md"])
        self.assertTrue(self.agents.is_symlink())
        report = kit.verify_agent_kit(**dict(self.options, agents_md_paths=[]))
        self.assertEqual(report["agents_md"], [])
        self.assertTrue(report["ok"])

    def cli(self, *args, expected=0):
        result = subprocess.run(
            [sys.executable, "-I", "-B", self.source / "orbit_lib" / "orbit_agent_kit.py", *args],
            env={"HOME": str(self.home)}, cwd=self.base, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, expected, result.stderr)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout) if "--json" in args else result.stdout

    def test_isolated_cli_defaults_preview_install_status(self):
        (self.source / "orbit_lib").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(kit.__file__, self.source / "orbit_lib" / "orbit_agent_kit.py")
        initial = self.cli("status", "--json", expected=1)
        self.assertFalse(initial["ok"])
        preview = self.cli("install", "--dry-run", "--json")
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["launcher"]["status"], "would_install")
        self.assertFalse(self.home.exists())
        result = self.cli("install", "--json")
        self.assertEqual(result["launcher"]["status"], "installed")
        self.assertEqual(result["agents_md"]["targets"][0]["path"], str(self.agents))
        self.assertTrue(self.cli("status", "--json")["ok"])
        self.assertEqual(self.cli("--json"), self.cli("status", "--json"))
        self.assertIn(str(self.launcher), self.cli())

    def test_isolated_cli_explicit_locations_repeated_flags_and_safe_errors(self):
        (self.source / "orbit_lib").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(kit.__file__, self.source / "orbit_lib" / "orbit_agent_kit.py")
        extra = self.base / "rules/AGENTS.md"
        flags = ["--json", "--source-dir", self.source, "--bin-dir", self.bin,
                 "--skill-dir", self.targets[0], "--skill-dir", self.targets[1],
                 "--agents-md", self.agents, "--agents-md", extra]
        result = self.cli("install", "--no-agents-md", *flags)
        self.assertIsNone(result["agents_md"])
        self.assertFalse(self.agents.exists())
        self.assertTrue(self.cli("status", "--no-agents-md", *flags)["ok"])
        result = self.cli("install", *flags)
        self.assertEqual(len(result["agents_md"]["targets"]), 2)
        self.assertTrue(extra.is_file())
        self.assertEqual(len(result["skills"]["targets"]), 2)
        bad_path = self.home / "private-path"
        bad_path.symlink_to(extra)
        error = self.cli("install", *flags, "--agents-md", bad_path, expected=1)
        self.assertIn("error", error)
        self.assertNotIn("private-path", json.dumps(error))


if __name__ == "__main__":
    unittest.main()
