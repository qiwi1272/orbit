"""Local structured CLI fixtures. No installed harness, account or network needed."""
from __future__ import annotations

import asyncio
import importlib.util
import os
from pathlib import Path
import signal
import sys
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("orbit_exec", ROOT / "orbit_lib" / "orbit_exec.py")
orbit_exec = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(orbit_exec)


def python(code):
    return [sys.executable, "-I", "-B", "-u", "-c", code]


class ExecTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.runner = orbit_exec.ExecRunner()
        self.addAsyncCleanup(self.runner.close_all)

    async def run_script(self, code):
        await self.runner.spawn(1, python(code), "/")
        return await asyncio.wait_for(self.runner.wait(1), 5)

    def mock_harnesses(self, code):
        # Keep the real build_command and its validation. Substitute only
        # the executable, passing the entire CLI argument list to the mock.
        spawn = asyncio.create_subprocess_exec

        async def launch(executable, *args, **kwargs):
            self.assertEqual(executable, "/bin/sh")
            return await spawn(*python(code), *args, **kwargs)

        return patch.object(asyncio, "create_subprocess_exec", launch)

    async def test_multi_exec_with_real_builders(self):
        code = """
import os, sys
assert not any(os.isatty(fd) for fd in range(3))
assert os.getsid(0) == os.getpgid(0) == os.getpid()
assert os.getcwd() == '/tmp' and os.environ['ORBIT_PROJECT_ID'] == '12'
assert not sys.stdin.read()
if sys.argv[1] == 'exec':
    assert sys.argv[1:] == ['exec', 'resume', '--json', '--', 'thread1', '-next']
    print('{"type":"thread.started","thread_id":"thread1"}')
    print('{"type":"error","message":"retrying"}')
    print('{"type":"item.completed","item":{"type":"agent_message","text":"Codex reply"}}')
    print('{"type":"item.completed","item":{"type":"command_execution","text":"tool"}}')
    print('{"type":"turn.completed","usage":{}}')
else:
    assert sys.argv[1:] == ['--output-format', 'stream-json', '-p=-hello $(unused)']
    print('{"type":"assistant","message":{"content":[{"type":"text","text":"first"}]}}')
    print('{"type":"result","result":"agy reply"}', end='')
print('diagnostic', file=sys.stderr)
"""
        options = {"env": {"ORBIT_PROJECT_ID": "12"}, "executable": "/bin/sh"}
        with self.mock_harnesses(code):
            agy, codex = await asyncio.wait_for(asyncio.gather(
                self.runner.run(1, "agy", "-hello $(unused)", "/tmp", **options),
                self.runner.run(2, "codex", "-next", "/tmp", resume_id="thread1", **options),
            ), 5)
        for sid, result, reply in ((1, agy, "agy reply"), (2, codex, "Codex reply")):
            self.assertEqual(result, {"session_id": sid, "state": "done",
                                      "summary": reply, "exit_code": 0})
            snap = self.runner.snapshot(sid)
            self.assertEqual(snap["state"], "exited")
            self.assertIn(reply.encode(), snap["buffer"])
            self.assertIn(b"diagnostic", snap["buffer"])

    async def test_stream_input_live_output_and_eof(self):
        argv = orbit_exec.harnesses.build_command(
            "agy", "structured", stream_input=True, executable="/bin/sh",
        )
        code = """
import sys
assert sys.argv[1:] == ['--input-format', 'stream-json', '--output-format', 'stream-json']
assert sys.stdin.buffer.read() == b'{"prompt":"go"}\\n'
print('{"type":"message","role":"assistant","content":"Hello ","delta":true}')
print('{"type":"message","role":"assistant","content":"world","delta":true}')
"""
        with self.mock_harnesses(code):
            await self.runner.spawn(1, argv, "/")
        self.assertEqual(self.runner.result(1)["state"], "running")
        await self.runner.resize(1, 90, 30)
        self.assertEqual(self.runner.snapshot(1)["rows"], 30)
        stream = self.runner.subscribe(1)
        await self.runner.write(1, b'{"prompt":"go"}\n')
        await self.runner.close_stdin(1)
        result = await asyncio.wait_for(self.runner.wait(1), 5)
        self.assertEqual(result["summary"], "Hello world")
        events = [e async for e in stream]
        self.assertEqual(events[-2:], [{"type": "state", "state": "exited"},
                                       {"type": "exit", "exit_code": 0, "signal": None}])
        self.assertEqual(b"".join(e["data"] for e in events[:-2]), self.runner.snapshot(1)["buffer"])

    async def test_bounded_lines_and_recovery(self):
        result = await self.run_script(r"""
import os, sys
sys.stdout.buffer.write(b'x' * 2000000 + b'\n')
sys.stdout.buffer.write(b'[' * 5000 + b']' * 5000 + b'\n')
print('{"type":[],"status":{}}')
print('{"type":"assistant","message":{"content":[{"type":"text","text":"all good"}]}}')
print('{"type":"result","result":"' + 'a' * 70000 + '"}')
""")
        self.assertEqual(result["summary"], "all good")
        self.assertEqual(len(self.runner.snapshot(1)["buffer"]), 262144)
        lines = orbit_exec._Lines()
        self.assertEqual(list(lines.feed(b"a" * 500000)), [])
        self.assertEqual(len(lines.pending), orbit_exec.MAX_LINE_BYTES)
        self.assertTrue(list(lines.feed(b"\n\xc3"))[0][1])
        self.assertEqual(list(lines.feed(b"\xa9\n")), [("é", False)])

    async def test_plain_text_bad_json_and_summary_size(self):
        result = await self.run_script(r"""
import sys
sys.stdout.buffer.write(b'{broken\n\x00all\tfine\xff\r\n')
""")
        self.assertEqual(result["summary"], "all fine�")
        result = await self.run_script("print('t' * 500000, end='')")
        self.assertEqual(result["summary"], "t" * orbit_exec.MAX_SUMMARY_CHARS)

    async def test_exit_code_and_structured_errors(self):
        result = await self.run_script("""
import sys
print("starting")
print("could not start", file=sys.stderr, end="")
sys.exit(13)
""")
        self.assertEqual(result, {"session_id": 1, "state": "error",
                                  "summary": "could not start", "exit_code": 13})
        for record in ('{"type":"turn.failed","error":{"message":"bad turn"}}',
                       '{"type":"result","is_error":true,"result":"bad turn"}'):
            result = await self.run_script(f"print({record!r})")
            self.assertEqual((result["state"], result["exit_code"], result["summary"]),
                             ("error", 0, "bad turn"))
            self.assertEqual(self.runner.snapshot(1)["state"], "error")

    async def test_termination_wait_and_fd_cleanup(self):
        before = len(os.listdir("/proc/self/fd"))
        with self.assertRaises(OSError):
            await self.runner.spawn(1, ["/dev/null/no-cli"], "/")
        info = await self.runner.spawn(1, python("import signal; signal.pause()"), "/")
        with self.assertRaises(ValueError):
            await self.runner.spawn(1, python("pass"), "/")
        with self.assertRaises(RuntimeError):
            await self.runner.write(1, b"unexpected")
        await asyncio.wait_for(self.runner.kill(1), 5)
        result = await self.runner.wait(1)
        self.assertEqual((result["state"], result["exit_code"]), ("error", -signal.SIGTERM))
        await self.runner.kill(1)
        with self.assertRaises(ChildProcessError):
            os.waitpid(info["pid"], os.WNOHANG)
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)

    async def test_cancelled_run_reaps_child(self):
        async def started():
            while True:
                try:
                    snap = self.runner.snapshot(1)
                    if snap["buffer"]:
                        return snap["pid"]
                except LookupError:
                    pass
                await asyncio.sleep(0.005)

        with self.mock_harnesses("import signal; print('ready'); signal.pause()"):
            task = asyncio.create_task(self.runner.run(1, "agy", "go", "/", executable="/bin/sh"))
            pid = await asyncio.wait_for(started(), 5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
        with self.assertRaises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
        self.assertEqual(self.runner.result(1)["state"], "error")

    async def test_isolated_mode_runs_both_backends(self):
        code = f"""
import asyncio, importlib.util
spec = importlib.util.spec_from_file_location('orbit_exec', {str(ROOT / 'orbit_lib' / 'orbit_exec.py')!r})
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
async def main():
    for backend in (module.ExecRunner(), module.runtime.PtySessionBackend()):
        await backend.spawn(1, ['/bin/sh', '-c', 'printf isolated'], '/')
        async for event in backend.subscribe(1):
            pass
        assert backend.snapshot(1)['buffer'] == b'isolated'
        await backend.close_all()
asyncio.run(main())
"""
        proc = await asyncio.create_subprocess_exec(
            *python(code), cwd="/", start_new_session=True, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(proc.communicate(), 10)
        self.assertEqual(proc.returncode, 0, err)


if __name__ == "__main__":
    unittest.main()
