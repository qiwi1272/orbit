"""Offline checks for schema-1 portability using disposable Orbit directories."""
from __future__ import annotations

from contextlib import ExitStack
from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("orbit_portable", ROOT / "orbit_lib" / "orbit_portable.py")
portable = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(portable)
store = portable.store


class RemapTests(unittest.TestCase):
    def test_longest_prefix_root_and_boundaries(self):
        pairs = [("/home/a/", "/srv/"), ["/home/a/work///", "/opt/repo/"]]
        for path, expected in (
            ("/home/a/work/tree/", "/opt/repo/tree"), ("/home/a/work", "/opt/repo"),
            ("/home/a/", "/srv"), ("/home/ab/", "/home/ab"), ("/home/a/work2", "/srv/work2"),
            ("/", "/"), ("", ""),
        ):
            with self.subTest(path=path):
                self.assertEqual(portable.remap_path(path, pairs), expected)
        self.assertEqual(portable.remap_path("/a/b", [("/", "/tmp")]), "/tmp/a/b")
        self.assertEqual(portable.remap_path("/", [("/", "/tmp/")]), "/tmp")
        self.assertEqual(portable.remap_path("/a/b", [("/a", "/")]), "/b")
        self.assertEqual(portable.remap_path("/a/b", [("/", "/tmp"), ("/a", "/x")]), "/x/b")

    def test_rejects_invalid_paths_and_even_unused_pairs(self):
        for path in (None, 4, b"path", "x\x00y"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                portable.remap_path(path, [])
        for pairs in (None, {}, "", ["ab"], [("a",)], [("a", "b", "c")], [(None, "x")],
                      [("a", "")], [("", "b")], [("a\x00", "b")], [("/", "/"), ("a", "b\x00")]):
            with self.subTest(pairs=pairs), self.assertRaises(ValueError):
                portable.remap_path("/a", pairs)


def populate(db, name):
    with db:
        aid = db.execute("INSERT INTO accounts(label,email,kind,tier) VALUES(?,?,'g','Plus')",
                         (name, name + "@example.org")).lastrowid
        db.execute("INSERT INTO preferences VALUES(?, 'yes')", (name,))
        db.execute("INSERT INTO conversations VALUES(?, 'header-1', 'Résumé', '/src', 12)", (aid,))
    pid = store.create_project(db, name, "/src", default_harness="shell", created_at=10)["id"]
    gid = store.create_group(db, pid, name, use_worktrees=True, status="paused", created_at=11)["id"]
    sid = store.create_session(
        db, pid, group_id=gid, role="coordinator", title="Review", account_id=aid,
        state="running", mode="structured", harness="codex", external_id="resume-1",
        cwd="/src/code", worktree_path="/src/tree", created_at=12,
    )["id"]
    store.update_session(db, sid, state="waiting", updated_at=13)
    store.update_group(db, gid, coordinator_session_id=sid)
    store.add_group_event(db, gid, "handoff", "Ready", session_id=sid, created_at=14)
    store.update_project(db, pid, archived=True)


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.source = stack.enter_context(store.open_directory(self.root / "source.db"))
        self.target = stack.enter_context(store.open_directory(self.root / "target.db"))
        populate(self.source, "Example")
        self.bundle = portable.export_bundle(self.source, include_conversations=True)

    def test_round_trip_rebuilds_links_and_only_restores_exited_sessions(self):
        populate(self.target, "Local")  # All the source IDs already exist here.
        with self.target:
            # Stagger IDs so accidentally using a different table's map would fail.
            self.target.executemany("UPDATE sqlite_sequence SET seq=? WHERE name=?",
                                    [(10, "accounts"), (20, "chat_groups"), (30, "sessions")])
        bundle = self.bundle
        self.assertEqual(bundle["schema"], 1)
        self.assertEqual(bundle["orbit_version"], "0.16.1")
        self.assertIs(type(bundle["exported_at"]), int)
        self.assertEqual(bundle["sessions"][0]["state"], "exited")
        self.assertNotIn("pid", bundle["sessions"][0])
        self.assertEqual(store.list_sessions(self.source)[0]["state"], "waiting")
        bundle["sessions"][0].update(state="running", pid=123)
        original = deepcopy(bundle)
        result = portable.import_bundle(self.target, bundle, dry_run=False,
                                        remaps=[["/src", str(self.root)]])
        self.assertEqual(bundle, original)
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["counts"], {
            "accounts": {"added": 1, "updated": 0, "skipped": 0}, "preferences": {"set": 1},
            "projects": {"added": 1, "matched": 0}, "groups": {"added": 1, "matched": 0},
            "sessions": {"added": 1, "skipped": 0}, "events": {"added": 1, "skipped": 0},
            "conversations": {"added": 1, "skipped": 0},
        })
        restored = portable.export_bundle(self.target, include_conversations=True)
        for section in ("accounts", "projects", "groups", "sessions", "events"):
            self.assertNotEqual(restored[section][1]["id"], bundle[section][0]["id"])
        self.assertEqual(restored["preferences"], {"Local": "yes", "Example": "yes"})
        self.assertEqual(restored["accounts"][1], dict(bundle["accounts"][0], id=11))
        self.assertEqual(restored["projects"][1], dict(bundle["projects"][0], id=2,
                                                      root_path=str(self.root)))
        self.assertEqual(restored["groups"][1], dict(bundle["groups"][0], id=21, project_id=2,
                                                    coordinator_session_id=31))
        self.assertEqual(store.get_session(self.target, 31), {
            **{k: v for k, v in bundle["sessions"][0].items() if k != "pid"},
            "id": 31, "account_id": 11, "project_id": 2, "group_id": 21, "state": "exited",
            "cwd": str(self.root / "code"), "worktree_path": str(self.root / "tree"),
        })
        self.assertEqual(restored["events"][1], dict(bundle["events"][0], id=2,
                                                    group_id=21, session_id=31))
        self.assertEqual(restored["conversations"][1], dict(bundle["conversations"][0], account_id=11))
        self.assertEqual(self.target.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_options_drop_session_references_and_private_preferences(self):
        with self.source:
            self.source.executemany("INSERT INTO preferences VALUES(?, '/host')",
                                    [(k,) for k in portable.EXCLUDED_PREF_KEYS])
            self.source.executemany("INSERT INTO preferences VALUES(?, 'omit-me')",
                                    [("pairing_token",), ("ForgejoToken",), ("approved",), ("oauth",)])
        default = portable.export_bundle(self.source)
        self.assertEqual(default["preferences"], {"Example": "yes"})
        self.assertEqual(default["conversations"], [])
        self.assertEqual(len(default["sessions"]), 1)
        self.assertEqual(len(default["events"]), 1)
        host = portable.export_bundle(self.source, include_host_paths=True, include_events=False)
        self.assertEqual(host["preferences"],
                         {"Example": "yes", **dict.fromkeys(portable.EXCLUDED_PREF_KEYS, "/host")})
        self.assertEqual(host["events"], [])
        reduced = portable.export_bundle(self.source, include_sessions=False)
        self.assertEqual(reduced["sessions"], [])
        self.assertIsNone(reduced["groups"][0]["coordinator_session_id"])
        self.assertIsNone(reduced["events"][0]["session_id"])
        portable.import_bundle(self.target, reduced, dry_run=False)
        self.assertIsNone(store.list_group_events(self.target, 1)[0]["session_id"])

    def test_redacts_notes_summaries_and_untrusted_input(self):
        marker = "aB" * 32
        note = "token=example " + marker
        with self.source:
            self.source.execute("ALTER TABLE accounts ADD COLUMN notes TEXT")
            self.source.execute("ALTER TABLE accounts ADD COLUMN private_data TEXT")
            self.source.execute("UPDATE accounts SET notes=?, private_data='omit-me'", (note,))
        store.update_project(self.source, 1, notes=note)
        store.add_group_event(self.source, 1, "board", note)
        bundle = portable.export_bundle(self.source)
        expected = "token=[redacted] [redacted]"
        self.assertEqual(bundle["accounts"][0]["notes"], expected)
        self.assertNotIn("private_data", bundle["accounts"][0])
        self.assertEqual(bundle["projects"][0]["notes"], expected)
        self.assertEqual(bundle["events"][1]["summary"], expected)
        self.assertEqual(store.get_project(self.source, 1)["notes"], note)
        bundle["events"][0]["summary"] = note
        bundle["projects"][0]["notes"] = note
        portable.import_bundle(self.target, bundle, dry_run=False)
        self.assertEqual(store.get_project(self.target, 1)["notes"], expected)
        self.assertEqual(store.list_group_events(self.target, 1)[0]["summary"], expected)

    def test_masking_at_text_limit_still_round_trips(self):
        suffix = " token=x"
        summary = "z" * (store.MAX_SUMMARY_LEN - len(suffix)) + suffix
        store.add_group_event(self.source, 1, "info", summary)
        bundle = portable.export_bundle(self.source)
        text = bundle["events"][-1]["summary"]
        self.assertLessEqual(len(text), store.MAX_SUMMARY_LEN)
        self.assertNotIn(suffix, text)
        portable.import_bundle(self.target, bundle, dry_run=False)
        self.assertEqual(store.list_group_events(self.target, 1)[-1]["summary"], text)

    def test_export_includes_history_beyond_one_board_page(self):
        with self.source:
            self.source.executemany(
                "INSERT INTO group_events(group_id,created_at,kind,summary) VALUES(1,?,'info','Ok')",
                ((ts,) for ts in range(1000)),
            )
        bundle = portable.export_bundle(self.source)
        self.assertEqual(len(bundle["events"]), 1001)
        portable.import_bundle(self.target, bundle, dry_run=False)
        result = portable.import_bundle(self.target, bundle)
        self.assertEqual(result["counts"]["events"], {"added": 0, "skipped": 1001})

    def test_same_email_distinct_kinds_keep_their_own_headers(self):
        with self.source:
            self.source.execute("INSERT INTO accounts(label,email,kind) "
                                "VALUES('Enterprise','example@example.org','e')")
            self.source.execute("INSERT INTO conversations VALUES(2,'header-1','Other',NULL,15)")
        store.create_session(self.source, 1, account_id=2)
        bundle = portable.export_bundle(self.source, include_conversations=True)
        portable.import_bundle(self.target, bundle, dry_run=False)
        repeat = portable.import_bundle(self.target, bundle, dry_run=False)
        self.assertEqual(repeat["counts"]["accounts"], {"added": 0, "updated": 0, "skipped": 2})
        self.assertEqual(repeat["counts"]["conversations"], {"added": 0, "skipped": 2})
        self.assertEqual(repeat["counts"]["sessions"], {"added": 0, "skipped": 2})
        self.assertEqual(store.get_session(self.target, 2)["account_id"], 2)
        self.assertIsNone(store.get_session(self.target, 2)["group_id"])
        self.assertEqual(portable.export_bundle(self.target, include_conversations=True)["conversations"],
                         bundle["conversations"])

    def test_preview_is_read_only_and_counts_duplicates_within_bundle(self):
        missing = self.root / "missing"
        remaps = [("/src", str(missing))]
        bundle = self.bundle
        for section in ("sessions", "events"):
            bundle[section].append(dict(bundle[section][0], id=8))
        bundle["groups"][0]["coordinator_session_id"] = 8
        bundle["events"][0]["session_id"] = 8
        bundle["conversations"] *= 2
        before = self.target.total_changes
        self.target.execute("PRAGMA query_only=ON")
        with self.assertRaises(ValueError):
            portable.import_bundle(self.target, bundle, mode="replace")
        preview = portable.import_bundle(self.target, bundle, remaps=remaps)
        self.assertEqual(self.target.total_changes, before)
        self.assertFalse(self.target.in_transaction)
        self.assertEqual(len(preview["warnings"]), 1)
        self.assertIn(str(missing), preview["warnings"][0])
        for section in ("sessions", "events", "conversations"):
            self.assertEqual(preview["counts"][section], {"added": 1, "skipped": 1})
        self.target.execute("PRAGMA query_only=OFF")
        applied = portable.import_bundle(self.target, bundle, remaps=remaps, dry_run=False)
        self.assertEqual(preview, dict(applied, dry_run=True))
        self.assertEqual(store.get_group(self.target, 1)["coordinator_session_id"], 1)
        self.assertEqual(store.list_group_events(self.target, 1)[0]["session_id"], 1)

    def test_merge_matches_case_insensitively_and_is_repeatable(self):
        populate(self.target, "Example")
        with self.target:
            self.target.execute("UPDATE accounts SET email=lower(email), label='Old'")
        store.update_project(self.target, 1, notes="Old")
        store.update_group(self.target, 1, status="active")
        first = portable.import_bundle(self.target, self.bundle, dry_run=False)
        self.assertEqual(first["counts"]["accounts"], {"added": 0, "updated": 1, "skipped": 0})
        self.assertEqual(store.list_accounts(self.target)[0]["label"], "Example")
        self.assertEqual(store.get_project(self.target, 1)["notes"], "")
        self.assertEqual(store.get_group(self.target, 1)["status"], "paused")
        before = list(self.target.iterdump())
        second = portable.import_bundle(self.target, self.bundle, dry_run=False)
        self.assertEqual(second["counts"], {
            "accounts": {"added": 0, "updated": 0, "skipped": 1}, "preferences": {"set": 1},
            "projects": {"added": 0, "matched": 1}, "groups": {"added": 0, "matched": 1},
            "sessions": {"added": 0, "skipped": 1}, "events": {"added": 0, "skipped": 1},
            "conversations": {"added": 0, "skipped": 1},
        })
        self.assertEqual(list(self.target.iterdump()), before)
        self.assertEqual(store.get_session(self.target, 1)["state"], "waiting")

    def test_replace_clears_all_sections_and_preserves_distinct_source_rows(self):
        populate(self.target, "Local")
        self.bundle["sessions"].append(dict(self.bundle["sessions"][0], id=42))
        self.target.execute("PRAGMA query_only=ON")
        preview = portable.import_bundle(self.target, self.bundle, mode="replace")
        self.target.execute("PRAGMA query_only=OFF")
        result = portable.import_bundle(self.target, self.bundle, mode="replace", dry_run=False)
        self.assertEqual(preview, dict(result, dry_run=True))
        restored = portable.export_bundle(self.target, include_conversations=True)
        self.assertEqual(restored["preferences"], {"Example": "yes"})
        for section in ("accounts", "projects", "groups", "events", "conversations"):
            self.assertEqual(len(restored[section]), 1)
        self.assertEqual(restored["accounts"][0]["label"], "Example")
        self.assertEqual(len(restored["sessions"]), 2)
        self.assertEqual(restored["groups"][0]["coordinator_session_id"], restored["sessions"][0]["id"])

    def test_replace_preview_detects_conflicting_account_identity(self):
        duplicate = dict(self.bundle["accounts"][0], id=2, email="example@example.org")
        self.bundle["accounts"].append(duplicate)
        for dry_run in (True, False):
            with self.assertRaises(ValueError):
                portable.import_bundle(self.target, self.bundle, mode="replace", dry_run=dry_run)
        self.assertEqual(self.target.total_changes, 0)

    def test_late_insert_failure_rolls_back_entire_replace_inside_caller_transaction(self):
        populate(self.target, "Local")
        self.target.execute("CREATE TEMP TRIGGER fail BEFORE INSERT ON conversations "
                            "BEGIN SELECT RAISE(ABORT, 'injected'); END")
        self.target.execute("INSERT INTO preferences VALUES('pending','yes')")
        before = list(self.target.iterdump())
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected"):
            portable.import_bundle(self.target, self.bundle, mode="replace", dry_run=False)
        self.assertTrue(self.target.in_transaction)
        self.assertEqual(list(self.target.iterdump()), before)
        self.target.rollback()
        self.assertFalse(self.target.in_transaction)

    def test_validation_rejects_malformed_bundles_before_writing(self):
        for invalid in (False, 1.0, 2, "1"):
            with self.subTest(schema=invalid), self.assertRaises(ValueError):
                portable.validate_bundle(dict(self.bundle, schema=invalid))
        for section in ("accounts", "preferences", "projects", "groups", "sessions",
                        "events", "conversations"):
            with self.subTest(section=section), self.assertRaises(ValueError):
                portable.validate_bundle({k: v for k, v in self.bundle.items() if k != section})
            with self.subTest(section=section), self.assertRaises(ValueError):
                portable.validate_bundle(dict(self.bundle, **{section: 42}))
        for section, field, value in (
            ("projects", "default_harness", "other"), ("groups", "status", "other"),
            ("sessions", "harness", "other"), ("sessions", "role", "other"),
            ("sessions", "mode", "other"), ("events", "kind", "other"),
            ("groups", "coordinator_session_id", 5), ("sessions", "account_id", True),
            ("events", "session_id", 9), ("conversations", "account_id", 8),
            ("sessions", "cwd", "bad\x00path"), ("accounts", "id", -1),
        ):
            invalid = deepcopy(self.bundle)
            invalid[section][0][field] = value
            with self.subTest(section=section, field=field), self.assertRaises(ValueError):
                portable.import_bundle(self.target, invalid, mode="replace", dry_run=False)
        self.assertEqual(self.target.total_changes, 0)

    def test_import_options_checked_even_for_empty_bundle(self):
        empty = portable.export_bundle(self.target)
        for options in ({"mode": "other"}, {"dry_run": 0}, {"dry_run": "true"}, {"remaps": [[]]}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                portable.import_bundle(self.target, empty, **options)


class FileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "export.json"
        self.bundle = {"schema": 1, "accounts": [], "preferences": {"name": "München"},
                       "projects": [], "groups": [], "sessions": [], "events": [], "conversations": []}

    def test_private_atomic_replace_and_cleanup_on_error(self):
        self.path.write_text("old")
        self.path.chmod(0o644)
        with patch.object(portable.os, "replace", side_effect=OSError("injected")):
            with self.assertRaises(OSError):
                portable.write_bundle_file(self.path, self.bundle)
        self.assertEqual(self.path.read_text(), "old")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(portable.write_bundle_file(str(self.path), self.bundle), self.path)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(portable.read_bundle_file(self.path), self.bundle)

    def test_reject_symlinks_and_nonregular_inputs(self):
        target = self.path.with_name("real.json")
        target.write_text(json.dumps(self.bundle))
        self.path.symlink_to(target)
        with self.assertRaises(OSError):
            portable.read_bundle_file(self.path)
        with self.assertRaises(PermissionError):
            portable.write_bundle_file(self.path, self.bundle)
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(target.read_text(), json.dumps(self.bundle))
        fifo = self.path.with_name("pipe")
        os.mkfifo(fifo)
        for path in (self.path.parent, fifo):
            with self.subTest(path=path), self.assertRaises(ValueError):
                portable.read_bundle_file(path)

    def test_size_limit_counts_encoded_bytes_and_file_bytes(self):
        limit = portable.MAX_BUNDLE_BYTES
        self.assertEqual(limit, 8 * 1024 * 1024)
        self.path.write_bytes(json.dumps(self.bundle).encode().ljust(limit))
        self.assertEqual(portable.read_bundle_file(self.path), self.bundle)
        with self.path.open("ab") as stream:
            stream.write(b" ")
        with self.assertRaises(ValueError):
            portable.read_bundle_file(self.path)
        huge = dict(self.bundle, preferences={"name": "ü" * (limit // 2)})
        with self.assertRaises(ValueError):
            portable.validate_bundle(huge)
        with self.assertRaises(ValueError):
            portable.write_bundle_file(self.path, huge)
        self.assertEqual(self.path.stat().st_size, limit + 1)

    def test_bad_file_content(self):
        for payload in (b"\xff", b"{", b"null", b'{"schema":1}'):
            self.path.write_bytes(payload)
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                portable.read_bundle_file(self.path)


if __name__ == "__main__":
    unittest.main()
