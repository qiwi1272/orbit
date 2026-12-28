"""Unit tests for orbit_harnesses.py argv builders and validation."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from orbit_lib import orbit_harnesses as harnesses


class HarnessBuilderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.agy = self._make_exe("agy")
        self.codex = self._make_exe("codex")
        self.shell = self._make_exe("sh")
        self.non_exe = self.tmp / "plain"
        self.non_exe.write_text("#!/bin/sh\n", encoding="utf-8")
        self.non_exe.chmod(0o644)

    def _make_exe(self, name: str) -> str:
        path = self.tmp / name
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o700)
        return str(path)

    def test_agy_pty(self):
        self.assertEqual(harnesses.build_agy_pty(executable=self.agy), [self.agy])
        self.assertEqual(
            harnesses.build_agy_pty(
                executable=self.agy,
                resume_id="conv_1.2-a",
                model="gemini-3-pro",
                effort="high",
                agent_mode="plan",
                project="my project",
                add_dirs=["/tmp/a", "/tmp/b"],
            ),
            [
                self.agy,
                "--resume",
                "conv_1.2-a",
                "--model",
                "gemini-3-pro",
                "--effort",
                "high",
                "--mode",
                "plan",
                "--project",
                "my project",
                "--add-dir",
                "/tmp/a",
                "--add-dir",
                "/tmp/b",
            ],
        )

    def test_agy_headless(self):
        self.assertEqual(
            harnesses.build_agy_headless(
                "-starts-with-dash",
                executable=self.agy,
                resume_id="abc-123",
                model="gemini-flash",
                effort="low",
                agent_mode="accept-edits",
            ),
            [
                self.agy,
                "--output-format",
                "stream-json",
                "--resume",
                "abc-123",
                "--model",
                "gemini-flash",
                "--effort",
                "low",
                "--mode",
                "accept-edits",
                "-p=-starts-with-dash",
            ],
        )
        self.assertEqual(
            harnesses.build_agy_headless(executable=self.agy, stream_input=True),
            [self.agy, "--input-format", "stream-json", "--output-format", "stream-json"],
        )
        with self.assertRaises(ValueError):
            harnesses.build_agy_headless("prompt", executable=self.agy, stream_input=True)

    def test_codex_pty(self):
        self.assertEqual(harnesses.build_codex_pty(executable=self.codex), [self.codex])
        self.assertEqual(
            harnesses.build_codex_pty(
                executable=self.codex,
                resume_id="thread-42",
                cwd="/tmp/repo",
                model="o3",
                sandbox="workspace-write",
                add_dirs=["/tmp/extra"],
            ),
            [
                self.codex,
                "resume",
                "-C",
                "/tmp/repo",
                "-m",
                "o3",
                "-s",
                "workspace-write",
                "--add-dir",
                "/tmp/extra",
                "thread-42",
            ],
        )
        self.assertEqual(
            harnesses.build_codex_pty(executable=self.codex, resume_last=True),
            [self.codex, "resume", "--last"],
        )
        with self.assertRaises(ValueError):
            harnesses.build_codex_pty(executable=self.codex, resume_id="abc", resume_last=True)

    def test_codex_exec(self):
        self.assertEqual(
            harnesses.build_codex_exec(
                "-run tests",
                executable=self.codex,
                cwd="/tmp/repo",
                model="gpt-5",
                effort="high",
                sandbox="read-only",
                add_dirs=["/tmp/docs"],
                skip_git_repo_check=True,
            ),
            [
                self.codex,
                "exec",
                "--json",
                "-C",
                "/tmp/repo",
                "-m",
                "gpt-5",
                "--effort",
                "high",
                "-s",
                "read-only",
                "--add-dir",
                "/tmp/docs",
                "--skip-git-repo-check",
                "--",
                "-run tests",
            ],
        )
        self.assertEqual(
            harnesses.build_codex_exec(
                "continue",
                executable=self.codex,
                resume_id="sess-9",
                model="gpt-5",
                effort="medium",
            ),
            [
                self.codex,
                "exec",
                "resume",
                "--json",
                "-m",
                "gpt-5",
                "--effort",
                "medium",
                "--",
                "sess-9",
                "continue",
            ],
        )
        self.assertEqual(
            harnesses.build_codex_exec("continue", executable=self.codex, resume_last=True, json_output=False),
            [self.codex, "exec", "resume", "--last", "--", "continue"],
        )
        for effort in ("max", "ultra"):
            self.assertEqual(
                harnesses.build_codex_exec("go", executable=self.codex, effort=effort),
                [self.codex, "exec", "--json", "--effort", effort, "--", "go"],
            )
        self.assertEqual(
            harnesses.build_codex_pty(executable=self.codex, effort="ultra"),
            [self.codex, "-c", "model_reasoning_effort=ultra"],
        )
        self.assertEqual(
            harnesses.build_codex_pty(executable=self.codex, profile="ultra-fast"),
            [self.codex, "-p", "ultra-fast"],
        )
        self.assertEqual(
            harnesses.build_codex_pty(executable=self.codex, resume_id="thread-42", profile="work.1"),
            [self.codex, "resume", "-p", "work.1", "thread-42"],
        )
        for bad_profile in ("", "-flag", "../evil", "has space"):
            with self.subTest(profile=bad_profile):
                with self.assertRaises(ValueError):
                    harnesses.build_codex_pty(executable=self.codex, profile=bad_profile)
        with self.assertRaises(ValueError):
            harnesses.build_codex_pty(executable=self.codex, effort="turbo")
        for bad_kwargs in (
            {"cwd": "/tmp/repo"},
            {"sandbox": "read-only"},
            {"add_dirs": ["/tmp/extra"]},
        ):
            with self.assertRaises(ValueError):
                harnesses.build_codex_exec("go", executable=self.codex, resume_id="sess-9", **bad_kwargs)

    def test_shell_pty_and_resolution(self):
        self.assertEqual(harnesses.build_shell_pty(executable=self.shell), [self.shell])
        self.assertEqual(harnesses.build_shell_pty(executable=self.shell, login=True), [self.shell, "-l"])
        with patch.dict(os.environ, {"SHELL": self.shell}, clear=False):
            self.assertEqual(harnesses.resolve_executable("shell"), self.shell)

    def test_build_command_dispatch(self):
        self.assertEqual(harnesses.build_command("agy", "pty", executable=self.agy), [self.agy])
        self.assertEqual(
            harnesses.build_command("agy", "structured", executable=self.agy, prompt="hi"),
            [self.agy, "--output-format", "stream-json", "-p=hi"],
        )
        self.assertEqual(harnesses.build_command("codex", "pty", executable=self.codex), [self.codex])
        self.assertEqual(
            harnesses.build_command("codex", "structured", executable=self.codex, prompt="hi"),
            [self.codex, "exec", "--json", "--", "hi"],
        )
        self.assertEqual(harnesses.build_command("shell", "pty", executable=self.shell), [self.shell])
        with self.assertRaises(ValueError):
            harnesses.build_command("shell", "structured", executable=self.shell)
        with self.assertRaises(ValueError):
            harnesses.build_command("unknown", "pty")
        with self.assertRaises(ValueError):
            harnesses.build_command("agy", "rpc")

    def test_validation_rejects_injection_and_bad_inputs(self):
        with self.assertRaises(ValueError):
            harnesses.validate_executable("relative/agy")
        with self.assertRaises(ValueError):
            harnesses.validate_executable(str(self.non_exe))
        for bad_id in ("-flag", "a;b", "a b", "../x", ""):
            with self.assertRaises(ValueError):
                harnesses.validate_session_id(bad_id)
        with self.assertRaises(ValueError):
            harnesses.validate_cwd("relative/dir")
        with self.assertRaises(ValueError):
            harnesses.validate_cwd("/tmp/bad\x00dir")
        with self.assertRaises(ValueError):
            harnesses.validate_prompt("   ")
        with self.assertRaises(ValueError):
            harnesses.validate_prompt("hello\x00world")
        with self.assertRaises(ValueError):
            harnesses.build_agy_pty(executable=self.agy, model="-bad-model")
        with self.assertRaises(ValueError):
            harnesses.build_agy_pty(executable=self.agy, effort="turbo")
        with self.assertRaises(ValueError):
            harnesses.build_agy_pty(executable=self.agy, agent_mode="unsafe")
        with self.assertRaises(ValueError):
            harnesses.build_codex_pty(executable=self.codex, sandbox="none")

    def test_isolated_mode_import_and_cli(self):
        repo = Path(__file__).resolve().parent.parent
        code = (
            "import importlib.util, pathlib; "
            f"root = pathlib.Path({str(repo)!r}); "
            "[(s := importlib.util.spec_from_file_location(n, root / 'orbit_lib' / f'{n}.py'), "
            "m := importlib.util.module_from_spec(s), s.loader.exec_module(m)) "
            "for n in ('orbit_db', 'orbit_harnesses')]"
        )
        proc = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        status_proc = subprocess.run(
            [sys.executable, "-I", str(repo / "orbit.py"), "--status-config"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(status_proc.returncode, 0, status_proc.stderr)
        self.assertIn("statusLine", status_proc.stdout)


if __name__ == "__main__":
    unittest.main()
