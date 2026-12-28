"""Session recovery and handoff export using a private temporary directory."""
from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import sqlite3
import tempfile
import unittest

from orbit_lib import orbit_db as store
from orbit_lib import orbit_recovery as recovery


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.db = stack.enter_context(store.open_directory(self.root / "accounts.sqlite3"))
        self.pid = store.create_project(self.db, "Orbit", str(self.root))["id"]
        self.group = store.create_group(self.db, self.pid, "Wave 3")
        self.gid = self.group["id"]

    def session(self, state, **kwargs):
        return store.create_session(self.db, self.pid, state=state, **kwargs)

    def test_reconcile_preserves_live_ids_and_posts_once_per_active_group(self):
        other = store.create_group(self.db, self.pid, "Other")["id"]
        paused = store.create_group(self.db, self.pid, "Paused", status="paused")["id"]
        stale = [
            self.session("starting", group_id=self.gid),
            self.session("waiting", group_id=self.gid),
            self.session("running", group_id=other),
            self.session("running", group_id=paused),
            self.session("waiting"),
        ]
        live = self.session("running", group_id=self.gid)
        unchanged = [live] + [self.session(state) for state in ("idle", "exited", "error")]
        active = [live["id"]]
        updated = recovery.reconcile_stale_sessions(self.db, active_session_ids=active)
        self.assertCountEqual([s["id"] for s in updated], [s["id"] for s in stale])
        for row in updated:
            self.assertEqual(row["state"], "exited")
            self.assertEqual(row, store.get_session(self.db, row["id"]))
        for row in unchanged:
            self.assertEqual(store.get_session(self.db, row["id"]), row)

        self.assertEqual(recovery.reconcile_stale_sessions(self.db, active_session_ids=active), [])
        self.assertEqual(store.list_group_events(self.db, paused), [])
        for gid in (self.gid, other):
            note, = store.list_group_events(self.db, gid)
            self.assertEqual(note["kind"], "state")
            for row in stale:
                if row["group_id"] == gid:
                    self.assertRegex(note["summary"], rf"\b{row['id']}\b")
            self.assertNotRegex(note["summary"], rf"\b{live['id']}\b")

    def test_reconcile_can_suppress_board_notes(self):
        row = self.session("running", group_id=self.gid)
        updated, = recovery.reconcile_stale_sessions(self.db, post_board_note=False)
        self.assertEqual((updated["id"], updated["state"]), (row["id"], "exited"))
        self.assertEqual(store.list_group_events(self.db, self.gid), [])

    def test_invalid_active_ids_cannot_expire_a_live_session(self):
        live = self.session("running", group_id=self.gid)
        for invalid in (True, str(live["id"]), -1):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                recovery.reconcile_stale_sessions(self.db, active_session_ids=[invalid])
        self.assertEqual(store.get_session(self.db, live["id"]), live)
        self.assertEqual(store.list_group_events(self.db, self.gid), [])

    def test_failed_board_note_rolls_back_the_whole_reconciliation(self):
        first = self.session("running", group_id=self.gid)
        second = self.session("starting", group_id=self.gid)
        self.db.execute("""CREATE TEMP TRIGGER reject_note BEFORE INSERT ON group_events
                           BEGIN SELECT RAISE(ABORT, 'Simulated write error'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            recovery.reconcile_stale_sessions(self.db)
        self.assertEqual(store.get_session(self.db, first["id"]), first)
        self.assertEqual(store.get_session(self.db, second["id"]), second)
        self.assertFalse(self.db.in_transaction)
        self.db.execute("DROP TRIGGER reject_note")
        self.assertEqual(len(recovery.reconcile_stale_sessions(self.db)), 2)
        self.assertEqual(len(store.list_group_events(self.db, self.gid)), 1)

    def test_reconciliation_and_snapshot_respect_caller_transaction(self):
        row = self.session("waiting", group_id=self.gid)
        self.db.execute("BEGIN")
        recovery.reconcile_stale_sessions(self.db)
        snapshot = recovery.export_group_snapshot(self.db, self.gid)
        self.assertEqual(snapshot["sessions"][0]["state"], "exited")
        self.db.rollback()
        self.assertEqual(store.get_session(self.db, row["id"]), row)
        self.assertEqual(store.list_group_events(self.db, self.gid), [])

    def test_relaunch_prefers_worktree_and_preserves_metadata_without_mutation(self):
        worktree = self.root / "worker"
        worktree.mkdir()
        with self.db:
            self.db.execute("INSERT INTO accounts(id, label) VALUES(42, 'Example')")
        row = self.session("exited", group_id=self.gid, role="worker", harness="codex",
                           mode="structured", title="Build", worktree_path=str(worktree),
                           account_id=42, external_id="conversation-12")
        for resume in (True, False):
            with self.subTest(resume=resume):
                spec = recovery.build_relaunch_spec(self.db, row["id"], resume=resume)
                self.assertEqual(spec, {
                    "project_id": self.pid, "group_id": self.gid, "role": "worker",
                    "harness": "codex", "mode": "structured", "title": "Build",
                    "cwd": str(worktree), "worktree_path": str(worktree), "account_id": 42,
                    "external_id": "conversation-12" if resume else None,
                    "replaced_session_id": row["id"], "cwd_fallback": False,
                })
        self.assertEqual(store.list_sessions(self.db), [row])

    def test_relaunch_uses_saved_directory_then_project_when_worktree_disappears(self):
        cwd = self.root / "saved"
        worktree = self.root / "checkout"
        cwd.mkdir()
        worktree.mkdir()
        row = self.session("error", cwd=str(cwd), worktree_path=str(worktree))
        worktree.rmdir()
        spec = recovery.build_relaunch_spec(self.db, row["id"])
        self.assertEqual(spec["cwd"], str(cwd))
        self.assertIs(spec["cwd_fallback"], True)
        self.assertIsNone(spec["worktree_path"])
        self.assertIsNone(spec["external_id"])

        cwd.rmdir()
        worktree.touch()  # An existing file is not a valid checkout.
        spec = recovery.build_relaunch_spec(self.db, row["id"])
        self.assertEqual(spec["cwd"], str(self.root))
        self.assertIsNone(spec["worktree_path"])
        self.assertIs(spec["cwd_fallback"], True)

    def test_relaunch_without_worktree_uses_existing_session_directory(self):
        cwd = self.root / "saved"
        cwd.mkdir()
        row = self.session("idle", cwd=str(cwd), external_id="thread-42")
        spec = recovery.build_relaunch_spec(self.db, row["id"])
        self.assertEqual(spec["cwd"], str(cwd))
        self.assertFalse(spec["cwd_fallback"])
        self.assertIsNone(spec["worktree_path"])
        self.assertEqual(spec["external_id"], "thread-42")
        with self.assertRaises(ValueError):
            recovery.build_relaunch_spec(self.db, row["id"], resume="false")

    def test_relaunch_rejects_missing_and_active_sessions(self):
        with self.assertRaises(LookupError):
            recovery.build_relaunch_spec(self.db, 999)
        for state in ("starting", "running", "waiting"):
            row = self.session(state)
            with self.subTest(state=state), self.assertRaises(ValueError):
                recovery.build_relaunch_spec(self.db, row["id"])

    def test_snapshot_empty_and_missing_group(self):
        with self.assertRaises(LookupError):
            recovery.export_group_snapshot(self.db, 999)
        snapshot = recovery.export_group_snapshot(self.db, self.gid)
        self.assertEqual(set(snapshot), {"group", "sessions", "handoffs", "markdown"})
        self.assertEqual(snapshot["group"], self.group)
        self.assertEqual(snapshot["sessions"], [])
        self.assertEqual(snapshot["handoffs"], [])
        self.assertRegex(snapshot["markdown"], r"(?m)^#+ .*Wave 3")
        self.assertIn("No handoffs", snapshot["markdown"])

    def test_snapshot_zero_and_invalid_limits(self):
        store.add_group_event(self.db, self.gid, "handoff", "Recent post")
        snapshot = recovery.export_group_snapshot(self.db, self.gid, max_events=0)
        self.assertEqual(snapshot["handoffs"], [])
        self.assertNotIn("Recent post", snapshot["markdown"])
        for limit in (-1, True, 1.5):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                recovery.export_group_snapshot(self.db, self.gid, max_events=limit)

    def test_markdown_redacts_sensitive_lines_and_renders_board_text_literally(self):
        self.session("exited", group_id=self.gid, title="Private title")
        examples = ["Authorization: <example>", "api_key=<example>", "0x" + "0" * 64]
        store.add_group_event(self.db, self.gid, "summary",
                              "\n".join(["Build complete", *examples, "## Posted text"]))
        store.add_group_event(self.db, self.gid, "handoff", "seed phrase:\n<placeholder>")
        markdown = recovery.export_group_snapshot(self.db, self.gid)["markdown"]
        self.assertIn("Build complete", markdown)
        self.assertIn("[redacted]", markdown)
        self.assertNotIn("\n## Posted text", markdown)
        for text in [*examples, "<placeholder>", "Private title", str(self.root)]:
            self.assertNotIn(text, markdown)

    def test_snapshot_limits_recent_handoffs_after_filtering_and_omits_private_metadata(self):
        other = store.create_group(self.db, self.pid, "Other")["id"]
        self.session("running", group_id=other)
        member = self.session("exited", group_id=self.gid, external_id="example-conversation")
        store.add_group_event(self.db, self.gid, "handoff", "Superseded")
        current = store.add_group_event(self.db, self.gid, "summary", "Tests passed")
        for _ in range(101):  # More than one default board page.
            store.add_group_event(self.db, self.gid, "dispatch", "Skipped prompt")
        final = store.add_group_event(self.db, self.gid, "handoff", "Ready to review",
                                      session_id=member["id"])
        store.add_group_event(self.db, other, "summary", "Unrelated")
        store.add_group_event(self.db, self.gid, "board", "Chatter")

        snapshot = recovery.export_group_snapshot(self.db, self.gid, max_events=2)
        self.assertEqual(snapshot["sessions"], [member])
        self.assertEqual(snapshot["handoffs"], [current, final])
        markdown = snapshot["markdown"]
        for text in ("Wave 3", "Tests passed", "Ready to review"):
            self.assertIn(text, markdown)
        for text in ("Superseded", "Skipped prompt", "Unrelated", "Chatter", member["external_id"]):
            self.assertNotIn(text, markdown)
