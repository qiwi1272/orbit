"""Offline coordinator tests. Runners and databases live in temporary directories."""
from __future__ import annotations

from contextlib import ExitStack
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


MODULE = Path(__file__).resolve().parents[1] / "orbit_lib" / "orbit_cloud_batch.py"
spec = importlib.util.spec_from_file_location("orbit_cloud_batch", MODULE)
cloud = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cloud)
store = cloud.store


class ConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "cloud-batch.json"

    def write(self, data):
        self.path.write_text(data, encoding="utf-8")
        self.path.chmod(0o600)

    def test_missing_is_off_and_status_has_only_public_fields(self):
        with patch.object(cloud, "DEFAULT_CONFIG_PATH", self.path):
            config = cloud.load_cloud_batch_config(env={})
        self.assertFalse(self.path.exists())
        self.assertEqual(cloud.cloud_batch_status(config), {
            "schema": 1, "enabled": False, "runner_configured": False,
            "snapshot_dir_configured": False, "runner_name": None,
            "limits": {"default_budget_usd": 0.05, "max_budget_usd": 1.0,
                       "default_max_gb": 25.0, "max_gb": 100.0, "max_tasks": 32,
                       "default_workers": 3, "max_workers": 8, "max_board_summary_chars": 1200},
        })

    def test_private_file_and_environment_precedence(self):
        self.write('{"schema":1,"enabled":true,"runner":"/opt/bin/plan.py"}')
        env = {"ORBIT_CLOUD_BATCH_CONFIG": str(self.path)}
        config = cloud.load_cloud_batch_config(env=env)
        self.assertTrue(config["enabled"])
        self.assertEqual(config["runner"], "/opt/bin/plan.py")
        env.update(ORBIT_CLOUD_BATCH_ENABLED="off", ORBIT_CLOUD_BATCH_PYTHON=sys.executable,
                   ORBIT_CLOUD_BATCH_RUNNER=str(self.root / "run.py"),
                   ORBIT_CLOUD_BATCH_SNAPSHOT_DIR=str(self.root / "out"))
        config = cloud.load_cloud_batch_config(env=env)
        self.assertEqual(config, {"enabled": False, "runner": str(self.root / "run.py"),
                                  "python": sys.executable, "snapshot_dir": str(self.root / "out")})
        status = cloud.cloud_batch_status(config)
        self.assertTrue(status["runner_configured"] and status["snapshot_dir_configured"])
        self.assertEqual(status["runner_name"], "run.py")
        self.assertNotIn("/", json.dumps(status))
        env["ORBIT_CLOUD_BATCH_ENABLED"] = "1"
        self.assertTrue(cloud.load_cloud_batch_config(env=env)["enabled"])

    def test_owner_only_regular_config_and_no_symlinks(self):
        self.write("{}")
        for file_mode, dir_mode in ((0o640, 0o700), (0o700, 0o700), (0o600, 0o755)):
            self.path.chmod(file_mode)
            self.root.chmod(dir_mode)
            with self.subTest(file_mode=file_mode, dir_mode=dir_mode), self.assertRaises(PermissionError):
                cloud.load_cloud_batch_config(self.path, {})
        self.root.chmod(0o700)
        with patch("os.geteuid", return_value=os.geteuid() + 1), self.assertRaises(PermissionError):
            cloud.load_cloud_batch_config(self.path, {})
        link = self.root / "link"
        link.symlink_to(self.path)
        alias = self.root / "alias"
        alias.symlink_to(self.root)
        pipe = self.root / "pipe"
        os.mkfifo(pipe, 0o600)
        for path in (link, alias / self.path.name, pipe, self.root):
            with self.subTest(kind=path.name), self.assertRaises(PermissionError):
                cloud.load_cloud_batch_config(path, {})

    def test_reject_bad_config_including_hidden_and_overridden_fields(self):
        for data in ("{", "null", "[]", '{"schema":true}', '{"enabled":"false"}',
                     '{"enabled":true,"enabled":false}', '{"runner":"~/plan.py"}',
                     '{"runner":"/opt/google.env"}', '{"python":"/opt/key.pem"}',
                     '{"snapshot_dir":"/opt/gcp-sa.json"}', '{"api_key":"sample"}',
                     '{"runner":{"token":"sample"}}', '{"unrecognized":1}', " " * 65537):
            self.write(data)
            with self.subTest(data=data[:40]), self.assertRaises(ValueError) as cm:
                cloud.load_cloud_batch_config(self.path, {"ORBIT_CLOUD_BATCH_RUNNER": "/opt/run.py"})
            self.assertNotIn("sample", str(cm.exception))
        self.write("{}")
        for key, value in (("ENABLED", "maybe"), ("RUNNER", "relative"), ("PYTHON", "/opt/auth.key"),
                           ("SNAPSHOT_DIR", "/tmp/../private"), ("CONFIG", str(self.root / ".env"))):
            with self.subTest(key=key), self.assertRaises(ValueError):
                cloud.load_cloud_batch_config(env={"ORBIT_CLOUD_BATCH_CONFIG": str(self.path),
                                                   "ORBIT_CLOUD_BATCH_" + key: value})


