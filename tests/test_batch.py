"""Offline tests for group summaries and structured worker orchestration."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
import importlib.util
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("orbit_batch", ROOT / "orbit_lib" / "orbit_batch.py")
batch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(batch)
store = batch.store


class TextTests(unittest.TestCase):
    def test_strip_ansi_sequences(self):
        for sequence in (
            "\x1b[31m", "\x1b[?25l", "\x1b[2 q", "\x1b]0;title\a",
            "\x1b]8;;link\x1b\\", "\x1b7", "\x1b8", "\x1bM", "\x1bc",
            *("\x1b" + kind + "one\n\x1b[31mtwo\x1b\\" for kind in "P_^X"),
        ):
            with self.subTest(sequence=sequence):
                self.assertEqual(batch.strip_ansi("a" + sequence + "b"), "ab")

    def test_strip_controls_and_normalize_line_endings(self):
        self.assertEqual(batch.strip_ansi("α\r\nβ\rγ\n\t\x00\a\b\x0c\x7f\x85!"), "α\nβ\nγ\n\t!")

    def test_activity_summary_limits_apply_after_cleaning(self):
        data = b"old\none\r\ntwo\r \t \n\x1b[32mthree\x1b[0m\n\n\tfour\xff\n\t"
        self.assertEqual(batch.extract_activity_summary(data), "one\ntwo\nthree\n\tfour\ufffd")
        self.assertEqual(batch.extract_activity_summary(data, max_lines=2, max_chars=7), "three\n\t")
        self.assertEqual(batch.extract_activity_summary(b"a" * 450), "a" * 400)
        self.assertEqual(batch.extract_activity_summary(data, max_lines=0), "")
        self.assertEqual(batch.extract_activity_summary(data, max_chars=0), "")
        self.assertEqual(batch.extract_activity_summary(b" \t\r\n\x1b[0m"), "")

    def test_redact_hex_and_preserve_benign_text(self):
        short = "a" * 63
        long = "A0bf" * 16
        self.assertEqual(batch.redact_summary(f"{short} 0x{long}, {long}17!"),
                         f"{short} [redacted], [redacted]!")
        benign = "token count: 4, tokenizer=fast, seedling: ok, monkey=value"
        self.assertEqual(batch.redact_summary(benign), benign)

    def test_redact_assignments_preserves_key_and_separator(self):
        for key in ("Token", "SECRET", "password", "Private_Key", "authorization",
                    "COokie", "mnemonic", "seed"):
            with self.subTest(key=key):
                self.assertEqual(batch.redact_summary(f"{key}=example, {key}: example"),
                                 f"{key}=[redacted], {key}: [redacted]")
        text = 'Authorization: Bearer example password="two words" mnemonic=one two three seed: four five'
        self.assertEqual(batch.redact_summary(text),
                         "Authorization: [redacted] password=[redacted] mnemonic=[redacted] seed: [redacted]")

    def test_redact_cookie_pairs_prefixed_keys_and_wrapped_values(self):
        text = ('Cookie: first=example; second=example\nORBIT_TOKEN=\n example\n'
                'Password: "one\ntwo"\nstatus: ok')
        self.assertEqual(batch.redact_summary(text),
                         "Cookie: [redacted]\nORBIT_TOKEN=[redacted]\nPassword: [redacted]\nstatus: ok")


class BoardTests(unittest.TestCase):
    def setUp(self):
        self.group = {"id": 9, "name": "Wave", "status": "active"}
        self.sessions = [
            {"id": sid, "role": "coordinator" if sid == 1 else "worker", "state": state,
             "title": f"Task {sid}", "mode": "structured", "harness": "codex", "cwd": "/tmp"}
            for sid, state in ((7, "waiting"), (1, "running"), (3, "starting"), (4, "idle"),
                               (5, "exited"), (6, "error"), (2, "running"))
        ]
        self.runtimes = {7: {"pid": 42, "seq": 0, "buffer": b"raw"}, 3: {"seq": 12}}

    def test_before_dispatch_and_optional_runtime_fields(self):
        health = batch.summarize_group_health(self.group, self.sessions, self.runtimes, [])
        self.assertEqual(health["group_id"], 9)
        self.assertEqual(health["group_name"], "Wave")
        self.assertEqual(health["status"], "active")
        self.assertEqual(health["counts"], {"total": 7, "running": 4, "exited": 1,
                                           "error": 1, "workers": 6, "coordinators": 1})
        self.assertEqual(health["last_dispatch_id"], 0)
        self.assertEqual(health["handoffs_since_dispatch"], 0)
        self.assertEqual(health["pending_workers"], [])
        self.assertEqual(health["sessions"][0], {
            "session_id": 7, "role": "worker", "state": "waiting", "title": "Task 7",
            "mode": "structured", "harness": "codex", "pid": 42, "seq": 0,
            "has_handoff_since_dispatch": False, "last_event_id": None, "last_event_kind": None,
        })
        self.assertIsNone(health["sessions"][1]["seq"])
        self.assertIsNone(health["sessions"][2]["pid"])
        self.assertEqual(health["sessions"][2]["seq"], 12)

    def test_latest_dispatch_and_handoffs_use_ids_not_input_order(self):
        events = [
            {"id": 11, "kind": "summary", "session_id": 2},
            {"id": 9, "kind": "handoff", "session_id": 2},
            {"id": 6, "kind": "dispatch", "session_id": 1},
            {"id": 8, "kind": "handoff", "session_id": 2},
            {"id": 5, "kind": "handoff", "session_id": 3},
            {"id": 1, "kind": "dispatch", "session_id": None},
            {"id": 10, "kind": "handoff", "session_id": 5},
        ]
        health = batch.summarize_group_health(self.group, self.sessions, self.runtimes, events)
        self.assertEqual(health["last_dispatch_id"], 6)
        self.assertEqual(health["handoffs_since_dispatch"], 3)
        self.assertEqual(health["pending_workers"], [3, 7])
        members = {s["session_id"]: s for s in health["sessions"]}
        self.assertTrue(members[2]["has_handoff_since_dispatch"])
        self.assertTrue(members[5]["has_handoff_since_dispatch"])
        self.assertEqual(members[2]["last_event_id"], 11)
        self.assertEqual(members[2]["last_event_kind"], "summary")
        self.assertFalse(members[3]["has_handoff_since_dispatch"])
        self.assertEqual(members[3]["last_event_id"], 5)
        events.extend({"id": 12 + i, "kind": "handoff", "session_id": sid}
                      for i, sid in enumerate((7, 3)))
        complete = batch.summarize_group_health(self.group, self.sessions, {}, events)
        self.assertEqual(complete["pending_workers"], [])

    def test_digest_filters_then_limits_in_chronological_order(self):
        events = [
            {"id": 8, "kind": "error", "session_id": 3, "summary": "token=example"},
            {"id": 4, "kind": "handoff", "session_id": 2, "summary": "Done"},
            {"id": 6, "kind": "summary", "session_id": None, "summary": "hash " + "a" * 64},
            {"id": 10, "kind": "dispatch", "session_id": 1, "summary": "Next"},
        ]
        newest = "[#6 summary] hash [redacted]\n[#8 error s3] token=[redacted]"
        self.assertEqual(batch.format_handoff_digest(events), "[#4 handoff s2] Done\n" + newest)
        self.assertEqual(batch.format_handoff_digest(events, since_id=4), newest)
        self.assertEqual(batch.format_handoff_digest(events, max_items=2), newest)
        self.assertEqual(batch.format_handoff_digest(events, since_id=8), "No new handoffs.")
        self.assertEqual(batch.format_handoff_digest(events, max_items=0), "No new handoffs.")
        self.assertEqual(events[0]["summary"], "token=example")


class BatchLimitTests(unittest.TestCase):
    def test_ram_mode_and_active_workers(self):
        for ram, mode, active, headroom, recommended in (
            (0, "shared", 0, 0, 1),
            (4096, "shared", 2, 11, 11),
            (4096, "embedded", 2, 3, 3),
            (4096, "embedded", 6, 0, 1),
            (65536, "shared", 0, 32, 32),
        ):
            with self.subTest(ram=ram, mode=mode, active=active):
                limits = batch.dynamic_batch_limits(
                    mem_available_mb=ram, codex_shared=mode == "shared", active_workers=active,
                )
                self.assertEqual(limits, {
                    "recommended_concurrency": recommended, "max_concurrency": 32,
                    "max_tasks": 64, "mem_available_mb": ram,
                    "headroom_workers": headroom, "mode": mode,
                })

    def test_unknown_ram_falls_back_to_eight(self):
        with patch.object(batch.shared, "read_available_memory_mb", return_value=None):
            limits = batch.dynamic_batch_limits()
        self.assertIsNone(limits["mem_available_mb"])
        self.assertEqual(limits["headroom_workers"], 0)
        self.assertEqual(limits["recommended_concurrency"], 8)


class BatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = stack.enter_context(tempfile.TemporaryDirectory())
        self.db = stack.enter_context(store.open_directory(Path(self.root) / "test.sqlite3"))
        self.pid = store.create_project(self.db, "Project", self.root)["id"]
        self.gid = store.create_group(self.db, self.pid, "Workers")["id"]
        self.backend = SimpleNamespace(run=AsyncMock(return_value={
            "state": "done", "exit_code": 0, "summary": "Finished.",
        }))
        self.task = {"harness": "agy", "prompt": "Review"}

    async def run_batch(self, tasks, **kwargs):
        return await batch.run_structured_batch(self.backend, self.db, self.gid, tasks, **kwargs)

    def assert_no_work(self):
        self.backend.run.assert_not_called()
        self.assertEqual(store.list_sessions(self.db), [])
        self.assertEqual(store.list_group_events(self.db, self.gid), [])

    async def assert_peak_concurrency(self, count, expected, **kwargs):
        active = peak = 0

        async def run(*args, **options):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1
            return self.backend.run.return_value

        self.backend.run.side_effect = run
        results = await self.run_batch([self.task] * count, post_board=False, **kwargs)
        self.assertEqual(len(results), count)
        self.assertTrue(all(result["state"] == "done" for result in results))
        self.assertEqual(peak, expected)

    async def test_explicit_concurrency_for_full_batch(self):
        with patch.object(batch, "dynamic_batch_limits") as limits:
            for workers in (16, 32):
                with self.subTest(workers=workers):
                    await self.assert_peak_concurrency(64, workers, max_concurrency=workers)
            limits.assert_not_called()

    async def test_automatic_concurrency_uses_current_ram(self):
        with patch.object(batch.shared, "read_available_memory_mb", side_effect=[4096, 0]):
            await self.assert_peak_concurrency(16, 13, max_concurrency=None)
            await self.assert_peak_concurrency(4, 1)

    async def test_automatic_concurrency_accounts_for_embedded_workers(self):
        with patch.object(batch.shared, "read_available_memory_mb", return_value=4096):
            await self.assert_peak_concurrency(8, 3, max_concurrency=None,
                                               codex_shared=False, active_workers=2)

    async def test_invalid_capacity_inputs_rejected_before_work(self):
        for limit in (None, 2):
            with self.subTest(limit=limit), self.assertRaisesRegex(
                    ValueError, "codex_shared must be a boolean"):
                await self.run_batch([self.task], max_concurrency=limit, codex_shared=1)
            for value in (-1, True, False, 1.5):
                with self.subTest(limit=limit, value=value), self.assertRaisesRegex(
                        ValueError, "active_workers must be a non-negative integer"):
                    await self.run_batch([self.task], max_concurrency=limit, active_workers=value)
        self.assert_no_work()

    async def test_automatic_concurrency_caps_slots_at_task_count(self):
        with patch.object(batch.shared, "read_available_memory_mb", return_value=65536):
            with patch.object(asyncio, "Semaphore", wraps=asyncio.Semaphore) as slots:
                await self.assert_peak_concurrency(3, 3)
                slots.assert_called_once_with(3)

    async def test_concurrency_cap_and_input_order_despite_late_first_result(self):
        active = peak = 0
        finished = []
        release = asyncio.Event()

        async def run(sid, harness, prompt, cwd, env):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if prompt == "first":
                await release.wait()
            else:
                await asyncio.sleep(0)
            if prompt == "last":
                release.set()
            finished.append(prompt)
            active -= 1
            return {"state": "done", "exit_code": 0, "summary": prompt}

        self.backend.run.side_effect = run
        prompts = ["first", "second", "third", "last"]
        tasks = [dict(self.task, prompt=p) for p in prompts]
        results = await asyncio.wait_for(self.run_batch(tasks, max_concurrency=2), timeout=5)
        self.assertEqual(peak, 2)
        self.assertEqual(finished[-1], "first")
        self.assertEqual([item["summary"] for item in results], prompts)
        self.assertEqual(len({item["session_id"] for item in results}), 4)

    async def test_worker_rows_options_environment_and_board(self):
        cwd = Path(self.root) / "sub"
        cwd.mkdir()
        task = {"harness": "codex", "prompt": "Review", "title": "Worker",
                "model": "example-1", "effort": "high", "cwd": str(cwd)}
        self.backend.run.return_value = {"state": "done", "exit_code": 0,
                                         "summary": "Ready token=example", "other": "unused"}
        result, = await self.run_batch([task], env_factory=lambda row: {"WORKER": str(row["id"])})
        sid = result["session_id"]
        self.backend.run.assert_awaited_once_with(sid, "codex", "Review", str(cwd),
                                                   env={"WORKER": str(sid)}, model="example-1",
                                                   effort="high")
        self.assertEqual(result, {"session_id": sid, "state": "done", "exit_code": 0,
                                  "summary": "Ready token=[redacted]"})
        session, = store.list_sessions(self.db, group_id=self.gid)
        self.assertEqual((session["id"], session["project_id"], session["role"], session["mode"]),
                         (sid, self.pid, "worker", "structured"))
        self.assertEqual((session["title"], session["harness"], session["cwd"], session["state"]),
                         ("Worker", "codex", str(cwd), "exited"))
        event, = store.list_group_events(self.db, self.gid)
        self.assertEqual((event["session_id"], event["kind"], event["summary"]),
                         (sid, "handoff", result["summary"]))

    async def test_defaults_no_board_and_no_unrecognized_backend_options(self):
        result, = await self.run_batch([dict(self.task, executable="ignored")], post_board=False)
        self.backend.run.assert_awaited_once_with(result["session_id"], "agy", "Review",
                                                   self.root, env=None)
        self.assertEqual(store.list_group_events(self.db, self.gid), [])

    async def test_redact_before_storing_title_or_truncating_board_summary(self):
        prefix = "x" * (store.MAX_SUMMARY_LEN - 20) + " "
        self.backend.run.return_value = {"state": "done", "exit_code": 0,
                                         "summary": prefix + "f" * 64 + " end of summary"}
        result, = await self.run_batch([dict(self.task, title="Review secret=example")])
        self.assertEqual(result["summary"], prefix + "[redacted] end of summary")
        session = store.get_session(self.db, result["session_id"])
        self.assertEqual(session["title"], "Review secret=[redacted]")
        event, = store.list_group_events(self.db, self.gid)
        self.assertEqual(event["summary"], result["summary"][:store.MAX_SUMMARY_LEN].strip())

    async def test_task_failures_are_isolated_and_never_forward_exception_text(self):
        self.backend.run.side_effect = [
            RuntimeError("private diagnostic"),
            {"state": "error", "exit_code": 3, "summary": "Failed " + "f" * 64},
            {"state": "done", "exit_code": 0, "summary": "Ready"},
        ]
        deltas = []
        results = await self.run_batch([self.task] * 3, max_concurrency=1,
                                       on_worker_delta=deltas.append)
        self.assertEqual(deltas, [1, -1] * 3)
        self.assertEqual([r["state"] for r in results], ["error", "error", "done"])
        self.assertEqual([r["exit_code"] for r in results], [None, 3, 0])
        self.assertEqual(results[1]["summary"], "Failed [redacted]")
        events = store.list_group_events(self.db, self.gid)
        self.assertEqual([e["kind"] for e in events], ["error", "error", "handoff"])
        self.assertNotIn("private diagnostic", repr((results, events)))
        for result, event, state in zip(results, events, ("error", "error", "exited")):
            sid = result["session_id"]
            self.assertEqual(store.get_session(self.db, sid)["state"], state)
            self.assertEqual((event["session_id"], event["summary"]), (sid, result["summary"]))

    async def test_environment_failure_and_empty_success_summary(self):
        def environment(session):
            if session["title"] == "bad":
                raise ValueError("private diagnostic")

        self.backend.run.return_value = {"state": "done", "exit_code": 0, "summary": None}
        bad, good = await self.run_batch([dict(self.task, title="bad"), self.task],
                                         env_factory=environment)
        self.assertEqual(bad["state"], "error")
        self.assertEqual(good["state"], "done")
        self.assertEqual(good["summary"], "")
        self.backend.run.assert_awaited_once()
        events = store.list_group_events(self.db, self.gid)
        self.assertCountEqual([e["kind"] for e in events], ["error", "handoff"])
        self.assertNotIn("private diagnostic", repr((bad, events)))

    async def test_cancelling_batch_closes_active_session_and_skips_queued_tasks(self):
        started = asyncio.Event()

        async def wait_forever(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        self.backend.run.side_effect = wait_forever
        deltas = []
        pending = asyncio.create_task(self.run_batch([self.task] * 2, max_concurrency=1,
                                                     on_worker_delta=deltas.append))
        await asyncio.wait_for(started.wait(), timeout=5)
        self.assertEqual(deltas, [1])
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertEqual(deltas, [1, -1])
        session, = store.list_sessions(self.db)
        self.assertEqual(session["state"], "error")

    async def test_rejects_invalid_task_anywhere_before_creating_sessions(self):
        invalid = [
            None, [], {}, {"prompt": "Review"}, {"harness": "agy"},
            *(dict(self.task, harness=value) for value in ("shell", "other", None)),
            *(dict(self.task, prompt=value) for value in ("", " \t", "a\x00b", 123,
                                                          "x" * (batch.harnesses.MAX_PROMPT_CHARS + 1))),
            *(dict(self.task, cwd=value) for value in ("relative", self.root + "/missing", None)),
            *(dict(self.task, title=value) for value in (True, "bad\n", "x" * (store.MAX_TITLE_LEN + 1))),
            dict(self.task, model=1), dict(self.task, model="--flag"), dict(self.task, effort=False),
            dict(self.task, harness="codex", effort="turbo"),
        ]
        for index, task in enumerate(invalid):
            with self.subTest(index=index):
                with self.assertRaises(ValueError):
                    await self.run_batch([self.task, task])
                self.assert_no_work()

    async def test_limits_and_missing_group(self):
        for value in (True, False, -1, 0, 33, 1.5, "2"):
            with self.subTest(concurrency=value), self.assertRaises(ValueError):
                await self.run_batch([self.task], max_concurrency=value)
        for tasks in (None, {}, [], [self.task] * 65):
            with self.subTest(tasks=tasks), self.assertRaises(ValueError):
                await self.run_batch(tasks)
        with self.assertRaises(ValueError):
            await self.run_batch([self.task], post_board="false")
        with self.assertRaises(LookupError):
            await batch.run_structured_batch(self.backend, self.db, self.gid + 1, [self.task])
        self.assert_no_work()


if __name__ == "__main__":
    unittest.main()
