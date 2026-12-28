"""Offline tests using a temporary Orbit directory and synthetic PTY output."""
from __future__ import annotations

from contextlib import ExitStack
import importlib.util
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("orbit_search", ROOT / "orbit_lib" / "orbit_search.py")
search = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(search)
store = search.store

BAD_QUERIES = (None, 42, b"word", "", " \t ", "two\nlines", "a\x00b", "\x1b[31m")
KINDS = ("projects", "groups", "sessions", "events")


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.db = stack.enter_context(store.open_directory(root / "test.sqlite3"))
        self.project = store.create_project(self.db, "Orbit", "/code/repo", notes="Straße 50%_done")
        self.pid = self.project["id"]
        self.group = store.create_group(self.db, self.pid, "Orbit team", status="paused")
        self.gid = self.group["id"]

    def session(self, state, created_at):
        return store.create_session(
            self.db, self.pid, group_id=self.gid, title="Orbit build", harness="codex",
            role="worker", state=state, cwd="/work/tree", created_at=created_at,
        )

    def post(self, kind, created_at, sid=None):
        return store.add_group_event(
            self.db, self.gid, kind, "Orbit result token=example", session_id=sid,
            created_at=created_at,
        )


class WorkspaceTests(DirectoryTests):
    def setUp(self):
        super().setUp()
        self.worker = self.session("waiting", 10)
        self.event = self.post("handoff", 20, self.worker["id"])

    def test_all_categories_and_redaction_are_read_only(self):
        self.db.execute("PRAGMA query_only=ON")
        result = search.search_workspace(self.db, "  oRBit\t")
        self.assertEqual(result, {
            "query": "oRBit", "total": 4, "projects": [self.project], "groups": [self.group],
            "sessions": [self.worker],
            "events": [{**self.event, "summary": "Orbit result token=[redacted]"}],
        })
        self.assertEqual(search.search_workspace(self.db, "example")["total"], 0)
        self.assertEqual(store.list_group_events(self.db, self.gid), [self.event])

    def test_literal_case_insensitive_substrings_in_each_field(self):
        for kind, terms in (
            ("projects", ("RBI", "/CODE", "STRASSE", "%_")),
            ("groups", ("TEAM", "PAUS")),
            ("sessions", ("BUILD", "codEX", "WORKER", "Wait", "/TREE")),
            ("events", ("OFF", "RESULT")),
        ):
            for term in terms:
                with self.subTest(kind=kind, term=term):
                    result = search.search_workspace(self.db, term, kinds=[kind])
                    self.assertEqual(result["total"], 1)
                    self.assertEqual(len(result[kind]), 1)
        self.assertEqual(search.search_workspace(self.db, "%not-a-wildcard%")["total"], 0)

    def test_scope_follows_the_event_group_and_includes_standalone_sessions(self):
        other = store.create_group(self.db, self.pid, "Orbit second")["id"]
        standalone = store.create_session(self.db, self.pid, title="Orbit standalone")
        post = store.add_group_event(self.db, other, "info", "Orbit", session_id=self.worker["id"])
        anonymous = store.add_group_event(self.db, other, "info", "Orbit")
        pid = store.create_project(self.db, "Orbit archive", "/archive")["id"]
        gid = store.create_group(self.db, pid, "Orbit third")["id"]
        store.create_session(self.db, pid, group_id=gid, title="Orbit unrelated")
        store.add_group_event(self.db, gid, "info", "Orbit")
        store.update_project(self.db, pid, archived=True)

        def ids(**scope):
            result = search.search_workspace(self.db, "orbit", **scope)
            return tuple(sorted(item["id"] for item in result[kind]) for kind in KINDS)

        self.assertEqual(ids(project_id=self.pid), (
            [self.pid], [self.gid, other], [self.worker["id"], standalone["id"]],
            [self.event["id"], post["id"], anonymous["id"]],
        ))
        self.assertEqual(ids(group_id=other), ([self.pid], [other], [], [post["id"], anonymous["id"]]))
        self.assertEqual(ids(project_id=self.pid, group_id=self.gid),
                         ([self.pid], [self.gid], [self.worker["id"]], [self.event["id"]]))
        self.assertEqual(ids(project_id=pid, group_id=self.gid), ([], [], [], []))
        self.assertEqual(ids(group_id=999), ([], [], [], []))
        self.assertEqual(ids(project_id=999), ([], [], [], []))
        self.assertEqual(ids(kinds=("projects",))[0], [self.pid, pid])

    def test_kinds_and_shared_limit(self):
        result = search.search_workspace(self.db, "orbit", kinds=("events", "sessions", "events"))
        self.assertEqual([len(result[k]) for k in KINDS], [0, 0, 1, 1])
        self.assertEqual(search.search_workspace(self.db, "orbit", kinds=[])["total"], 0)
        for limit in (1, 3, 200):
            result = search.search_workspace(self.db, "orbit", limit=limit)
            self.assertEqual(result["total"], min(4, limit))
            self.assertEqual(sum(len(result[k]) for k in KINDS), result["total"])

    def test_invalid_search_arguments(self):
        for query in BAD_QUERIES:
            with self.subTest(query=query), self.assertRaises(ValueError):
                search.search_workspace(self.db, query)
        for limit in (0, 201, True, 1.5, "1"):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                search.search_workspace(self.db, "orbit", limit=limit)
        for kinds in ("groups", ["groups", "other"], [None], [[]], 4):
            with self.subTest(kinds=kinds), self.assertRaises(ValueError):
                search.search_workspace(self.db, "orbit", kinds=kinds)


