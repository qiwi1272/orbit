"""Core workflow, switch flow and storage tests."""
from pathlib import Path
import tempfile
import unittest

import orbit


class SwitchFlowTests(unittest.TestCase):
    def run_flow(self, codes, expected):
        calls = []
        results = iter(codes)

        def run(op):
            calls.append(op)
            return next(results)

        msg = orbit.switch_flow(run)
        self.assertEqual(calls, expected.split())
        return msg

    def test_switch_from_signed_in(self):
        self.assertEqual(self.run_flow([0, 0, 1, 0, 0], "status logout status login status"), orbit.SWITCH_OK)

    def test_switch_from_signed_out(self):
        self.assertEqual(self.run_flow([1, 0, 0], "status login status"), orbit.SWITCH_OK)

    def test_fail_closed_sequences(self):
        for codes, ops in [
            ([2], "status"),
            ([0, 2], "status logout"),
            ([0, 0, 0], "status logout status"),
            ([0, 0, -1], "status logout status"),
            ([0, 0, 1, 1], "status logout status login"),
            ([0, 0, 1, 0, 1], "status logout status login status"),
        ]:
            self.assertNotEqual(self.run_flow(codes, ops), orbit.SWITCH_OK)


class CoreStoreTests(unittest.TestCase):
    def test_bulk_and_helpers(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "private" / "accounts.sqlite3"
            with orbit.open_directory(file) as db:
                self.assertEqual(orbit.bulk(db, "a@example.org, b@example.org"), 2)
                self.assertEqual(orbit.bulk(db, "A@example.org"), 0)
                with self.assertRaises(ValueError):
                    orbit.bulk(db, "not-an-email")
                rows = db.execute("SELECT label, email FROM accounts ORDER BY email").fetchall()
                self.assertEqual([(r["label"], r["email"]) for r in rows],
                                 [("a", "a@example.org"), ("b", "b@example.org")])
                self.assertEqual(orbit.activity(db.execute("SELECT * FROM accounts LIMIT 1").fetchone(), 1000),
                                 "No report")
