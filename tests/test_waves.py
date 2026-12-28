"""Offline wave contract and multi-worktree Git tests."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from orbit_lib import orbit_waves as waves


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.row = {"worker": " A ", "title": " Alpha ", "branch": "feature/alpha",
                    "owned_files": ["./src//a.py", "src/./a.py"]}

    def test_locked_contracts(self):
        with_session = """
        | Worker | Title | Session | Branch | Owned Files |
        | --- | --- | --- | --- | --- |
        | **Parser team** | `CSV parser` | `#14` | `feature/parser` | `parser.py`, `tests/test_parser.py` |
        | **QA team** | `Import tests & docs` | `#15` | `feature/import-tests` | `tests/test_import.py`, `docs/guide.md`, `CHANGELOG.md`, `README.md` |
        | **UI team** | `Import form` | `#16` | `feature/form` | `web/form.js`, `web/form.css` |
        """
        without_session = """
        | Worker | Title | Branch | Owned Files |
        | --- | --- | --- | --- |
        | **Storage team** | `Cache` | `feature/cache` | `cache.py`, `tests/test_cache.py` |
        | **API team** | `Search` | `feature/search` | `search.py`, `tests/test_search.py` |
        | **UI team** | `Results list` | `feature/results` | `web/results.js`, `web/results.css` |
        """
        assigned = waves.parse_contract_ownership(with_session)
        self.assertEqual([row["session_id"] for row in assigned], [14, 15, 16])
        self.assertEqual(assigned[1], {
            "worker": "QA team", "title": "Import tests & docs", "session_id": 15,
            "branch": "feature/import-tests",
            "owned_files": ["tests/test_import.py", "docs/guide.md",
                            "CHANGELOG.md", "README.md"],
        })
        unassigned = waves.parse_contract_ownership(without_session)
        self.assertEqual([row["session_id"] for row in unassigned], [None] * 3)
        self.assertEqual(unassigned[1]["owned_files"], ["search.py", "tests/test_search.py"])
        for rows in (assigned, unassigned):
            self.assertEqual(waves.validate_assignments(rows), rows)

    def test_optional_session_and_unrelated_tables(self):
        text = """
        Worker | Title | Branch | Owned Files
        :--- | ---: | --- | :---:
        **One** | `Render` | `wave/one` | `./ui//app.js`, `ui/./app.css`

        | Worker | Status |
        | --- | --- |
        | Two | waiting |

        | Worker | Title | Session | Branch | Owned Files |
        | --- | --- | --- | --- | --- |
        | __Two__ | **Backend \\| API** | `#35` | wave/two | api.py |
        | Three | Tests | TBD | wave/three | tests/__init__.py |
        """
        rows = waves.parse_contract_ownership(text)
        self.assertEqual(rows[0], {
            "worker": "One", "title": "Render", "session_id": None,
            "branch": "wave/one", "owned_files": ["ui/app.js", "ui/app.css"],
        })
        self.assertEqual([row["session_id"] for row in rows], [None, 35, None])
        self.assertEqual(rows[1]["worker"], "Two")
        self.assertEqual(rows[1]["title"], "Backend | API")
        self.assertEqual(rows[2]["owned_files"], ["tests/__init__.py"])

    def test_normalized_copies_preserve_metadata(self):
        original = dict(self.row, session_id=5, worktree_path="/tmp/worker")
        row, = waves.validate_assignments([original])
        self.assertEqual(row, dict(original, worker="A", title="Alpha", owned_files=["src/a.py"]))
        self.assertEqual(original["worker"], " A ")
        self.assertEqual(original["owned_files"], ["./src//a.py", "src/./a.py"])

    def test_overlap_and_duplicate_branch(self):
        second = dict(self.row, worker="B", branch="feature/beta", owned_files=["src/a.py"])
        with self.assertRaisesRegex(ValueError, "overlap"):
            waves.validate_assignments([self.row, second])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            waves.validate_assignments([self.row, dict(self.row, worker="B", owned_files=["b"])])

    def test_required_fields_and_file_paths(self):
        for key in self.row:
            with self.subTest(missing=key), self.assertRaises(ValueError):
                waves.validate_assignments([{k: v for k, v in self.row.items() if k != key}])
        for key in ("worker", "title"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                waves.validate_assignments([dict(self.row, **{key: "  "})])
        for files in ([], "name", None, [None], [""], [" "], ["./."], ["../name"],
                      ["dir/../name"], ["/etc/absolute"], [r"C:\path"], [r"..\escape"], ["a\0b"]):
            with self.subTest(files=files), self.assertRaises(ValueError):
                waves.validate_assignments([dict(self.row, owned_files=files)])

    def test_bad_branch_names(self):
        bad = ["", "-b", "HEAD", "..", "x..y", ".hidden", "x/.y", "bad.lock", "a//b",
               "/branch", "trailing.", "x@{1}", "x/", "a b", "a\nb", "a\0", "a\x7f"]
        for name in bad + ["x" + ch + "y" for ch in "~^:?*[\\"]:
            with self.subTest(branch=name), self.assertRaises(ValueError):
                waves.validate_assignments([dict(self.row, branch=name)])


class GitEnvironmentTests(unittest.TestCase):
    def test_signing_paths_are_optional_and_prompts_always_disabled(self):
        paths = {"SSH_AUTH_SOCK": "/tmp/test-agent.sock", "GNUPGHOME": "/tmp/test-gnupg"}
        for signing in ({}, paths):
            env = dict(signing, GIT_TERMINAL_PROMPT="1", GIT_DIR="/invalid")
            with self.subTest(signing=signing), patch.dict(os.environ, env, clear=True):
                with patch.object(subprocess, "run") as run:
                    run.return_value = subprocess.CompletedProcess([], 0, stdout=b"")
                    waves._git(Path("."), "status")
                child = run.call_args.kwargs["env"]
                self.assertEqual({key: child[key] for key in paths if key in child}, signing)
                self.assertEqual(child["GIT_TERMINAL_PROMPT"], "0")
                self.assertNotIn("GIT_DIR", child)


@unittest.skipUnless(shutil.which("git"), "requires local Git")
class WaveGitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        isolated = patch.dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home))
        isolated.start()
        self.addCleanup(isolated.stop)
        self.root = home / "project"
        self.root.mkdir()
        self.git(self.root, "init", "-q")
        self.git(self.root, "config", "user.name", "Wave Test")
        self.git(self.root, "config", "user.email", "test@example.invalid")
        self.base = self.commit(self.root, "shared", "initial")

    def git(self, root, *args):
        env = {"PATH": os.environ.get("PATH", os.defpath), "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": os.devnull, "LC_ALL": "C"}
        return subprocess.run(
            ["git", "-C", str(root), *args], shell=False, env=env, check=True,
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
        ).stdout.strip()

    def commit(self, path, name, message):
        (path / name).write_text(message + "\n", encoding="utf-8")
        self.git(path, "add", "--", name)
        self.git(path, "commit", "-qm", message)
        return self.git(path, "rev-parse", "HEAD")

    def worker(self, name, *files):
        path = self.root.parent / ("worker " + name)
        branch = "wave/" + name
        self.git(self.root, "worktree", "add", "-q", "-b", branch, str(path), "HEAD")
        return {"worker": name, "title": "Task " + name, "branch": branch,
                "owned_files": list(files), "worktree_path": path}

    def test_prepare_dry_run_then_switch_to_coordinator_head(self):
        row = self.worker("a", "a")
        wt = row["worktree_path"]
        row["branch"] = "next/a"
        new_base = self.commit(self.root, "shared", "later")
        preview = waves.prepare_wave_branches(str(self.root), [row], dry_run=True)
        self.assertEqual(preview, {
            "base_ref": "HEAD", "base_sha": new_base, "dry_run": True,
            "prepared": [{"worker": "a", "branch": "next/a", "worktree_path": str(wt),
                          "switched": False}],
        })
        self.assertEqual(self.git(wt, "branch", "--show-current"), "wave/a")
        self.assertEqual(self.git(wt, "rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git(wt, "branch", "--list", "next/a"), "")
        with patch.dict(os.environ, GIT_DIR="/invalid", GIT_WORK_TREE="/invalid"):
            result = waves.prepare_wave_branches(self.root, [row])
        self.assertFalse(result["dry_run"])
        self.assertTrue(result["prepared"][0]["switched"])
        self.assertEqual(self.git(wt, "branch", "--show-current"), "next/a")
        self.assertEqual(self.git(wt, "rev-parse", "HEAD"), new_base)

    def test_prepare_preflights_all_workers_before_switching(self):
        first = dict(self.worker("a", "a"), branch="next/a")
        second = self.worker("b", "b")
        (second["worktree_path"] / "untracked").touch()
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run), self.assertRaisesRegex(ValueError, "dirty"):
                waves.prepare_wave_branches(self.root, [first, second], dry_run=dry_run)
        self.assertEqual(self.git(first["worktree_path"], "branch", "--show-current"), "wave/a")

    def test_prepare_rejects_missing_subdirectory_and_foreign_worktrees(self):
        row = self.worker("a", "a")
        subdir = self.root / "subdir"
        subdir.mkdir()
        foreign = self.root.parent / "foreign"
        foreign.mkdir()
        self.git(foreign, "init", "-q")
        for path in (None, self.root / "missing", self.root / "shared", subdir, foreign):
            with self.subTest(path=path), self.assertRaises(ValueError):
                waves.prepare_wave_branches(self.root, [dict(row, worktree_path=path)])

    def test_audit_clean_after_coordinator_advances(self):
        row = self.worker("a", "résumé file")
        tip = self.commit(row["worktree_path"], "résumé file", "worker")
        head = self.commit(self.root, "shared", "coordinator")
        audit = waves.audit_wave_commits(self.root, [row])
        self.assertEqual(audit, {
            "ok": True, "base_ref": "HEAD", "base_sha": head,
            "workers": [{"worker": "a", "branch": "wave/a", "commits": [tip],
                         "changed_files": ["résumé file"], "violations": [],
                         "empty": False, "dirty": False}],
        })
        self.assertIn("[OK]", waves.format_wave_audit(audit))
        del row["worktree_path"]
        self.assertEqual(waves.audit_wave_commits(self.root, [row]), audit)
        row["worktree_path"] = self.root / "missing"
        self.assertEqual(waves.audit_wave_commits(self.root, [row]), audit)

    def test_audit_rejects_each_flag_and_blocks_application(self):
        row = self.worker("a", "a")
        wt = row["worktree_path"]
        for flag in ("empty", "dirty", "violations"):
            if flag == "dirty":
                self.commit(wt, "a", "owned")
                (wt / "shared").write_text("edited")
            elif flag == "violations":
                self.commit(wt, "shared", "out of scope")
            audit = waves.audit_wave_commits(self.root, [row])
            worker, = audit["workers"]
            self.assertFalse(audit["ok"])
            self.assertTrue(worker[flag])
            report = waves.format_wave_audit(audit)
            for text in ("FAIL", "wave/a", flag, f"{len(worker['commits'])} commit"):
                self.assertIn(text, report)
            for dry_run in (True, False):
                with self.subTest(flag=flag, dry_run=dry_run):
                    with self.assertRaisesRegex(ValueError, f"audit.*{flag}"):
                        waves.cherry_pick_wave(self.root, [row], dry_run=dry_run)
            self.assertEqual(self.git(self.root, "rev-parse", "HEAD"), self.base)
        self.assertEqual(worker["violations"], ["shared"])
        self.assertIn("shared", report)

    def test_audit_checks_both_sides_of_rename_with_literal_newline(self):
        row = self.worker("a", "a")
        wt = row["worktree_path"]
        self.git(wt, "mv", "shared", "two\nlines")
        self.git(wt, "commit", "-qm", "rename")
        audit = waves.audit_wave_commits(self.root, [row])
        self.assertEqual(audit["workers"][0]["violations"], ["shared", "two\nlines"])
        self.assertEqual(len(waves.format_wave_audit(audit).splitlines()), 2)

    def test_dry_run_and_apply_follow_worker_and_commit_order(self):
        b = self.worker("b", "b")
        a = self.worker("a", "a")
        last = self.commit(a["worktree_path"], "a", "A")
        first = self.commit(b["worktree_path"], "b", "B1")
        second = self.commit(b["worktree_path"], "b", "B2")
        plan = [first, second, last]
        preview = waves.cherry_pick_wave(self.root, [b, a])
        self.assertEqual(preview, {
            "ok": True, "dry_run": True, "orig_head": self.base, "planned": plan, "landed": [],
            "aborted": False, "rolled_back_to": None, "failed_commit": None,
        })
        self.assertEqual(self.git(self.root, "rev-parse", "HEAD"), self.base)
        self.assertFalse((self.root / "b").exists())
        result = waves.cherry_pick_wave(self.root, [b, a], dry_run=False)
        self.assertEqual(result, dict(preview, dry_run=False, landed=plan))
        log = self.git(self.root, "log", "--format=%s", "--reverse", self.base + "..HEAD")
        self.assertEqual(log, "B1\nB2\nA")
        self.assertEqual((self.root / "b").read_text(), "B2\n")
        self.assertEqual(self.git(self.root, "status", "--porcelain"), "")

    def test_no_gpg_sign_overrides_only_the_requested_cherry_picks(self):
        row = self.worker("a", "a")
        tip = self.commit(row["worktree_path"], "a", "A")
        self.git(self.root, "config", "commit.gpgsign", "true")
        # Fail signing deterministically without contacting a real key agent.
        self.git(self.root, "config", "gpg.program", os.devnull)
        with self.assertRaisesRegex(ValueError, "no_gpg_sign"):
            waves.cherry_pick_wave(self.root, [row], dry_run=False, no_gpg_sign="false")
        self.assertTrue(waves.cherry_pick_wave(self.root, [row], dry_run=False)["aborted"])
        result = waves.cherry_pick_wave(self.root, [row], dry_run=False, no_gpg_sign=True)
        self.assertEqual(result["landed"], [tip])
        self.assertEqual(self.git(self.root, "config", "commit.gpgsign"), "true")

    def test_dirty_destination_allows_preview_only(self):
        row = self.worker("a", "a")
        tip = self.commit(row["worktree_path"], "a", "A")
        (self.root / "local").write_text("unsaved")
        self.assertEqual(waves.cherry_pick_wave(self.root, [row])["planned"], [tip])
        with self.assertRaisesRegex(ValueError, "dirty"):
            waves.cherry_pick_wave(self.root, [row], dry_run=False)
        self.assertEqual((self.root / "local").read_text(), "unsaved")
        self.assertEqual(self.git(self.root, "rev-parse", "HEAD"), self.base)

    def test_preserves_an_in_progress_merge_with_clean_status(self):
        row = self.worker("a", "a")
        self.commit(row["worktree_path"], "a", "A")
        other = self.worker("other", "other")
        self.git(other["worktree_path"], "commit", "--allow-empty", "-qm", "empty")
        self.git(self.root, "merge", "--no-ff", "--no-commit", other["branch"])
        merge_head = self.git(self.root, "rev-parse", "MERGE_HEAD")
        self.assertEqual(self.git(self.root, "status", "--porcelain"), "")
        with self.assertRaisesRegex(ValueError, "in progress"):
            waves.cherry_pick_wave(self.root, [row], dry_run=False)
        self.assertEqual(self.git(self.root, "rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git(self.root, "rev-parse", "MERGE_HEAD"), merge_head)

    def test_conflict_aborts_and_rolls_back_earlier_pick_to_original_head(self):
        a = self.worker("a", "a")
        b = self.worker("b", "shared")
        first = self.commit(a["worktree_path"], "a", "A")
        conflict = self.commit(b["worktree_path"], "shared", "B")
        orig = self.commit(self.root, "shared", "coordinator")
        with patch.object(waves, "_git", wraps=waves._git) as git:
            result = waves.cherry_pick_wave(self.root, [a, b], base_ref=self.base, dry_run=False)
        self.assertEqual(result, {
            "ok": False, "dry_run": False, "orig_head": orig, "planned": [first, conflict],
            "landed": [], "aborted": True, "failed_commit": conflict, "rolled_back_to": orig,
        })
        actions = [c.args[1:] for c in git.call_args_list if c.args[1] in ("cherry-pick", "reset")]
        self.assertEqual(actions, [("cherry-pick", first), ("cherry-pick", conflict),
                                   ("cherry-pick", "--abort"), ("reset", "--hard", orig)])
        self.assertEqual(self.git(self.root, "rev-parse", "HEAD"), orig)
        self.assertEqual(self.git(self.root, "status", "--porcelain"), "")
        self.assertFalse((self.root / ".git" / "CHERRY_PICK_HEAD").exists())
        self.assertFalse((self.root / "a").exists())
        self.assertEqual((self.root / "shared").read_text(), "coordinator\n")
