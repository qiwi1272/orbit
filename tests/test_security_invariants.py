"""Repository guardrails and authorization checks on a disposable loopback daemon."""
from __future__ import annotations

import ast
import asyncio
import gc
from http.client import HTTPConnection
import importlib.util
import sys
import json
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def sibling(name):
    module = sys.modules.get(name) or sys.modules.get(f"orbit_lib.{name}")
    if module is not None:
        sys.modules.setdefault(name, module)
        return module
    root = Path(__file__).resolve().parents[1]
    for path in (root / f"{name}.py", root / "orbit_lib" / f"{name}.py"):
        if path.is_file():
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            alias = f"orbit_lib.{name}" if path.parent.name == "orbit_lib" else None
            if alias:
                sys.modules.setdefault(alias, module)
            try:
                spec.loader.exec_module(module)
            except BaseException:
                sys.modules.pop(name, None)
                if alias and sys.modules.get(alias) is module:
                    sys.modules.pop(alias, None)
                raise
            return module
    raise FileNotFoundError(f"Orbit module not found: {name}")


orbitd = sibling("orbitd")
doctor = sibling("orbit_doctor")


def setUpModule():
    gc.collect()


def python_violations(tree):
    """Match actual calls and imports, ignoring docstrings and UI prose."""
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for item in node.names:
                name = item.name if isinstance(node, ast.Import) else f"{node.module}.{item.name}"
                aliases[item.asname or item.name] = name
                if name.split(".")[0] in ("keyring", "keyrings", "secretstorage", "gnomekeyring"):
                    yield node.lineno, "keyring import"

    for node in ast.walk(tree):
        # Catch extracting the private path into a differently named variable
        # before passing it to a reader.
        if isinstance(node, ast.Constant) and node.value == "transcript_path":
            yield node.lineno, "transcript path access"
        if not isinstance(node, ast.Call):
            continue
        name = ast.unparse(node.func)
        root, dot, rest = name.partition(".")
        name = aliases.get(root, root) + dot + rest
        if name in ("os.system", "os.popen", "eval", "exec", "builtins.eval", "builtins.exec"):
            yield node.lineno, name
        for arg in node.keywords:
            if arg.arg == "shell" and isinstance(arg.value, ast.Constant) and arg.value.value:
                yield node.lineno, "shell execution"
        # Check both the receiver (Path(...).read_text()) and arguments
        # (open(...)), including payload lookups for the transcript path.
        if name.rsplit(".", 1)[-1] in ("open", "read_text", "read_bytes", "get_password", "get_credential"):
            source = ast.unparse(node).lower()
            if "transcript" in source or "keyring" in source:
                yield node.lineno, "private data read"
        if name in ("subprocess.run", "subprocess.Popen", "subprocess.check_output", "subprocess.call"):
            if any(isinstance(part, ast.Constant) and part.value in ("secret-tool", "keyctl")
                   for part in ast.walk(node)):
                yield node.lineno, "keyring command"


class SourceInvariants(unittest.TestCase):
    def test_python_entry_points(self):
        files = sorted([*ROOT.glob("orbit*.py"), *(ROOT / "orbit_lib").glob("*.py")])
        self.assertIn(ROOT / "orbitd.py", files)
        self.assertIn(ROOT / "orbit_lib/orbit_db.py", files)
        for path in files:
            with self.subTest(module=path.name):
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=path.name)
                self.assertEqual(list(python_violations(tree)), [])

    def test_audit_distinguishes_prose_from_restricted_calls(self):
        self.assertEqual(list(python_violations(ast.parse('"""Never use shell=True or eval()."""'))), [])
        for example in (
            "run(args, shell=True)", "import os as system_api\nsystem_api.system(cmd)",
            "from os import popen as pipe\npipe(cmd)", "eval(value)", "exec(value)",
            "import keyring as keys", "open(payload['transcript_path'])",
            "Path(transcript).read_bytes()", "src = payload.get('transcript_path')\nopen(src)",
        ):
            with self.subTest(example=example):
                self.assertTrue(list(python_violations(ast.parse(example))))

    def test_first_party_web_sources(self):
        files = [path for path in (ROOT / "web").iterdir() if path.suffix in (".html", ".js", ".css")]
        self.assertIn(ROOT / "web/app.js", files)
        for path in files:
            with self.subTest(asset=path.name):
                self.assertFalse(path.is_symlink())
                source = path.read_text(encoding="utf-8")
                self.assertIsNone(doctor._HTML_SINK.search(source))
                self.assertIsNone(doctor._EXTERNAL.search(doctor._SVG_NAMESPACE.sub("", source)))


