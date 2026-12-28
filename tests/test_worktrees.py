"""Offline worktree inspection and cleanup against temporary Git projects."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from orbit_lib.orbit_groups import WorktreeManager
from orbit_lib import orbit_worktrees as trees


@unittest.skipUnless(shutil.which("git"), "requires local Git")
class WorktreeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.manager = WorktreeManager()
        self.git = self.manager._git
        self.root = Path(tmp.name).resolve() / "repo"
        self.init_repo(self.root)
        self.base = self.root / ".orbit-worktrees"

    def init_repo(self, root):
        root.mkdir()
        self.git(root, "init", "-q")
        (root / ".gitignore").write_text(".orbit-worktrees/\nignored\n")
        (root / "tracked").write_text("initial\n")
        self.git(root, "add", ".gitignore", "tracked")
        self.commit(root, "Initial")

    def commit(self, path, subject):
        self.git(path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qam", subject)
        return self.git(path, "rev-parse", "HEAD").strip()

    def checkout(self, name="worker"):
        return Path(self.manager.create_worktree(self.root, name))

    def test_missing_and_empty_directory(self):
        self.assertEqual(trees.list_worktrees(self.root), [])
        self.assertFalse(self.base.exists())
        self.base.mkdir()
        self.assertEqual(trees.list_worktrees(self.root), [])

    def test_only_registered_direct_children(self):
        path = self.checkout()
        self.git(path, "checkout", "-q", "--detach")
        (self.base / "unregistered").mkdir()
        (self.base / "alias").symlink_to(path, target_is_directory=True)
        for outside in (self.root.parent / "outside", self.base / "nested" / "child"):
            self.git(self.root, "worktree", "add", "-q", "--detach", str(outside), "HEAD")
        row, = trees.list_worktrees(self.root)
        self.assertEqual(row["path"], str(path))
        self.assertIsNone(row["branch"])

    def test_divergence_from_project_head(self):
        path = self.checkout()
        (path / "tracked").write_text("worker\n")
        head = self.commit(path, "Worker change")
        for i in range(2):
            (self.root / "tracked").write_text(f"project {i}\n")
            self.commit(self.root, f"Project change {i}")
        with patch.dict(os.environ, GIT_DIR="/nonexistent", GIT_WORK_TREE="/nonexistent"):
            row, = trees.list_worktrees(str(self.root))
        short = row.pop("short_sha")
        self.assertTrue(short and head.startswith(short))
        self.assertEqual(row, {
            "name": "worker", "path": str(path), "branch": "orbit/worker",
            "head_sha": head, "ahead": 1, "behind": 2,
            "dirty": False, "changed_files": 0, "untracked_files": 0,
            "session_id": None, "session_state": None, "orphaned": False,
        })
        info = trees.inspect_worktree(self.root, path)
        self.assertEqual(info["ahead"], 1)
        self.assertIn("-initial", info["patch"])
        self.assertNotIn("project 1", info["patch"])

    def test_dirty_counts_rename_and_untracked_files(self):
        path = self.checkout()
        self.git(path, "mv", "tracked", "new name")
        folder = path / "subdir"
        folder.mkdir()
        for name in ("one", "two\nlines"):
            (folder / name).write_text("local")
        row, = trees.list_worktrees(self.root)
        self.assertTrue(row["dirty"])
        self.assertEqual((row["changed_files"], row["untracked_files"]), (1, 2))

    def test_session_matching_and_orphan_status(self):
        path = str(self.checkout("spawn-abc"))
        self.assertTrue(trees.list_worktrees(self.root, sessions=[])[0]["orphaned"])
        stale = {"id": 1, "worktree_path": path, "state": "exited"}
        row, = trees.list_worktrees(self.root, sessions=[stale])
        self.assertTrue(row["orphaned"])
        self.assertEqual((row["session_id"], row["session_state"]), (1, "exited"))
        for state in ("starting", "running", "waiting"):
            with self.subTest(state=state):
                live = {"id": 2, "worktree_path": path, "state": state}
                row, = trees.list_worktrees(self.root, sessions=[stale, live])
                self.assertFalse(row["orphaned"])
                self.assertEqual((row["session_id"], row["session_state"]), (2, state))

    def test_inspect_commits_working_edits_and_utf8_patch_limit(self):
        path = self.checkout()
        (path / "tracked").write_text("committed 🪐\n", encoding="utf-8")
        head = self.commit(path, "Update tracked")
        (path / ".gitignore").write_text("ignored\n")
        info = trees.inspect_worktree(self.root, path)
        self.assertEqual(info["head_sha"], head)
        self.assertTrue(info["base_ref"])
        commit, = info["commits"]
        self.assertEqual(commit["sha"], head)
        self.assertEqual(commit["short_sha"], info["short_sha"])
        self.assertEqual(commit["subject"], "Update tracked")
        self.assertTrue(commit["timestamp"])
        self.assertTrue(info["dirty"])
        self.assertIn(".gitignore", info["status_short"])
        self.assertIn("tracked", info["diff_stat"])
        self.assertIn(".gitignore", info["patch"])
        self.assertFalse(info["patch_truncated"])
        data = info["patch"].encode("utf-8")
        boundary = data.index("🪐".encode("utf-8"))
        for limit in (0, boundary + 1, boundary + 2, boundary + 3, len(data)):
            with self.subTest(limit=limit):
                result = trees.inspect_worktree(self.root, path, max_diff_bytes=limit)
                self.assertEqual(result["patch"], data[:limit].decode("utf-8", errors="ignore"))
                self.assertEqual(result["patch_truncated"], limit < len(data))

    def test_large_uncommitted_patch_and_invalid_limits(self):
        path = self.checkout()
        (path / "tracked").write_bytes(b"changed\n" * 50000)
        result = trees.inspect_worktree(self.root, path)
        self.assertTrue(result["patch_truncated"])
        self.assertEqual(len(result["patch"].encode("utf-8")), 65536)
        self.assertEqual(result["commits"], [])
        for limit in (-1, True, 1.5):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                trees.inspect_worktree(self.root, path, max_diff_bytes=limit)

    def test_reject_symlink_traversal_and_other_project_even_with_force(self):
        path = self.checkout()
        alias = self.base / "alias"
        alias.symlink_to(path, target_is_directory=True)
        other = self.root.parent / "other"
        self.init_repo(other)
        foreign = Path(self.manager.create_worktree(other, "foreign"))
        for invalid in (alias, path / ".." / path.name, foreign):
            with self.subTest(path=invalid):
                with self.assertRaises(ValueError):
                    trees.inspect_worktree(self.root, invalid)
                with self.assertRaises(ValueError):
                    trees.remove_worktree(self.root, invalid, force=True)
        self.assertTrue(path.exists())
        self.assertTrue(foreign.exists())

    def test_reject_registered_directory_with_foreign_git_marker(self):
        path = self.checkout()
        other = self.root.parent / "other"
        self.init_repo(other)
        foreign = Path(self.manager.create_worktree(other, "foreign"))
        (path / ".git").write_bytes((foreign / ".git").read_bytes())
        self.assertEqual(trees.list_worktrees(self.root), [])
        with self.assertRaises(ValueError):
            trees.inspect_worktree(self.root, path)
        with self.assertRaises(ValueError):
            trees.remove_worktree(self.root, path, force=True)
        self.assertEqual(trees.prune_clean_orphans(self.root, dry_run=False)["removed"], [])
        self.assertTrue((path / "tracked").is_file())
        self.assertTrue((foreign / "tracked").is_file())

    def test_remove_requires_explicit_force_and_preserves_branch(self):
        path = self.checkout()
        (path / "tracked").write_text("new commit\n")
        head = self.commit(path, "Save work")
        (path / "ignored").write_text("local")
        with self.assertRaises(RuntimeError):
            trees.remove_worktree(self.root, path)
        self.assertTrue((path / "ignored").exists())
        trees.remove_worktree(self.root, path, force=True)
        self.assertFalse(path.exists())
        self.assertEqual(self.git(self.root, "rev-parse", "refs/heads/orbit/worker").strip(), head)

    def test_prune_only_clean_inactive_trees(self):
        clean = self.checkout("clean")
        active = self.checkout("active")
        dirty = []
        for name in ("tracked", "untracked", "ignored"):
            path = self.checkout(name)
            (path / name).write_text("local")
            dirty.append(str(path))
        for dry_run, options in ((True, {}), (False, {"dry_run": False})):
            result = trees.prune_clean_orphans(self.root, active_paths=[str(active)], **options)
            self.assertIs(result["dry_run"], dry_run)
            self.assertEqual(result["candidates"], [str(clean)])
            self.assertEqual(result["removed"], [] if dry_run else [str(clean)])
            self.assertCountEqual(result["skipped_dirty"], dirty)
            self.assertEqual(clean.exists(), dry_run)
            self.assertTrue(active.exists())
            for item in dirty:
                self.assertEqual((Path(item) / Path(item).name).read_text(), "local")

    def test_prune_keeps_edits_hidden_from_status(self):
        for name in ("assume-unchanged", "skip-worktree"):
            path = self.checkout(name)
            self.git(path, "update-index", "--" + name, "tracked")
            (path / "tracked").write_text("hidden edit")
            with self.assertRaises(RuntimeError):
                trees.remove_worktree(self.root, path)
            result = trees.prune_clean_orphans(self.root, dry_run=False)
            self.assertIn(str(path), result["skipped_dirty"])
            self.assertEqual((path / "tracked").read_text(), "hidden edit")

    def test_prune_rejects_ambiguous_options(self):
        path = self.checkout()
        with self.assertRaises(ValueError):
            trees.prune_clean_orphans(self.root, dry_run=0)
        with self.assertRaises(ValueError):
            trees.prune_clean_orphans(self.root, active_paths=str(path), dry_run=False)
        self.assertTrue(path.is_dir())

    def test_prune_rechecks_ignored_files_before_removal(self):
        path = self.checkout()
        remove = trees.remove_worktree

        def write_before_remove(*args, **kwargs):
            (path / "ignored").write_text("late write")
            remove(*args, **kwargs)

        with patch.object(trees, "remove_worktree", side_effect=write_before_remove):
            result = trees.prune_clean_orphans(self.root, dry_run=False)
        self.assertEqual(result, {
            "dry_run": False, "candidates": [], "removed": [], "skipped_dirty": [str(path)],
        })
        self.assertEqual((path / "ignored").read_text(), "late write")
