"""Unit tests for orbit_db.py schema, migrations, validation, and CRUD helpers."""
from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import unittest

import orbit
from orbit_lib import orbit_db as db_store


class OrbitDbTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db_path = self.root / ".orbit-agy" / "accounts.sqlite3"

    def test_permissions_and_pragmas(self):
        with db_store.open_directory(self.db_path) as db:
            self.assertEqual(self.db_path.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(self.db_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(db.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA secure_delete").fetchone()[0], 1)
            tables = {
                row[0]
                for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            for expected in (
                "accounts",
                "preferences",
                "conversations",
                "projects",
                "chat_groups",
                "sessions",
                "group_events",
            ):
                self.assertIn(expected, tables)

    def test_migration_from_v05_preserves_accounts(self):
        self.db_path.parent.mkdir(mode=0o700, parents=True)
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE accounts(id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT, "
            "email TEXT COLLATE NOCASE, kind TEXT, UNIQUE(email,kind))"
        )
        conn.execute("INSERT INTO accounts(id, label, email, kind) VALUES(4, 'Legacy', 'legacy@example.org', 'g')")
        conn.commit()
        conn.close()

        with orbit.open_directory(self.db_path) as db:
            accounts = db_store.list_accounts(db)
            self.assertEqual(len(accounts), 1)
            self.assertEqual(accounts[0]["id"], 4)
            self.assertEqual(accounts[0]["email"], "legacy@example.org")
            proj = db_store.create_project(db, "Demo", "/tmp/demo")
            self.assertEqual(proj["default_harness"], "agy")
            self.assertIs(proj["archived"], False)

    def test_projects_crud_and_validation(self):
        with db_store.open_directory(self.db_path) as db:
            p1 = db_store.create_project(db, "Orbit", "/tmp/orbit/", default_harness="codex", notes="line1\nline2", created_at=100)
            self.assertEqual(p1["root_path"], "/tmp/orbit")
            self.assertEqual(p1["default_harness"], "codex")
            self.assertEqual(p1["notes"], "line1\nline2")
            self.assertEqual(p1["created_at"], 100)
            self.assertIs(p1["archived"], False)

            p2 = db_store.create_project(db, "Side", "/tmp/side", created_at=101)
            self.assertEqual([p["id"] for p in db_store.list_projects(db)], [p1["id"], p2["id"]])

            updated = db_store.update_project(db, p2["id"], name="Side B", archived=True)
            self.assertEqual(updated["name"], "Side B")
            self.assertIs(updated["archived"], True)
            self.assertEqual([p["id"] for p in db_store.list_projects(db)], [p1["id"]])
            self.assertEqual([p["id"] for p in db_store.list_projects(db, include_archived=True)], [p1["id"], p2["id"]])

            self.assertTrue(db_store.delete_project(db, p2["id"]))
            self.assertFalse(db_store.delete_project(db, p2["id"]))
            self.assertIsNone(db_store.get_project(db, p2["id"]))

            with self.assertRaises(ValueError):
                db_store.create_project(db, "Bad", "relative/path")
            with self.assertRaises(ValueError):
                db_store.create_project(db, "Bad", "/tmp/x", default_harness="invalid")
            with self.assertRaises(ValueError):
                db_store.create_project(db, "Bad\x07Name", "/tmp/x")
            with self.assertRaises(LookupError):
                db_store.update_project(db, 999, name="Ghost")

    def test_groups_sessions_events_and_cascades(self):
        with db_store.open_directory(self.db_path) as db:
            with db:
                db.execute("INSERT INTO accounts(label, email, kind) VALUES('Main', 'main@example.org', 'g')")
            acc_id = db_store.list_accounts(db)[0]["id"]

            proj = db_store.create_project(db, "Orbit", "/tmp/orbit", created_at=10)
            other_proj = db_store.create_project(db, "Other", "/tmp/other", created_at=11)

            group = db_store.create_group(db, proj["id"], "Wave 1", use_worktrees=True, created_at=20)
            self.assertIs(group["use_worktrees"], True)
            self.assertEqual(group["status"], "active")

            coord = db_store.create_session(
                db,
                proj["id"],
                harness="agy",
                mode="pty",
                role="coordinator",
                group_id=group["id"],
                external_id="conv-123_ok",
                account_id=acc_id,
                title="Lead",
                created_at=30,
            )
            self.assertEqual(coord["cwd"], "/tmp/orbit")

            worker = db_store.create_session(
                db,
                proj["id"],
                harness="codex",
                mode="structured",
                role="worker",
                group_id=group["id"],
                title="Worker A",
                cwd="/tmp/orbit-wt-a",
                worktree_path="/tmp/orbit-wt-a",
                created_at=31,
            )

            other_sess = db_store.create_session(db, other_proj["id"], harness="shell", created_at=32)

            # Cross-project guards
            with self.assertRaises(ValueError):
                db_store.update_group(db, group["id"], coordinator_session_id=other_sess["id"])
            with self.assertRaises(ValueError):
                db_store.update_session(db, other_sess["id"], group_id=group["id"])
            with self.assertRaises(ValueError):
                db_store.add_group_event(db, group["id"], "info", "wrong project", session_id=other_sess["id"])

            # Invalid session fields
            with self.assertRaises(ValueError):
                db_store.create_session(db, proj["id"], external_id="--bad-flag")
            with self.assertRaises(ValueError):
                db_store.create_session(db, proj["id"], role="boss")
            with self.assertRaises(ValueError):
                db_store.create_session(db, proj["id"], state="exploded")
            with self.assertRaises(ValueError):
                db_store.create_session(db, proj["id"], mode="rpc")

            # Attach coordinator and update session
            group = db_store.update_group(db, group["id"], coordinator_session_id=coord["id"], status="paused")
            self.assertEqual(group["coordinator_session_id"], coord["id"])
            self.assertEqual(group["status"], "paused")

            worker = db_store.update_session(db, worker["id"], state="running", updated_at=50)
            self.assertEqual(worker["state"], "running")
            self.assertEqual(worker["updated_at"], 50)
            self.assertEqual(
                [s["id"] for s in db_store.list_sessions(db, group_id=group["id"])],
                [worker["id"], coord["id"]],
            )
            self.assertEqual(
                [s["id"] for s in db_store.list_sessions(db, harness="codex", role="worker")],
                [worker["id"]],
            )

            # Events
            e1 = db_store.add_group_event(db, group["id"], "dispatch", "Go build", session_id=coord["id"], created_at=60)
            e2 = db_store.add_group_event(db, group["id"], "summary", "Done", session_id=worker["id"], created_at=61)
            self.assertEqual([e["id"] for e in db_store.list_group_events(db, group["id"])], [e1["id"], e2["id"]])
            self.assertEqual(
                [e["id"] for e in db_store.list_group_events(db, group["id"], after_id=e1["id"], limit=10)],
                [e2["id"]],
            )
            with self.assertRaises(ValueError):
                db_store.list_group_events(db, group["id"], limit=0)

            # Deleting coordinator clears coordinator_session_id and event.session_id
            self.assertTrue(db_store.delete_session(db, coord["id"]))
            self.assertIsNone(db_store.get_group(db, group["id"])["coordinator_session_id"])
            ev1 = db_store.list_group_events(db, group["id"], limit=1)[0]
            self.assertIsNone(ev1["session_id"])

            # Deleting group cascades events and nulls session.group_id
            self.assertTrue(db_store.delete_group(db, group["id"]))
            self.assertEqual(db_store.list_group_events(db, group["id"]), [])
            self.assertIsNone(db_store.get_session(db, worker["id"])["group_id"])

            # Deleting a project with cyclic group<->session refs succeeds cleanly
            g2 = db_store.create_group(db, proj["id"], "Wave 2", created_at=70)
            c2 = db_store.create_session(db, proj["id"], group_id=g2["id"], role="coordinator", created_at=71)
            db_store.update_group(db, g2["id"], coordinator_session_id=c2["id"])
            db_store.add_group_event(db, g2["id"], "board", "Cycle test", session_id=c2["id"], created_at=72)
            self.assertTrue(db_store.delete_project(db, proj["id"]))
            self.assertEqual(db_store.list_groups(db, project_id=proj["id"]), [])
            self.assertEqual(db_store.list_sessions(db, project_id=proj["id"]), [])
            self.assertEqual(db_store.list_group_events(db, g2["id"]), [])
            # Other project untouched
            self.assertIsNotNone(db_store.get_session(db, other_sess["id"]))


if __name__ == "__main__":
    unittest.main()
