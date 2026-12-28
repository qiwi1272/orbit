"""Group orchestration tests using private databases, fake PTYs and local Git."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from orbit_lib import orbit_db as store
from orbit_lib import orbit_groups as groups


class GroupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.db = stack.enter_context(store.open_directory(root / "accounts.sqlite3"))
        self.pid = store.create_project(self.db, "Orbit", str(root))["id"]
        self.lead = store.create_session(self.db, self.pid, title="Lead")["id"]
        self.gid = groups.create_group(self.db, self.pid, "Wave 1", self.lead)["id"]
        self.a = groups.create_worker(self.db, self.gid, "agy")["id"]
        self.b = groups.create_worker(self.db, self.gid, "codex")["id"]

    def test_membership_and_coordinator_links(self):
        self.assertEqual(store.get_group(self.db, self.gid)["coordinator_session_id"], self.lead)
        lead = store.get_session(self.db, self.lead)
        self.assertEqual((lead["group_id"], lead["role"]), (self.gid, "coordinator"))
        with self.assertRaises(ValueError):
            groups.create_group(self.db, self.pid, "Duplicate", self.lead)
        self.assertEqual(len(store.list_groups(self.db)), 1)
        with self.assertRaises(ValueError):
            groups.attach_session(self.db, self.gid, self.a, role="coordinator")
        for sid in (self.lead, self.b):
            session = groups.detach_session(self.db, self.gid, sid)
            self.assertEqual((session["group_id"], session["role"]), (None, "standalone"))
        self.assertIsNone(store.get_group(self.db, self.gid)["coordinator_session_id"])
        groups.attach_session(self.db, self.gid, self.b, role="coordinator")
        self.assertEqual(store.get_group(self.db, self.gid)["coordinator_session_id"], self.b)
        self.assertEqual(groups.attach_session(self.db, self.gid, self.lead)["role"], "worker")

    def test_cross_project_and_cross_group_rejected(self):
        project = store.create_project(self.db, "Elsewhere", "/tmp")
        outsider = store.create_session(self.db, project["id"])["id"]
        other = groups.create_group(self.db, self.pid, "Other")["id"]
        with self.assertRaises(ValueError):
            groups.attach_session(self.db, self.gid, outsider)
        with self.assertRaises(ValueError):
            groups.attach_session(self.db, other, self.a)
        with self.assertRaises(ValueError):
            groups.detach_session(self.db, other, self.a)
        with self.assertRaises(ValueError):
            groups.post_board(self.db, other, "Unrelated", session_id=self.a)
        self.assertEqual(groups.list_board(self.db, other), [])
        with self.assertRaises(LookupError):
            groups.list_board(self.db, 999)

    async def test_concurrent_broadcast(self):
        calls = {}
        started = asyncio.Event()

        async def write(sid, data):
            harness = store.get_session(self.db, sid)["harness"]
            calls[harness] = (sid, data)
            if len(calls) == 2:
                started.set()
            await asyncio.wait_for(started.wait(), timeout=1)

        result = await groups.dispatch(self.db, self.gid, "π", write, sender_session_id=self.lead)
        self.assertEqual(calls, {"agy": (self.a, "π\r".encode()), "codex": (self.b, "π\r".encode())})
        self.assertEqual(result["results"], [
            {"session_id": sid, "status": "delivered", "bytes_written": 3}
            for sid in (self.a, self.b)
        ])
        self.assertEqual(result["event"]["session_id"], self.lead)
        self.assertEqual(result["event"]["kind"], "dispatch")
        self.assertEqual(groups.list_board(self.db, self.gid), [result["event"]])

    async def test_dispatch_uses_integer_byte_count_or_falls_back_to_payload(self):
        for runner in (Mock, AsyncMock):
            for returned, expected in ((16, 16), (0, 0), (None, 4), (True, 4), (False, 4)):
                with self.subTest(runner=runner, returned=returned):
                    result = await groups.dispatch(self.db, self.gid, "a\nb",
                                                   runner(return_value=returned), target=[self.a])
                    self.assertEqual(result["results"], [
                        {"session_id": self.a, "status": "delivered", "bytes_written": expected},
                    ])

    async def test_individual_prompts_partial_failure_and_direct_targets(self):
        write = Mock(side_effect=[RuntimeError("Exited."), None])
        prompts = {self.a: "Build", self.b: "Review"}
        result = await groups.dispatch(self.db, self.gid, prompts, write, submit=False)
        self.assertEqual([c.args for c in write.call_args_list], [(self.a, b"Build"), (self.b, b"Review")])
        self.assertEqual([r["status"] for r in result["results"]], ["error", "delivered"])
        for target, sid in (("coordinator", self.lead), ([self.b], self.b)):
            writer = Mock()
            await groups.dispatch(self.db, self.gid, "Done", writer, target=target)
            writer.assert_called_once_with(sid, b"Done\r")

    async def test_bad_batch_never_partially_dispatched(self):
        outsider = store.create_session(self.db, self.pid)["id"]
        writer = Mock()
        for prompt, options in [
            ({self.a: "ok", self.b: " "}, {}),
            ({self.lead: "coordinator"}, {}),
            ("ok", {"target": [self.a, outsider]}),
            ("ok", {"sender_session_id": outsider}),
            ("ok", {"submit": 1}),
        ]:
            with self.subTest(prompt=prompt, options=options), self.assertRaises(ValueError):
                await groups.dispatch(self.db, self.gid, prompt, writer, **options)
        store.update_group(self.db, self.gid, status="paused")
        with self.assertRaises(ValueError):
            await groups.dispatch(self.db, self.gid, "ok", writer)
        writer.assert_not_called()
        self.assertEqual(groups.list_board(self.db, self.gid), [])

    def test_handoffs_markdown_and_cursor(self):
        self.assertIn("No handoffs", groups.collect_handoffs(self.db, self.gid))
        groups.post_board(self.db, self.gid, "General discussion")
        first = groups.post_board(self.db, self.gid, "Changed a.py\nTests passed",
                                  session_id=self.a, kind="handoff")
        last = groups.post_board(self.db, self.gid, "Review complete", session_id=self.b, kind="summary")
        groups.detach_session(self.db, self.gid, self.b)
        self.assertEqual(groups.list_board(self.db, self.gid, after_id=first["id"]), [last])
        md = groups.collect_handoffs(self.db, self.gid)
        self.assertTrue(md.startswith("## Handoffs"))
        self.assertIn(f"agy #{self.a}", md)
        self.assertIn("Changed a.py\nTests passed", md)
        self.assertLess(md.index("Changed"), md.index("Review complete"))
        self.assertNotIn("General discussion", md)
        self.assertNotIn("Changed", groups.collect_handoffs(self.db, self.gid, after_id=first["id"]))

    def test_failed_isolation_does_not_leave_a_pending_worker(self):
        store.update_group(self.db, self.gid, use_worktrees=True)
        with patch.object(groups.WorktreeManager, "create_worktree", side_effect=RuntimeError("Git failed")):
            with self.assertRaises(RuntimeError):
                groups.create_worker(self.db, self.gid, "agy")
        self.assertEqual(len(store.list_sessions(self.db, group_id=self.gid)), 3)


@unittest.skipUnless(shutil.which("git"), "requires local Git")
class WorktreeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"
        self.root.mkdir()
        self.manager = groups.WorktreeManager()
        self.git("init", "-q")
        (self.root / "tracked").write_text("initial\n")
        (self.root / ".gitignore").write_text("ignored\n")
        self.git("add", "tracked", ".gitignore")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "Base")

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args], cwd=cwd or self.root, shell=False, check=True,
            env={"PATH": os.environ["PATH"], "HOME": str(self.root.parent), "GIT_CONFIG_NOSYSTEM": "1"},
            capture_output=True, text=True,
        ).stdout

    def test_create_stat_and_clean_remove(self):
        with patch.dict(os.environ, GIT_DIR="/nonexistent", GIT_WORK_TREE="/nonexistent"):
            path = Path(self.manager.create_worktree(self.root, 12))
        self.assertEqual(path, self.root / ".orbit-worktrees" / "12")
        self.assertEqual(self.git("branch", "--show-current", cwd=path).strip(), "orbit/12")
        self.assertEqual(self.manager.diff_stat(path), "")
        with self.assertRaises(FileExistsError):
            self.manager.create_worktree(self.root, 12)
        self.manager.remove_worktree(self.root, path)
        self.assertFalse(path.exists())
        self.assertNotIn(str(path), self.git("worktree", "list", "--porcelain"))
        self.assertIn("orbit/12", self.git("branch", "--list"))

    def test_dirty_worktree_requires_explicit_force(self):
        path = Path(self.manager.create_worktree(self.root, "worker-1"))
        (path / "tracked").write_text("changed\n")
        self.git("add", "tracked", cwd=path)
        (path / "new-file").write_text("untracked")
        stat = self.manager.diff_stat(path)
        self.assertIn("tracked", stat)
        self.assertIn("new-file", stat)
        with self.assertRaises(RuntimeError):
            self.manager.remove_worktree(self.root, path)
        with self.assertRaises(ValueError):
            self.manager.remove_worktree(self.root, path, force="false")
        self.assertTrue((path / "new-file").is_file())
        self.manager.remove_worktree(self.root, path, force=True)
        self.assertFalse(path.exists())
        self.assertEqual((self.root / "tracked").read_text(), "initial\n")

    def test_group_checkout_survives_detach_and_protects_ignored_files(self):
        with store.open_directory(self.root.parent / "db") as db:
            project = store.create_project(db, "Test", str(self.root))
            group = groups.create_group(db, project["id"], "Isolated", use_worktrees=True)
            worker = groups.create_worker(db, group["id"], "codex")
            self.assertEqual(worker["cwd"], worker["worktree_path"])
            path = Path(worker["cwd"])
            groups.detach_session(db, group["id"], worker["id"])
            (path / "ignored").write_text("local")
            with self.assertRaises(RuntimeError):
                self.manager.remove_worktree(self.root, path)
            self.assertTrue((path / "ignored").exists())

    def test_invalid_names_and_paths(self):
        for name in ("-x", "1..2", "a/b", "../outside", "abc.lock", "a;", "a.", "b\n", 0, True):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.manager.create_worktree(self.root, name)
        subdir = self.root / "subdir"
        subdir.mkdir()
        for root in ("relative", "-x", "/tmp/unsafe;true", f"{self.root}/../repo", subdir):
            with self.subTest(root=root), self.assertRaises(ValueError):
                self.manager.create_worktree(root, 1)
        self.assertFalse((self.root / ".orbit-worktrees").exists())

    def test_symlinks_and_unmanaged_worktrees_even_with_force(self):
        base = self.root / ".orbit-worktrees"
        outside = self.root.parent / "other"
        self.git("worktree", "add", "-q", "--detach", str(outside), "HEAD")
        with self.assertRaises(ValueError):
            self.manager.remove_worktree(self.root, outside, force=True)
        base.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.manager.create_worktree(self.root, 9)
        base.unlink()
        base.mkdir()
        (base / "9").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.manager.remove_worktree(self.root, base / "9", force=True)
        self.assertTrue((outside / "tracked").is_file())