class BufferTests(unittest.TestCase):
    def test_search_cleans_matches_and_context(self):
        data = (b"password=example\r\n\nStra\x1b[32m\xc3\x9fe\x1b[0m token=example\r"
                b"\xff\nAuthorization: Bearer example\nSTRASSE again\n")
        self.assertEqual(search.search_buffer(data, " strasse ", max_matches=1), [{
            "line_no": 3, "line": "Straße token=[redacted]", "before": ["password=[redacted]", ""],
            "after": ["\ufffd", "Authorization: [redacted]"],
        }])
        self.assertEqual(search.search_buffer(data, "example"), [])
        self.assertEqual(search.search_buffer(data, "again", context_lines=0), [
            {"line_no": 6, "line": "STRASSE again", "before": [], "after": []},
        ])

    def test_context_clips_at_both_ends_and_counts_each_line_once(self):
        self.assertEqual(search.search_buffer(b"hi HI\nhi\n", "Hi", context_lines=10, max_matches=200), [
            {"line_no": 1, "line": "hi HI", "before": [], "after": ["hi"]},
            {"line_no": 2, "line": "hi", "before": ["hi HI"], "after": []},
        ])
        self.assertEqual(search.search_buffer(b"", "query"), [])

    def test_invalid_buffer_arguments(self):
        for query in BAD_QUERIES:
            with self.subTest(query=query), self.assertRaises(ValueError):
                search.search_buffer(b"", query)
        for name, values in (("context_lines", (-1, 11, True, 1.5, "1")),
                             ("max_matches", (0, 201, False, 1.5, None))):
            for value in values:
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    search.search_buffer(b"", "ok", **{name: value})

    def test_export_safe_header_and_clean_tail(self):
        session = {"id": "42", "harness": "codex", "role": "worker", "title": "private title",
                   "state": "invalid\nmetadata", "external_id": "private-id", "cwd": "/private"}
        data = b"old\r\n\x1b[33mready\x1b[0m \xff\rsecret=example\n"
        result = search.export_session_log(session, data, max_lines=2)
        header, body = result["text"].split("\n", 1)
        self.assertTrue(header.startswith("# Orbit session #42"))
        self.assertIn("codex", header)
        self.assertNotIn("private", header)
        self.assertNotIn("invalid", header)
        self.assertEqual(body, "ready \ufffd\nsecret=[redacted]")
        self.assertEqual(result["session_id"], 42)
        self.assertEqual(result["lines"], 2)
        self.assertTrue(result["truncated"])
        self.assertEqual(search.export_session_log(session, data, max_lines=3, include_header=False),
                         {"session_id": 42, "lines": 3, "truncated": False, "text": "old\n" + body})

    def test_wrapped_values_are_redacted_before_context_and_line_cutoffs(self):
        data = b'ORBIT_TOKEN=\n example\nPassword: "first\nsecond"\nready'
        self.assertEqual(search.search_buffer(data, "ready")[0]["before"],
                         ["ORBIT_TOKEN=[redacted]", "Password: [redacted]"])
        result = search.export_session_log({"id": 1}, data, max_lines=2, include_header=False)
        self.assertEqual(result["text"], "Password: [redacted]\nready")
        self.assertTrue(result["truncated"])

    def test_export_empty_and_blank_lines(self):
        for data, count, text in ((b"", 0, ""), (b"\n", 1, ""), (b"a\n\n", 2, "a\n")):
            with self.subTest(data=data):
                result = search.export_session_log({"id": 5}, data, max_lines=2000, include_header=False)
                self.assertEqual(result, {"session_id": 5, "lines": count, "truncated": False, "text": text})

    def test_byte_cap_keeps_complete_utf8_tail_and_accounts_for_header(self):
        self.assertEqual(search.MAX_EXPORT_BYTES, 256 * 1024)
        cap = search.MAX_EXPORT_BYTES
        session = {"id": 7, "harness": "shell"}
        data = ("lost\n" + "界" * (cap // 3 + 10) + "\nend").encode()
        for include in (False, True):
            with self.subTest(include=include):
                result = search.export_session_log(session, data, include_header=include)
                header = search.export_session_log(session, b"", include_header=include)["text"]
                available = cap - len(header.encode()) - len(b"\nend")
                self.assertEqual(result["text"], header + "界" * (available // 3) + "\nend")
                self.assertLessEqual(len(result["text"].encode()), cap)
                self.assertTrue(result["truncated"])
                self.assertEqual(result["lines"], 2)
        exact = search.export_session_log(session, b"x" * cap, include_header=False)
        self.assertFalse(exact["truncated"])
        self.assertEqual(len(exact["text"]), cap)

    def test_invalid_export_line_count(self):
        for value in (0, -1, 2001, True, 1.2, "2"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                search.export_session_log({"id": 1}, b"", max_lines=value)


class TimelineTests(DirectoryTests):
    def test_chronology_ties_redaction_and_whole_group_counts(self):
        last = self.session("waiting", 40)
        first = self.session("starting", 20)
        second = self.session("running", 20)
        for state in ("exited", "idle", "error"):
            self.session(state, 10)
        late = self.post("handoff", 40, last["id"])
        a = self.post("handoff", 20, first["id"])
        b = self.post("dispatch", 20)
        self.post("handoff", 5, last["id"])
        self.post("handoff", 4)
        other = store.create_group(self.db, self.pid, "Other")["id"]
        store.create_session(self.db, self.pid, group_id=other, state="running", created_at=99)
        store.add_group_event(self.db, other, "error", "Unrelated", created_at=99)
        self.db.execute("PRAGMA query_only=ON")

        result = search.group_timeline(self.db, self.gid, limit=500)
        self.assertEqual(result["group"], self.group)
        self.assertEqual(result["active_count"], 3)
        self.assertEqual(result["event_counts_by_kind"], {"handoff": 4, "dispatch": 1})
        self.assertEqual(result["handoffs_by_session"], {str(last["id"]): 2, str(first["id"]): 1})
        entries = result["entries"]
        self.assertEqual([e["created_at"] for e in entries], [4, 5, 10, 10, 10, 20, 20, 20, 20, 40, 40])
        self.assertEqual([e["id"] for e in entries[5:7]], [a["id"], b["id"]])
        self.assertEqual([e["session_id"] for e in entries[7:9]], [first["id"], second["id"]])
        self.assertEqual(entries[-2], {
            "type": "event", "id": late["id"], "session_id": last["id"], "kind": "handoff",
            "summary": "Orbit result token=[redacted]", "created_at": 40,
        })
        self.assertEqual(entries[-1], {
            "type": "session_started", "session_id": last["id"], "role": "worker",
            "harness": "codex", "title": "Orbit build", "created_at": 40,
        })
        for limit in (1, 2, 4):
            self.assertEqual(search.group_timeline(self.db, self.gid, limit=limit),
                             {**result, "entries": entries[-limit:]})

    def test_event_history_beyond_one_board_page(self):
        sid = self.session("running", 1)["id"]
        self.post("info", 5000)
        with self.db:
            self.db.executemany(
                """INSERT INTO group_events(group_id,session_id,kind,summary,created_at)
                   VALUES(?,?,'handoff','done',?)""",
                ((self.gid, sid, i) for i in range(1001)),
            )
        self.post("summary", 2)
        result = search.group_timeline(self.db, self.gid, limit=1)
        self.assertEqual(result["entries"][0]["kind"], "info")
        self.assertEqual(result["event_counts_by_kind"], {"info": 1, "handoff": 1001, "summary": 1})
        self.assertEqual(result["handoffs_by_session"], {str(sid): 1001})
        for kind in ("info", "summary"):
            hits = search.search_workspace(self.db, kind, kinds=["events"])
            self.assertEqual([e["kind"] for e in hits["events"]], [kind])

    def test_empty_group_missing_group_and_invalid_limits(self):
        self.assertEqual(search.group_timeline(self.db, self.gid), {
            "group": self.group, "active_count": 0, "event_counts_by_kind": {},
            "handoffs_by_session": {}, "entries": [],
        })
        with self.assertRaises(LookupError):
            search.group_timeline(self.db, 999)
        for value in (0, 501, True, 1.5, "2"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                search.group_timeline(self.db, self.gid, limit=value)


if __name__ == "__main__":
    unittest.main()
