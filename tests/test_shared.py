"""Offline tests for shared-server operations, profile discovery and worker sizing."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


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


shared = sibling("orbit_shared")
EMPTY_CONFIG = {"model": None, "model_reasoning_effort": None}
PRIVATE = "/private/fixture"
RUNNING = json.dumps({
    "status": "running", "backend": "pid", "managedCodexPath": PRIVATE,
    "managedCodexVersion": "0.179.0", "socketPath": PRIVATE,
    "cliVersion": "0.180.0", "appServerVersion": "0.180.0-alpha.1",
})


def completed(stdout="", code=0):
    return subprocess.CompletedProcess([], code, stdout, stderr=PRIVATE)


class TemporaryHome(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.config = self.home / "config.toml"


class ProfileTests(TemporaryHome):
    def test_isolated_entry_point(self):
        result = subprocess.run([sys.executable, "-I", "-B", shared.__file__], cwd=self.home,
                                stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=5)
        self.assertEqual((result.stdout, result.stderr), (b"", b""))

    def test_profile_names(self):
        for name in ("a", "9.test_x-3", "a" * 64):
            self.assertEqual(shared.validate_profile_name(name), name)
        for name in (None, 3, [], "", ".", "..", "../x", "x/../y", "/x", "x\\y", ".x",
                     "-p", "--help", "two words", "x\n", "a" * 65, "é"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                shared.validate_profile_name(name)

    def test_only_top_level_strings_in_both_parsers(self):
        self.config.write_text(
            '# model = "comment"\n model = "gpt-6" # comment\n'
            "model_reasoning_effort = 'ultra'\n"
            'api_key = "omitted"\n[profiles.other]\nmodel = "nested"\n'
            'model_reasoning_effort = "high"\n', encoding="utf-8")
        for parser in (shared.tomllib, None):
            with self.subTest(parser=parser), patch.object(shared, "tomllib", parser):
                self.assertEqual(shared.read_codex_config_summary(self.config),
                                 {"model": "gpt-6", "model_reasoning_effort": "ultra"})

    def test_nested_strings_and_non_string_values_are_ignored(self):
        for text in ('[section]\nmodel = "nested"', '  [[tools]]\nmodel = "nested"',
                     'model = 42\nmodel_reasoning_effort = ["high"]',
                     'other = """\nmodel = "private"\n"""',
                     "other = '''\nmodel = \"private\"\n'''"):
            self.config.write_text(text, encoding="utf-8")
            for parser in (shared.tomllib, None):
                with self.subTest(text=text, parser=parser), patch.object(shared, "tomllib", parser):
                    self.assertEqual(shared.read_codex_config_summary(self.config), EMPTY_CONFIG)

    def test_credential_shaped_values_are_omitted_even_in_public_fields(self):
        self.config.write_text('model = "' + "a" * 64 + '"\nmodel_reasoning_effort = "Bearer fixture"',
                               encoding="utf-8")
        self.assertEqual(shared.read_codex_config_summary(self.config), EMPTY_CONFIG)
        self.config.write_text('model = "sk-fixture"\nmodel_reasoning_effort = "token=fixture"',
                               encoding="utf-8")
        self.assertEqual(shared.read_codex_config_summary(self.config), EMPTY_CONFIG)

    def test_unreadable_and_unsafe_config_files(self):
        self.assertEqual(shared.read_codex_config_summary(self.config), EMPTY_CONFIG)
        for data in (b'\xff', b'model = "unterminated'):
            self.config.write_bytes(data)
            self.assertEqual(shared.read_codex_config_summary(self.config), EMPTY_CONFIG)
        self.config.write_text('model = "private"', encoding="utf-8")
        link = self.home / "link.toml"
        link.symlink_to(self.config)
        pipe = self.home / "fifo.toml"
        os.mkfifo(pipe)
        for path in (link, pipe, self.home):
            with self.subTest(path=path):
                self.assertEqual(shared.read_codex_config_summary(path), EMPTY_CONFIG)

    def test_config_size_boundary_and_growth_after_stat(self):
        self.assertEqual(shared.MAX_CONFIG_BYTES, 64 * 1024)
        data = b'model = "small"\n#'.ljust(shared.MAX_CONFIG_BYTES, b"x")
        self.config.write_bytes(data)
        info = self.config.stat()
        self.assertEqual(shared.read_codex_config_summary(self.config)["model"], "small")
        self.config.write_bytes(data + b"x")
        self.assertEqual(shared.read_codex_config_summary(self.config), EMPTY_CONFIG)
        with patch.object(os, "fstat", return_value=info):
            self.assertEqual(shared.read_codex_config_summary(self.config), EMPTY_CONFIG)

    def test_profiles_are_sorted_and_limited_to_valid_regular_files(self):
        self.assertEqual(shared.list_codex_profiles(self.home / "missing"), [])
        for name in ("z.config.toml", "config.toml", "skip.toml", "-p.config.toml",
                     ".config.toml", "a b.config.toml", "a" * 65 + ".config.toml"):
            (self.home / name).write_text("model = 'gpt-6'", encoding="utf-8")
        (self.home / "a.dev.config.toml").write_text('model_reasoning_effort = "high"', encoding="utf-8")
        (self.home / "link.config.toml").symlink_to(self.config)
        (self.home / "dir.config.toml").mkdir()
        os.mkfifo(self.home / "fifo.config.toml")
        expected = [{"name": "a.dev", "model": None, "model_reasoning_effort": "high"},
                    {"name": "z", "model": "gpt-6", "model_reasoning_effort": None}]
        self.assertEqual(shared.list_codex_profiles(str(self.home)), expected)
        with patch.dict(os.environ, {"CODEX_HOME": str(self.home)}):
            self.assertEqual(shared.list_codex_profiles(), expected)
            self.assertEqual(shared.list_codex_profiles(self.home / "missing"), [])

    def test_default_codex_home(self):
        directory = self.home / ".codex"
        directory.mkdir()
        (directory / "quick.config.toml").touch()
        with patch.dict(os.environ, {"CODEX_HOME": ""}), \
                patch.object(Path, "home", return_value=self.home):
            self.assertEqual(shared.list_codex_profiles(), [{"name": "quick", **EMPTY_CONFIG}])


class ServerTests(unittest.TestCase):
    def test_codex_version_schema_and_invocation(self):
        runner = Mock(return_value=completed(RUNNING))
        with patch.dict(os.environ, {"ORBIT_TOKEN": "fixture", "OPENAI_API_KEY": "fixture"}):
            result = shared.probe_codex_daemon("/test/codex", timeout=1.5, runner=runner)
        self.assertEqual(result, {
            "available": True, "running": True, "status": "running", "cli_version": "0.180.0",
            "app_server_version": "0.180.0-alpha.1", "backend": "pid", "error": None,
        })
        args, options = runner.call_args
        self.assertEqual(args, (["/test/codex", "app-server", "daemon", "version"],))
        self.assertIs(options["shell"], False)
        self.assertEqual(options["timeout"], 1.5)
        self.assertEqual(options["stdin"], subprocess.DEVNULL)
        self.assertEqual(options["stderr"], subprocess.DEVNULL)
        self.assertNotIn("ORBIT_TOKEN", options["env"])
        self.assertNotIn("OPENAI_API_KEY", options["env"])

    def test_codex_stopped(self):
        output = json.dumps({"status": "stopped", "cli_version": "0.180.0", "socket_path": PRIVATE})
        result = shared.probe_codex_daemon(runner=Mock(return_value=completed(output.encode())))
        self.assertEqual(result, {
            "available": True, "running": False, "status": "stopped", "cli_version": "0.180.0",
            "app_server_version": None, "backend": None, "error": None,
        })

    def test_codex_malformed_or_private_output(self):
        for output in ("", PRIVATE, "null", "[]", "{}", '{"status":[]}', json.dumps({"status": PRIVATE})):
            with self.subTest(output=output):
                result = shared.probe_codex_daemon(runner=Mock(return_value=completed(output)))
                self.assertTrue(result["available"])
                self.assertFalse(result["running"])
                self.assertEqual(result["status"], "unknown")
                self.assertTrue(result["error"])
                self.assertNotIn(PRIVATE, json.dumps(result))
        output = json.dumps({"status": "running", "cliVersion": PRIVATE, "backend": PRIVATE,
                             "appServerVersion": PRIVATE, "error": PRIVATE, "token": "a" * 64})
        result = shared.probe_codex_daemon(runner=Mock(return_value=completed(output)))
        self.assertTrue(result["running"])
        for key in ("cli_version", "app_server_version", "backend", "error"):
            self.assertIsNone(result[key])
        self.assertNotIn(PRIVATE, json.dumps(result))
        self.assertNotIn("a" * 64, json.dumps(result))

    def test_agy_status(self):
        for output, expected in (("Status: active\n", "running"), ("AGY server is running", "running"),
                                 (b"running", "running"), ("Status: inactive", "inactive"),
                                 ("Running checks...\nStatus: inactive", "inactive"),
                                 ("Server is not running.", "inactive"), ("stopped", "inactive"),
                                 ("Status: " + PRIVATE, "unknown")):
            with self.subTest(output=output):
                runner = Mock(return_value=completed(output))
                result = shared.probe_agy_server("/test/agy", runner=runner)
                self.assertEqual(runner.call_args.args[0], ["/test/agy", "server", "status"])
                self.assertEqual(runner.call_args.kwargs["timeout"], 5.0)
                self.assertIs(runner.call_args.kwargs["shell"], False)
                self.assertTrue(result["available"])
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["running"], expected == "running")
                self.assertEqual(bool(result["error"]), expected == "unknown")
                self.assertNotIn(PRIVATE, json.dumps(result))

    def test_start_reprobes_instead_of_trusting_start_output(self):
        for start, args, probe, output in (
            (shared.start_codex_daemon, ["codex", "app-server", "daemon"], "version", RUNNING),
            (shared.start_agy_server, ["agy", "server"], "status", "Status: active"),
        ):
            with self.subTest(start=start):
                runner = Mock(side_effect=[completed(PRIVATE), completed(output)])
                result = start(args[0], timeout=3.5, runner=runner)
                self.assertTrue(result["running"])
                self.assertNotIn(PRIVATE, json.dumps(result))
                self.assertEqual([call.args[0] for call in runner.call_args_list],
                                 [args + ["start"], args + [probe]])
                self.assertEqual(runner.call_args_list[0].kwargs["stdout"], subprocess.DEVNULL)
                for call in runner.call_args_list:
                    self.assertEqual(call.kwargs["timeout"], 3.5)
                    self.assertIs(call.kwargs["shell"], False)

    def test_failures_are_sanitized_and_failed_starts_do_not_reprobe(self):
        for operation in (shared.probe_codex_daemon, shared.start_codex_daemon,
                          shared.probe_agy_server, shared.start_agy_server):
            for failure, status in (
                (FileNotFoundError(PRIVATE), "unavailable"),
                (PermissionError(PRIVATE), "unavailable"),
                (subprocess.TimeoutExpired(PRIVATE, 1, stderr=PRIVATE), "unknown"),
                (subprocess.CalledProcessError(1, PRIVATE, stderr=PRIVATE), "unknown"),
                (OSError(PRIVATE), "unknown"), (RuntimeError(PRIVATE), "unknown"),
                (completed(PRIVATE, code=1), "unknown"),
            ):
                with self.subTest(operation=operation, status=status):
                    runner = Mock(side_effect=[failure])
                    result = operation(PRIVATE, runner=runner)
                    self.assertEqual(runner.call_count, 1)
                    self.assertEqual(result["status"], status)
                    self.assertEqual(result["available"], status != "unavailable")
                    self.assertFalse(result["running"])
                    self.assertTrue(result["error"])
                    self.assertNotIn(PRIVATE, json.dumps(result))

    def test_default_runner_resolves_executable_and_handles_missing_binary(self):
        with patch.object(shared.harnesses, "resolve_executable", return_value="/test/codex") as resolve, \
                patch.object(subprocess, "run", return_value=completed(RUNNING)) as run:
            self.assertTrue(shared.probe_codex_daemon()["running"])
            resolve.assert_called_once_with("codex", None)
            self.assertEqual(run.call_args.args[0][0], "/test/codex")
            resolve.side_effect = ValueError(PRIVATE)
            for operation in (shared.start_codex_daemon, shared.start_agy_server):
                result = operation()
                self.assertFalse(result["available"])
                self.assertNotIn(PRIVATE, json.dumps(result))
            self.assertEqual(run.call_count, 1)


class CapacityTests(TemporaryHome):
    def test_reads_available_kib_only_and_rounds_down(self):
        path = self.home / "meminfo"
        path.write_bytes(b"MemTotal: 999999 kB\nMemFree: 1024 kB\nMemAvailable:   4095 kB\n")
        self.assertEqual(shared.read_available_memory_mb(str(path)), 3)
        path.write_bytes(b"MemAvailable:\t0 kB")
        self.assertEqual(shared.read_available_memory_mb(path), 0)

    def test_missing_or_invalid_meminfo(self):
        path = self.home / "meminfo"
        self.assertIsNone(shared.read_available_memory_mb(path))
        self.assertIsNone(shared.read_available_memory_mb(self.home))
        for data in (b"", b"MemFree: 8000 kB", b"MemAvailable: 8000 MB", b"MemAvailable: -1 kB",
                     b"MemAvailable: unknown kB", b"MemAvailable: 1024 kB extra"):
            path.write_bytes(data)
            with self.subTest(data=data):
                self.assertIsNone(shared.read_available_memory_mb(path))

    def test_shared_vs_embedded_and_dev_capacity(self):
        for mode, per_worker, maximum in (("shared", 150, 10), ("embedded", 380, 3)):
            with self.subTest(mode=mode):
                result = shared.estimate_worker_capacity(mem_available_mb=3548,
                                                         codex_shared=mode == "shared", active_workers=2)
                self.assertEqual(result, {
                    "mode": mode, "mem_available_mb": 3548, "host_headroom_mb": 2048,
                    "per_worker_mb": per_worker, "recommended_max_workers": maximum,
                    "active_workers": 2, "headroom_workers": maximum - 2,
                })
        dev = shared.estimate_worker_capacity(mem_available_mb=21 * 1024, active_workers=16)
        self.assertEqual(dev["recommended_max_workers"], 32)
        self.assertEqual(dev["headroom_workers"], 16)

    def test_unknown_low_or_exhausted_capacity(self):
        for available in (None, 0, 1024, 2048, 2197):
            with self.subTest(available=available):
                result = shared.estimate_worker_capacity(mem_available_mb=available, active_workers=-2)
                self.assertEqual(result["mem_available_mb"], available)
                self.assertEqual(result["active_workers"], 0)
                self.assertEqual(result["recommended_max_workers"], 0)
                self.assertEqual(result["headroom_workers"], 0)
        result = shared.estimate_worker_capacity(mem_available_mb=2198, active_workers=2)
        self.assertEqual(result["recommended_max_workers"], 1)
        self.assertEqual(result["headroom_workers"], 0)


class SummaryTests(TemporaryHome):
    def test_running_servers_and_discovered_config(self):
        self.config.write_text('model = "gpt-6"\nsecret = "omitted"', encoding="utf-8")
        (self.home / "fast.config.toml").write_text("model_reasoning_effort = 'low'", encoding="utf-8")
        runner = Mock(side_effect=[completed(RUNNING), completed("Status: active")])
        with patch.object(shared, "read_available_memory_mb", return_value=21 * 1024) as read, \
                patch.dict(os.environ, {"CODEX_HOME": str(self.home)}):
            result = shared.shared_server_summary(codex_bin="/test/codex", agy_bin="/test/agy",
                                                   active_workers=16, runner=runner)
        read.assert_called_once_with()
        self.assertEqual(set(result), {"checked_at", "codex", "agy", "default_config",
                                       "profiles", "capacity", "warnings"})
        self.assertIs(type(result["checked_at"]), int)
        self.assertEqual([call.args[0][0] for call in runner.call_args_list], ["/test/codex", "/test/agy"])
        self.assertTrue(result["codex"]["running"])
        self.assertTrue(result["agy"]["running"])
        self.assertEqual(result["default_config"], {"model": "gpt-6", "model_reasoning_effort": None})
        self.assertEqual(result["profiles"],
                         [{"name": "fast", "model": None, "model_reasoning_effort": "low"}])
        self.assertEqual(result["capacity"]["mode"], "shared")
        self.assertEqual(result["capacity"]["headroom_workers"], 16)
        self.assertEqual(result["warnings"], [])
        self.assertNotIn(PRIVATE, json.dumps(result))
        self.assertNotIn("omitted", json.dumps(result))

    def test_stopped_server_and_no_headroom_have_actionable_warnings(self):
        runner = Mock(side_effect=[completed('{"status":"stopped"}'), completed("Status: inactive")])
        with patch.object(shared, "read_available_memory_mb") as read:
            result = shared.shared_server_summary(codex_home=self.home, active_workers=1,
                                                   mem_available_mb=2428, runner=runner)
        read.assert_not_called()
        self.assertEqual(result["capacity"]["mode"], "embedded")
        self.assertEqual(result["capacity"]["headroom_workers"], 0)
        self.assertEqual(result["default_config"], EMPTY_CONFIG)
        self.assertEqual(result["profiles"], [])
        self.assertEqual(len(result["warnings"]), 2)
        self.assertIn("codex app-server daemon start", result["warnings"][0])
        self.assertIn("free RAM", result["warnings"][1])

    def test_missing_binaries_and_unknown_memory(self):
        runner = Mock(side_effect=FileNotFoundError)
        with patch.object(shared, "read_available_memory_mb", return_value=None):
            result = shared.shared_server_summary(codex_home=self.home, runner=runner)
        self.assertFalse(result["codex"]["available"])
        self.assertFalse(result["agy"]["available"])
        self.assertEqual(result["capacity"]["mode"], "embedded")
        self.assertEqual(result["capacity"]["headroom_workers"], 0)
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn("RAM", result["warnings"][0])


if __name__ == "__main__":
    unittest.main()