class RequestTests(unittest.TestCase):
    def test_defaults_and_boundaries(self):
        task = {"prompt": "Review", "title": "One", "model": "sample", "kind": "report"}
        request = cloud.validate_cloud_batch_request({"tasks": [task]})
        self.assertEqual(request, {
            "schema": 1, "provider": "cloud", "tasks": [{"id": "task-1", **task}],
            "bucket": "free", "dry_run": True, "total_budget_usd": 0.05, "max_gb": 25.0,
            "workers": 3, "post_board": True, "publish_snapshot": False,
            "snapshot_name": "cloud_batch_telemetry",
        })
        self.assertNotIn("id", task)
        for bucket in ("free", "enterprise", "radar"):
            payload = {"tasks": [task] * 32, "workers": 8, "bucket": bucket,
                       "snapshot_name": "x" * 64, "max_gb": 100, "total_budget_usd": 1}
            self.assertEqual(cloud.validate_cloud_batch_request(payload)["tasks"][-1]["id"], "task-32")

    def test_invalid_fields_and_caps(self):
        bad_numbers = (0, -1, True, False, "0.01", None, float("nan"), float("inf"), 10 ** 500)
        bad = {
            "total_budget_usd": (*bad_numbers, 1.00001), "max_gb": (*bad_numbers, 100.001),
            "workers": (0, 9, True, 1.0, "3"), "provider": ("local", None),
            "schema": (True, 1.0, 2, "1"), "bucket": ("paid", [], None),
            "dry_run": (1, None, "false"), "post_board": (0,), "publish_snapshot": ("yes",),
            "snapshot_name": ("", "..", "../x", ".bad", "a/b", "x\n", "x" * 65, 1),
            "runner": ("/opt/test",),
        }
        for key, values in bad.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    cloud.validate_cloud_batch_request({"tasks": [{"prompt": "Go"}], key: value})

    def test_invalid_requests_and_tasks(self):
        task = {"prompt": "Go"}
        for payload in (None, [], {}):
            with self.assertRaises(ValueError):
                cloud.validate_cloud_batch_request(payload)
        for tasks in (None, (), [], [task] * 33, ["Go"], [{}], [{"prompt": 1}], [{"prompt": " \n"}],
                      [{"prompt": "\x00"}], [{"prompt": "\ud800"}], [{**task, "id": ""}],
                      [{**task, "model": []}], [{**task, "args": []}], [task, {**task, "id": "task-1"}]):
            with self.subTest(tasks=tasks), self.assertRaises(ValueError):
                cloud.validate_cloud_batch_request({"tasks": tasks})

    def test_secret_keys_values_and_filenames_rejected_and_redacted(self):
        for marker in ("PRIVATE_KEY", "private-key", "api key", "API_KEY", "SeCrEt", "ORBIT_TOKEN",
                       "google.env", "gcp-sa.json", "client.key", "tls.PEM", "credentials.json",
                       "AIza" + "X" * 30, "ghp_" + "A" * 20, "github_pat_" + "B" * 20,
                       "-----BEGIN " + "OPENSSH PRIVATE KEY-----\ncontent", "API_\x1b[31mKEY",
                       "Bearer example", "password", "sk-" + "Z" * 24, "0x" + "a" * 64):
            text = f"Before {marker}=sensitive\nmore text"
            with self.subTest(marker=marker):
                for value in ({marker: 0}, {"nested": [text]}):
                    with self.assertRaises(ValueError):
                        cloud.scan_forbidden_secrets(value)
                with self.assertRaises(ValueError) as cm:
                    cloud.validate_cloud_batch_request({"tasks": [{"prompt": "Go", "title": text}]})
                self.assertNotIn("sensitive", str(cm.exception))
                self.assertEqual(cloud.redact_cloud_text(text), "[redacted]")
        self.assertEqual(cloud.redact_cloud_text("\x1b[32mOK\x1b[0m"), "OK")
        for text in ("example.local", "host=example", "user@server", "/home/user/work",
                     "192.0.2.1", "fd00::1"):
            self.assertEqual(cloud.redact_cloud_text(text), "[redacted]")


class RunTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.db = stack.enter_context(store.open_directory(self.root / "test.sqlite3"))
        project = store.create_project(self.db, "Project", str(self.root))
        self.gid = store.create_group(self.db, project["id"], "Workers")["id"]
        self.tasks = [{"prompt": "Review the report", "id": "one"}]
        self.runner = self.root / "runner.py"
        self.live = {"enabled": True, "runner": self.runner}
        stack.enter_context(patch.dict(os.environ, {
            "ORBIT_CLOUD_BATCH_CONFIG": str(self.root / "absent.json")
        }, clear=True))
        network = stack.enter_context(patch("socket.socket", side_effect=AssertionError("No network")))
        self.addCleanup(network.assert_not_called)

    def run_batch(self, *, config=None, runner_exec=None, **options):
        return cloud.run_cloud_batch(self.db, self.gid, {"tasks": self.tasks, **options},
                                     config=config, runner_exec=runner_exec)

    def events(self):
        return store.list_group_events(self.db, self.gid)

    def write_runner(self, source):
        self.runner.write_text(source, encoding="utf-8")
        self.runner.chmod(0o600)

    def test_default_dry_run_has_no_process_or_network(self):
        with patch("subprocess.Popen") as launch:
            result = self.run_batch()
            plan = self.run_batch(config={"enabled": True}, post_board=False, publish_snapshot=True)
            launch.assert_not_called()
        self.assertEqual(result["schema"], 1)
        self.assertEqual(result["provider"], "cloud")
        self.assertEqual(result["group_id"], self.gid)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["state"], "dry_run")
        self.assertEqual(result["task_count"], 1)
        self.assertEqual(result["results"], plan["results"])
        self.assertEqual(result["caps"], {"total_budget_usd": 0.05, "max_gb": 25.0})
        self.assertEqual(result["usage"], {"estimated_usd": 0, "spent_usd": 0, "scanned_gb": 0})
        self.assertNotIn(self.tasks[0]["prompt"], json.dumps(result))
        self.assertFalse(plan["snapshot_published"])
        self.assertIsNone(plan["board_event_id"])
        event, = self.events()
        self.assertEqual(event["id"], result["board_event_id"])
        self.assertEqual(event["kind"], "summary")
        self.assertEqual(event["summary"], result["board_summary"])

    def test_reject_unknown_group_and_invalid_request_before_config_or_runner(self):
        runner = Mock()
        with patch.object(cloud, "load_cloud_batch_config") as load:
            with self.assertRaises(LookupError):
                cloud.run_cloud_batch(self.db, self.gid + 1, {"tasks": self.tasks}, runner_exec=runner)
            with self.assertRaises(ValueError):
                self.run_batch(tasks=[*self.tasks, {"prompt": "TOKEN=example"}], runner_exec=runner)
        load.assert_not_called()
        runner.assert_not_called()
        self.assertEqual(self.events(), [])

    def test_live_requires_host_opt_in_and_verified_runner(self):
        runner = Mock()
        self.write_runner("print('{}')")
        self.runner.chmod(0o666)
        link = self.root / "link.py"
        link.symlink_to(self.runner)
        with patch("subprocess.Popen") as launch:
            for config, callback in (
                ({}, None), ({}, runner), ({"enabled": True}, None),
                ({"runner": self.runner}, None), (self.live, None),
                ({"enabled": True, "runner": self.root / "missing"}, None),
                ({"enabled": True, "runner": self.root}, None),
                ({"enabled": True, "runner": link}, None),
            ):
                with self.assertRaises(PermissionError) as cm:
                    self.run_batch(config=config, runner_exec=callback, dry_run=False)
                self.assertEqual(str(cm.exception), "Cloud batch live execution is disabled on this host.")
            self.runner.chmod(0o600)
            with self.assertRaises(PermissionError):
                self.run_batch(config={**self.live, "python": self.root / "absent"}, dry_run=False)
            launch.assert_not_called()
        runner.assert_not_called()
        self.assertEqual(self.events(), [])

    def test_injected_runner_redaction_order_caps_and_summary_limit(self):
        usage = {"spent_usd": 0.04, "estimated_usd": 0.05, "scanned_gb": 2.5}
        runner = Mock(return_value={
            "usage": usage, "state": "done", "caps": {"max_gb": 999},
            "extra": "sensitive", "board_summary": "sensitive", "results": [
                {"id": "two", "state": "done", "summary": "✓" * 2000},
                {"id": "one", "state": "done", "summary": "API_KEY=sensitive"},
            ],
        })
        tasks = [*self.tasks, {"id": "two", "prompt": "Next"}]
        result = self.run_batch(config={"enabled": True}, runner_exec=runner,
                                tasks=tasks, dry_run=False, bucket="enterprise", workers=2)
        runner.assert_called_once_with({
            "schema": 1, "provider": "cloud", "dry_run": False, "bucket": "enterprise",
            "total_budget_usd": 0.05, "max_gb": 25, "workers": 2, "tasks": tasks,
        })
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["usage"], usage)
        self.assertEqual(result["caps"]["max_gb"], 25)
        self.assertEqual(result["results"][0], {"id": "one", "state": "done", "summary": "[redacted]"})
        self.assertNotIn("sensitive", json.dumps(result))
        self.assertEqual(len(result["board_summary"]), 1200)
        event, = self.events()
        self.assertEqual(event["kind"], "summary")
        self.assertEqual(event["summary"], result["board_summary"])
        self.assertIn("[redacted]", event["summary"])

    def test_runner_errors_and_untrusted_results_do_not_echo_diagnostics(self):
        for response in (None, {}, {"results": [{"id": "other"}]}, {"state": "sensitive"},
                         {"results": [{"state": "error", "summary": "TOKEN=sensitive"}]},
                         {"results": [{}], "usage": {"spent_usd": float("nan")}},
                         {"results": [{}], "usage": {"scanned_gb": -1}},
                         {"results": [{}], "usage": {"spent_usd": True}},
                         {"results": [{}], "usage": {"spent_usd": 0.06}},
                         {"results": [{}], "usage": {"scanned_gb": 26}}):
            with self.subTest(response=response):
                result = self.run_batch(config={"enabled": True}, dry_run=False,
                                        runner_exec=Mock(return_value=response))
                self.assertEqual(result["state"], "error")
                self.assertNotIn("sensitive", json.dumps(result, allow_nan=False))
        result = self.run_batch(config={"enabled": True}, dry_run=False,
                                runner_exec=Mock(side_effect=RuntimeError("sensitive")))
        self.assertEqual(result["state"], "error")
        self.assertNotIn("sensitive", json.dumps(result))
        self.assertTrue(all(event["kind"] == "error" for event in self.events()))
        self.assertNotIn("sensitive", json.dumps(self.events()))

    def test_telemetry_atomic_publication_only_when_requested(self):
        directory = self.root / "snapshots"
        config = {"snapshot_dir": directory}
        result = self.run_batch(config=config)
        self.assertFalse(result["snapshot_published"])
        self.assertFalse(directory.exists())
        with patch("os.replace", wraps=os.replace) as replace:
            result = self.run_batch(config=config, publish_snapshot=True, snapshot_name="usage-v1",
                                    post_board=False, bucket="radar", max_gb=10, total_budget_usd=0.25)
            replace.assert_called_once()
        self.assertTrue(result["snapshot_published"])
        path, = directory.iterdir()
        self.assertEqual(path.name, "usage-v1.json")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        snapshot = cloud.hub.load_snapshot_dir(directory)["sources"]["usage-v1"]
        self.assertEqual(snapshot, result["telemetry"])
        self.assertEqual((snapshot["schema"], snapshot["kind"]), (1, "telemetry"))
        self.assertEqual(snapshot["title"], "Cloud batch telemetry")
        self.assertTrue(snapshot["updated_at"])
        spend, scan, count, mode = snapshot["metrics"]
        self.assertEqual((spend["value"], spend["limit"], spend["unit"]), (0, 0.25, "USD"))
        self.assertEqual((scan["value"], scan["limit"], scan["unit"]), (0, 10, "GB"))
        self.assertEqual(count["value"], 1)
        self.assertIn("radar", mode["value"])
        self.assertIn("dry_run", mode["value"])
        self.assertNotIn("one", json.dumps(snapshot))
        self.assertEqual(cloud.build_telemetry_snapshot(result, title="TOKEN=test")["title"], "[redacted]")

    def test_failed_publish_preserves_previous_snapshot_and_completed_spend(self):
        directory = self.root / "snapshots"
        config = {"enabled": True, "snapshot_dir": directory}
        self.run_batch(config=config, publish_snapshot=True, post_board=False)
        path = directory / "cloud_batch_telemetry.json"
        before = path.read_bytes()
        runner = Mock(return_value={"usage": {"spent_usd": 0.04}, "results": [{"summary": "OK"}]})
        with patch("os.replace", side_effect=OSError("sensitive")):
            result = self.run_batch(config=config, dry_run=False, publish_snapshot=True,
                                    runner_exec=runner)
        runner.assert_called_once()
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["usage"]["spent_usd"], 0.04)
        self.assertFalse(result["snapshot_published"])
        self.assertEqual(list(directory.iterdir()), [path])
        self.assertEqual(path.read_bytes(), before)
        self.assertNotIn("sensitive", json.dumps(result))
        self.assertIn("publication failed", self.events()[0]["summary"])

    def test_real_local_script_sees_only_private_stdin_and_minimal_env(self):
        self.write_runner("""
import json, os, stat, sys
assert sys.flags.isolated and sys.flags.dont_write_bytecode
assert len(sys.argv) == 1
assert set(os.environ) == {"PATH", "LC_ALL"}
assert stat.S_IMODE(os.fstat(0).st_mode) == 0o600
request = json.load(sys.stdin)
assert not request["dry_run"] and request["tasks"][0]["prompt"] == "Review the report"
assert request["workers"] == 3 and request["total_budget_usd"] == 0.05 and request["max_gb"] == 25
print("sensitive", file=sys.stderr)
print(json.dumps({"results": [{"id": "one", "summary": "TOKEN=sensitive"}],
                  "usage": {"spent_usd": 0.01, "scanned_gb": 3}}))
""")
        env = {"ORBIT_CLOUD_BATCH_ENABLED": "true", "ORBIT_CLOUD_BATCH_RUNNER": str(self.runner),
               "ORBIT_CLOUD_BATCH_PYTHON": sys.executable, "ORBIT_TOKEN": "example", "OTHER": "x"}
        with patch.dict(os.environ, env), patch("subprocess.Popen", wraps=subprocess.Popen) as launch:
            result = self.run_batch(dry_run=False)
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["usage"]["spent_usd"], 0.01)
        self.assertEqual(result["results"][0]["summary"], "[redacted]")
        self.assertNotIn("sensitive", json.dumps(result))
        self.assertNotIn(str(self.root), json.dumps(result))
        self.assertIs(launch.call_args.kwargs["shell"], False)
        self.assertNotIn(self.tasks[0]["prompt"], str(launch.call_args.args))
        self.assertTrue(launch.call_args.kwargs["stdin"].closed)

    def test_executable_runner_and_configured_dry_run(self):
        runner = self.root / "plan"
        runner.write_text(f"""#!{sys.executable}
import json, sys
assert json.load(sys.stdin)["dry_run"] is True
print(json.dumps({{"results": [{{"summary": "Preview"}}], "usage": {{"estimated_usd": 0.03}}}}))
""", encoding="utf-8")
        runner.chmod(0o700)
        result = self.run_batch(config={"runner": runner, "enabled": True})
        self.assertEqual(result["state"], "dry_run")
        self.assertEqual(result["usage"]["estimated_usd"], 0.03)
        self.assertEqual(result["results"][0]["summary"], "Preview")

    def test_actual_stdout_limit_invalid_output_and_timeout(self):
        valid = '{"results":[{}]}'
        self.write_runner(f"print({valid!r}.ljust(262144), end='')")
        self.assertEqual(self.run_batch(config=self.live)["state"], "dry_run")
        for source in (f"print({valid!r}.ljust(262144))", "print('sensitive')",
                       "raise SystemExit('sensitive')", "print('{\"results\":[],\"results\":[{}]}')"):
            self.write_runner(source)
            with self.subTest(source=source):
                result = self.run_batch(config=self.live)
                self.assertEqual(result["state"], "error")
                self.assertNotIn("sensitive", json.dumps(result))
        for close_stdout in ("", "os.close(1)"):
            self.write_runner(f"import os, time\n{close_stdout}\ntime.sleep(10)")
            with patch.object(cloud, "RUNNER_TIMEOUT", 0.1):
                self.assertEqual(self.run_batch(config=self.live)["state"], "error")