class DaemonInvariants(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        web = self.root / "web"
        (web / "vendor").mkdir(parents=True)
        (web / "index.html").write_bytes(b"hello")
        (web / "vendor/test.js").write_bytes(b"local")
        (self.root / "outside").write_bytes(b"private")
        self.daemon = orbitd.OrbitDaemon(port=0, require_auth=True, observer_token=True,
                                         db_path=self.root / "test.sqlite3", web_root=web)
        await self.daemon.start()
        self.addAsyncCleanup(self.daemon.close)
        self.origin = f"http://127.0.0.1:{self.daemon.port}"
        self.auth = self.daemon.auth
        self.pid = orbitd.store.create_project(self.daemon.db, "test", str(self.root))["id"]

    async def request(self, method, path, expected, *, role="controller", data=None, origin=None):
        def exchange():
            headers = {"Origin": self.origin if origin is None else origin}
            if role:
                headers["Authorization"] = "Bearer " + getattr(self.auth, role + "_token")
            body = None
            if data is not None:
                headers["Content-Type"] = "application/json"
                body = json.dumps(data).encode()
            conn = HTTPConnection("127.0.0.1", self.daemon.port, timeout=3)
            try:
                conn.request(method, path, body, headers)
                response = conn.getresponse()
                return response.status, response.headers.as_bytes(), response.read()
            finally:
                conn.close()

        status, headers, body = await asyncio.to_thread(exchange)
        self.assertIn(status, expected if isinstance(expected, tuple) else (expected,), (method, path))
        # Avoid including a token or a response body even in assertion failures.
        for token in (self.auth.controller_token, self.auth.observer_token, self.auth.local_token):
            self.assertFalse(token.encode() in headers or token.encode() in body,
                             "Daemon credential appeared in a response")
        if path.startswith("/api/"):
            return json.loads(body)
        return body

    async def test_static_vendor_and_worktree_containment(self):
        self.assertEqual(await self.request("GET", "/static/index.html", 200), b"hello")
        self.assertEqual(await self.request("GET", "/vendor/test.js", 200), b"local")
        worktrees = f"/api/projects/{self.pid}/worktrees"
        await self.request("GET", worktrees, 200)
        for method, path in (
            ("GET", "/static/../outside"), ("GET", "/vendor/../index.html"),
            ("GET", f"{worktrees}/../diff"), ("DELETE", f"{worktrees}/.."),
        ):
            with self.subTest(method=method, path=path):
                await self.request(method, path, (400, 403, 404))

    async def test_observer_can_read_but_cannot_mutate(self):
        identity = await self.request("GET", "/api/auth/me", 200, role="observer")
        self.assertEqual(identity["role"], "observer")
        before = self.daemon.db.total_changes
        for path in (
            "/api/projects", "/api/groups", "/api/sessions", "/api/sessions/1/input",
            "/api/sessions/1/kill", "/api/sessions/1/restart", "/api/groups/1/dispatch",
            "/api/groups/1/events", "/api/groups/1/batch", f"/api/projects/{self.pid}/worktrees/prune",
        ):
            with self.subTest(path=path):
                error = await self.request("POST", path, 403, role="observer", data={})
                self.assertEqual(error["error"]["code"], "forbidden")
        await self.request("DELETE", f"/api/projects/{self.pid}/worktrees/sample", 403, role="observer")
        self.assertEqual(self.daemon.db.total_changes, before)

    async def test_wrong_origin_rejected_even_for_controller(self):
        await self.request("POST", "/api/projects", 403, origin="https://other.invalid",
                           data={"name": "new", "root_path": str(self.root)})
        self.assertEqual(len(orbitd.store.list_projects(self.daemon.db)), 1)

    async def test_invalid_pairing_is_rate_limited(self):
        for _ in range(5):
            await self.request("POST", "/api/auth/pair", 401, role=None, data={"token": "invalid"})
        error = await self.request("POST", "/api/auth/pair", 429, role=None, data={"token": "invalid"})
        self.assertEqual(error["error"]["code"], "rate_limited")

    async def test_api_errors_do_not_echo_pairing_tokens(self):
        for token in (self.auth.controller_token, self.auth.observer_token):
            await self.request("POST", "/api/auth/pair", 403, data={"token": token},
                               origin="https://other.invalid", role=None)
        await self.request("GET", "/api/projects", 401, role=None)
        await self.request("GET", "/api/projects/9999", 404)
        await self.request("POST", "/api/projects", 400, data={})

    def test_session_environment_exports_orbit_ctl(self):
        session = {"id": 7, "project_id": self.pid, "group_id": None}
        env = self.daemon._environment(session)
        self.assertEqual(env["ORBIT_CTL"], str(ROOT / "orbit_ctl.py"))
        self.assertEqual(env["ORBIT_SESSION_ID"], "7")
        self.assertEqual(env["ORBIT_PROJECT_ID"], str(self.pid))
        self.assertNotIn("ORBIT_TOKEN", env)

        coord_env = self.daemon._environment({"id": 8, "project_id": self.pid, "group_id": 1, "role": "coordinator"})
        self.assertEqual(coord_env["ORBIT_TOKEN"], self.auth.local_token)

        worker_env = self.daemon._environment({"id": 9, "project_id": self.pid, "group_id": 1, "role": "worker"})
        self.assertIn("ORBIT_TOKEN", worker_env)
        self.assertNotEqual(worker_env["ORBIT_TOKEN"], self.auth.local_token)
        self.assertTrue(self.auth.revoke_worker_token(9))


if __name__ == "__main__":
    unittest.main()
