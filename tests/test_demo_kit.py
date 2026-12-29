"""Offline checks for the fictional Atlas workspace and screenshot CLI."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from orbit_lib import orbit_db, orbit_worktrees
from orbit_lib.orbit_groups import WorktreeManager
from scripts import orbit_demo
from tests.test_public_release import scan_files


SCRIPT = Path(orbit_demo.__file__).resolve()


def run_demo(cwd, *args, **env):
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), *args], cwd=cwd,
        env={"HOME": str(cwd), "PATH": os.environ.get("PATH", os.defpath), **env},
        capture_output=True, text=True, timeout=30,
    )


class DemoCliTests(unittest.TestCase):
    def test_isolated_help_without_git_or_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_demo(tmp, "--help", PATH="")
            self.assertEqual(result.returncode, 0, result.stderr)
            for flag in ("--seed-only", "--port", "--capture"):
                self.assertIn(flag, result.stdout)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_missing_browser_explains_alternatives_before_seeding(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_demo(tmp, "--capture", "shots", PATH="")
            self.assertEqual(result.returncode, 1)
            self.assertIn("No supported browser", result.stderr)
            self.assertIn("--port", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_capture_uses_private_profiles_and_retries_an_unusable_browser(self):
        daemon = Mock(port=12345, start=AsyncMock(), close=AsyncMock())
        profiles = []

        async def browser(run, argv, *, cwd, env, **options):
            self.assertIs(run, subprocess.run)
            self.assertIn("--headless", argv)
            self.assertEqual(env["HOME"], str(cwd))
            self.assertNotIn("ORBIT_DAEMON_URL", env)
            self.assertTrue(argv[-1].startswith("http://127.0.0.1:12345/#"))
            if argv[0] == "firefox":
                profiles.append(Path(argv[argv.index("--profile") + 1]))
                raise subprocess.CalledProcessError(1, argv)
            self.assertEqual(argv[0], "chromium")
            args = dict(arg.split("=", 1) for arg in argv if "=" in arg)
            profiles.append(Path(args["--user-data-dir"]))
            self.assertTrue(profiles[-1].is_dir())
            Path(args["--screenshot"]).write_bytes(b"\x89PNG\r\n\x1a\n")
            daemon.ready.set()

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, HOME=tmp):
            output = Path(tmp) / "pictures"
            with patch("asyncio.to_thread", browser), patch("builtins.print"):
                asyncio.run(orbit_demo._capture(daemon, ["firefox", "chromium"], output))
            self.assertEqual(sorted(p.name for p in output.iterdir()), ["workspace.png", "worktrees.png"])
            self.assertEqual(len(set(profiles)), 3)
            self.assertFalse(any(p.exists() for p in profiles))
            daemon.close.assert_awaited_once()

    @unittest.skipUnless(shutil.which("git"), "requires local Git")
    def test_isolated_seed_json_and_git_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            base = home / "demo"
            result = run_demo(home, "--seed-only", "demo", GIT_DIR=str(home / "other"),
                              GIT_AUTHOR_NAME="Outside Author", GIT_COMMITTER_NAME="Outside Author")
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(list(home.iterdir()), [base])
            root = base / "atlas"
            self.assertEqual(data["project_path"], str(root))
            db_path = Path(data["db_path"])
            self.assertTrue(db_path.is_relative_to(base) and db_path.is_file())
            with orbit_db.open_directory(db_path) as db:
                self.assertEqual(orbit_db.get_project(db, data["project_id"])["name"], "Atlas")
                sessions = orbit_db.list_sessions(db, group_id=data["group_id"])
                self.assertCountEqual(data["session_ids"], [s["id"] for s in sessions])
            log = WorktreeManager._git(root, "log", "--all", "--format=%an %cn")
            self.assertGreaterEqual(len(log.splitlines()), 2)
            self.assertEqual(set(log.splitlines()), {"Atlas Atlas"})
            self.assertEqual(WorktreeManager._git(root, "remote"), "")


@unittest.skipUnless(shutil.which("git"), "requires local Git")
class DemoSeedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.data = orbit_demo.seed_demo_workspace(self.base)
        self.root = self.base / "atlas"
        self.db_path = Path(self.data["db_path"])

    def test_private_database_and_shared_board(self):
        self.assertEqual(self.data["project_path"], str(self.root))
        self.assertTrue(self.db_path.is_relative_to(self.base))
        self.assertEqual(stat.S_IMODE(self.db_path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.db_path.stat().st_mode), 0o600)
        with orbit_db.open_directory(self.db_path) as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(orbit_db.list_accounts(db), [])
            project, = orbit_db.list_projects(db)
            self.assertEqual((project["id"], project["name"], project["root_path"]),
                             (self.data["project_id"], "Atlas", str(self.root)))
            group, = orbit_db.list_groups(db, project_id=project["id"])
            self.assertEqual((group["id"], group["name"]), (self.data["group_id"], "Trail search"))
            self.assertTrue(group["use_worktrees"])
            sessions = orbit_db.list_sessions(db, group_id=group["id"])
            events = orbit_db.list_group_events(db, group["id"])

        coordinator, *workers = self.data["session_ids"]
        self.assertEqual(group["coordinator_session_id"], coordinator)
        self.assertCountEqual([s["id"] for s in sessions], self.data["session_ids"])
        by_id = {s["id"]: s for s in sessions}
        self.assertEqual((by_id[coordinator]["role"], by_id[coordinator]["title"]),
                         ("coordinator", "Coordinator"))
        self.assertCountEqual([by_id[i]["title"] for i in workers], ["Field notes", "Map tiles"])
        self.assertTrue(all(by_id[i]["role"] == "worker" for i in workers))
        self.assertCountEqual([by_id[i]["worktree_path"] for i in workers], self.data["worktree_paths"])
        self.assertEqual(events[0]["kind"], "dispatch")
        self.assertEqual(events[-1]["kind"], "summary")
        self.assertEqual({e["session_id"] for e in events if e["kind"] == "handoff"}, set(workers))
        self.assertTrue(all(e["summary"].strip() for e in events))

    def test_registered_worktrees_with_inspectable_changes(self):
        with orbit_db.open_directory(self.db_path) as db:
            sessions = orbit_db.list_sessions(db, group_id=self.data["group_id"])
        trees = orbit_worktrees.list_worktrees(self.root, sessions=sessions)
        self.assertEqual(len(trees), 2)
        self.assertCountEqual([t["path"] for t in trees], self.data["worktree_paths"])
        self.assertCountEqual([t["session_id"] for t in trees], self.data["session_ids"][1:])
        patches = []
        for tree in trees:
            path = Path(tree["path"])
            self.assertEqual(path.parent, self.root / ".orbit-worktrees")
            self.assertEqual(tree["branch"], f"orbit/{tree['session_id']}")
            self.assertTrue(tree["dirty"])
            self.assertEqual((tree["ahead"], tree["changed_files"]), (0, 1))
            info = orbit_worktrees.inspect_worktree(self.root, path)
            self.assertFalse(info["patch_truncated"])
            self.assertIn("@@", info["patch"])
            patches.append(info["patch"])
        for filename in ("trails.py", "test_trails.py"):
            self.assertIn("+++ b/" + filename, "\n".join(patches))

    def test_worker_test_detects_bug_and_passes_with_fix(self):
        field, tiles = map(Path, self.data["worktree_paths"])
        review = self.base / "review"
        review.mkdir()
        shutil.copyfile(tiles / "test_trails.py", review / "test_trails.py")
        for source, expected in ((self.root, 1), (field, 0)):
            shutil.copyfile(source / "trails.py", review / "trails.py")
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-m", "unittest", "discover", "-v"],
                cwd=review, capture_output=True, text=True, timeout=10,
            )
            self.assertIn("test_exact_limit", result.stderr)
            self.assertEqual(result.returncode, expected, result.stderr)

    def test_daemon_serves_demo_only_and_preserves_board(self):
        daemon = orbit_demo.DemoDaemon(self.data, port=0)
        self.assertEqual(daemon.host, "127.0.0.1")
        self.assertFalse(daemon.lan)

        async def request(path, method="GET"):
            req = orbit_demo.orbitd.Request(method, path, {}, {"host": daemon.host}, b"")
            return (await daemon._route(req, daemon.host)).data

        async def check():
            # Exercise real daemon startup and recovery without binding a socket.
            server = Mock(start_serving=AsyncMock(), wait_closed=AsyncMock())
            server.sockets = [Mock()]
            server.sockets[0].getsockname.return_value = (daemon.host, 12345)
            with patch("asyncio.start_server", return_value=server):
                await daemon.start()
            try:
                self.assertEqual((await request("/api/health"))["harnesses"], {})
                self.assertEqual((await request("/api/projects"))["projects"][0]["name"], "Atlas")
                events = (await request(f"/api/groups/{self.data['group_id']}/events"))["events"]
                self.assertEqual([e["kind"] for e in events], ["dispatch", "handoff", "handoff", "summary"])
                for sid, text in zip(self.data["session_ids"], ["Juniper Ridge", "km <= limit", "test_exact_limit"]):
                    tail = await request(f"/api/sessions/{sid}/tail")
                    self.assertIn(text, tail["text"])
                for path in ("/api/shared-servers", "/api/settings", "/api/fleet"):
                    with self.assertRaises(LookupError):
                        await request(path)
                with self.assertRaises(PermissionError):
                    await request("/api/sessions", "POST")
            finally:
                await daemon.close()
            server.close.assert_called_once()

        asyncio.run(check())

    def test_public_hygiene_including_script_and_seed_content(self):
        # The public release scanner's default file list excludes scripts/.
        with orbit_db.open_directory(self.db_path) as db:
            dump = "\n".join(db.iterdump()).replace(str(self.base), "<demo>")
        fixture = self.base / "demo.sql"
        fixture.write_text(dump, encoding="utf-8")
        self.assertEqual(scan_files([SCRIPT, fixture, *self.root.rglob("*.py")]), [])

    def test_reseeding_preserves_existing_data(self):
        trail = self.root / "trails.py"
        trail.write_text("# Local edits\n", encoding="utf-8")
        before = self.db_path.read_bytes()
        result = run_demo(self.base, "--seed-only", self.base)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(trail.read_text(encoding="utf-8"), "# Local edits\n")
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_existing_database_directory_is_not_reused(self):
        other = self.base / "other"
        other.mkdir()
        (other / ".orbit-agy").symlink_to(self.db_path.parent)
        with self.assertRaises(FileExistsError):
            orbit_demo.seed_demo_workspace(other)
        self.assertFalse((other / "atlas").exists())
        self.assertTrue(self.db_path.is_file())


if __name__ == "__main__":
    unittest.main()