class DeterminismTests(unittest.TestCase):
    def test_isolated_import_and_dry_run_across_hash_seeds(self):
        program = """
import json, runpy, sys, tempfile, time
from pathlib import Path
from unittest.mock import patch
before = sys.path.copy()
m = runpy.run_path(sys.argv[1])
assert sys.path == before
store = m["store"]
with tempfile.TemporaryDirectory() as root, store.open_directory(Path(root) / "test.sqlite3") as db:
    pid = store.create_project(db, "Test", root)["id"]
    gid = store.create_group(db, pid, "Group")["id"]
    tasks = [{"prompt": "Review"}, {"id": "B", "prompt": "Plan"}]
    with patch("time.gmtime", return_value=time.gmtime(0)):
        result = m["run_cloud_batch"](db, gid, {"tasks": tasks}, config={})
    print(json.dumps(result, allow_nan=False))
"""
        def plan(flags, seed):
            return subprocess.run(
                [sys.executable, "-B", *flags, "-c", program, str(MODULE)], check=True,
                env={"PYTHONHASHSEED": seed}, stdout=subprocess.PIPE, timeout=10,
            ).stdout

        # -I ignores PYTHONHASHSEED. Use separate non-isolated interpreters to
        # exercise hash ordering and compare both with the isolated entry point.
        isolated = plan(["-I"], "0")
        self.assertEqual(json.loads(isolated)["state"], "dry_run")
        for seed in ("1", "42", "97531"):
            self.assertEqual(plan(["-S"], seed), isolated)


if __name__ == "__main__":
    unittest.main()
