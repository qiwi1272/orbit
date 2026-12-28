"""Offline source-boundary, bundle and isolated CLI tests for the four runtimes."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import orbit_runtimes as runtimes


ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINTS = {"daemon": "orbitd.py", "workspace": "orbit_workspace.py",
               "hub": "orbit_hub.py", "accounts": "orbit.py"}
ROOT_FILES = {
    "daemon": ("orbitd.py", "orbit_hub.py", "orbit_ctl.py"),
    "workspace": ("orbit_workspace.py", "orbit_hub.py"),
    "hub": ("orbit_hub.py",),
    "accounts": ("orbit.py", "orbit_status.py", "orbit_title.py", "orbit_notify.py"),
}
LIB_MODULES = {
    "daemon": ("db auth ws pty exec harnesses groups dispatch worktrees batch cloud_batch recovery search "
               "portable remotes settings files shared forgejo lan_viewer waves doctor agent_kit"),
    "workspace": "remotes forgejo lan_viewer ws",
    "hub": "forgejo lan_viewer remotes",
    "accounts": "db checkin chrome launch",
}
WEB = {"web/index.html": b"<title>Orbit</title>", "web/vendor/dist/app.js": b"// asset\n",
       "web/icons/mark.bin": bytes(range(256))}
SKILLS = {"skills/orbit/SKILL.md": b"# Orbit\n",
          "skills/orbit/references/cli-reference.md": b"# CLI reference\n",
          "skills/other/example.txt": b"example\n"}
MANIFEST = "runtime-manifest.json"


def python_files(name):
    return (
        *ROOT_FILES[name],
        "orbit_lib/__init__.py",
        *(f"orbit_lib/orbit_{mod}.py" for mod in LIB_MODULES[name].split()),
    )


class DescriptorTests(unittest.TestCase):
    def test_locked_descriptors_are_independent(self):
        self.assertEqual(runtimes.SCHEMA_VERSION, 1)
        self.assertEqual(runtimes.RUNTIMES, tuple(ENTRYPOINTS))
        rows = runtimes.list_runtimes()
        self.assertEqual([row["name"] for row in rows], list(ENTRYPOINTS))
        for row in rows:
            name = row["name"]
            self.assertEqual(row["entrypoint"], ENTRYPOINTS[name])
            self.assertIs(row["include_web"], name in ("daemon", "workspace"))
            self.assertIs(row["include_skills"], name in ("daemon", "workspace"))
            self.assertEqual(row["python_files"], python_files(name))
            self.assertTrue(row["forbidden_imports"])
            self.assertTrue(row["description"])
            row.clear()
        self.assertEqual([row["entrypoint"] for row in runtimes.list_runtimes()],
                         list(ENTRYPOINTS.values()))

    def test_real_checkout(self):
        names = ["daemon", "hub", "accounts"]
        if (ROOT / "orbit_workspace.py").is_file():
            names.append("workspace")
        for name in names:
            with self.subTest(runtime=name):
                self.assertEqual(runtimes.verify_runtime_boundaries(runtime=name), {
                    "ok": True, "checked_runtimes": [name], "missing_files": [], "violations": [],
                })


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "source"
        self.root.mkdir()
        self.dest = self.base / "bundles" / "target"
        for name in ENTRYPOINTS:
            for filename in python_files(name):
                file = self.root / filename
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(
                    f'# {filename}\nraise AssertionError("Do not import fixtures")\n', encoding="utf-8")
        self.write_assets(WEB)
        (self.root / "web/.cache").mkdir()
        for path in ("extra.py", "accounts.sqlite3", ".env", "web/.cache/data", "web/vendor/.hidden"):
            (self.root / path).write_bytes(b"excluded")

    def write_assets(self, assets):
        for path, data in assets.items():
            file = self.root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)


class BoundaryTests(Fixture):
    def test_verify_all_and_runtime_selection(self):
        self.assertEqual(runtimes.verify_runtime_boundaries(str(self.root)), {
            "ok": True, "checked_runtimes": list(ENTRYPOINTS), "missing_files": [], "violations": [],
        })
        (self.root / "orbit_hub.py").write_text("import orbit_ws\n")
        report = runtimes.verify_runtime_boundaries(self.root)
        self.assertFalse(report["ok"])
        self.assertEqual(report["violations"], [
            {"runtime": "hub", "file": "orbit_hub.py", "line": 1, "import": "orbit_ws"},
        ])
        self.assertTrue(runtimes.verify_runtime_boundaries(self.root, runtime="workspace")["ok"])

    def test_forbidden_imports_and_siblings_in_each_runtime(self):
        for name, entrypoint in ENTRYPOINTS.items():
            with self.subTest(runtime=name):
                mod = "orbit_pty" if name == "accounts" else "tkinter"
                sibling = "orbit_hub" if name == "accounts" else "orbit_chrome"
                (self.root / entrypoint).write_text(
                    f"import sys, {mod}.sub as alias\n"
                    f"from {mod} import x\n"
                    f"from . import {sibling} as alias2\n"
                    f"if False:\n    sibling('{sibling}')\n"
                    f"loader.sibling(name='{sibling}')\n"
                    f"# import {mod}\n"
                    f"sample = 'import {mod}'\n"
                    f"import {mod}_extra\nsibling(sample)\n")
                report = runtimes.verify_runtime_boundaries(self.root, runtime=name)
                self.assertFalse(report["ok"])
                self.assertEqual([(v["line"], v["import"]) for v in report["violations"]],
                                 [(1, mod), (2, mod), (3, sibling), (5, sibling), (6, sibling)])

    def test_missing_unsafe_and_malformed_sources(self):
        for path in python_files("hub"):
            (self.root / path).unlink()
        (self.root / "orbit_lib/orbit_forgejo.py").symlink_to(self.root / "orbit.py")
        (self.root / "orbit_lib/orbit_lan_viewer.py").mkdir()
        (self.root / "orbit_lib/orbit_remotes.py").write_text("def invalid_source_marker(\n")
        report = runtimes.verify_runtime_boundaries(self.root, runtime="hub")
        self.assertFalse(report["ok"])
        self.assertEqual([row["file"] for row in report["missing_files"]], list(python_files("hub")[:4]))
        self.assertEqual(report["violations"][0]["file"], "orbit_lib/orbit_remotes.py")
        self.assertNotIn("invalid_source_marker", json.dumps(report))

    def test_unknown_runtime(self):
        with self.assertRaises(ValueError):
            runtimes.verify_runtime_boundaries(self.root, runtime="other")
        with self.assertRaises(ValueError):
            runtimes.export_runtime_bundle("other", self.dest, root=self.root)
        self.assertFalse(self.dest.exists())


class ExportTests(Fixture):
    def test_keep_exports_out_of_source_and_asset_trees(self):
        for dest in (self.root, self.root / "web", self.root / "web/bundle",
                     self.root / "skills", self.root / "skills/orbit/bundle",
                     self.root / "web/../skills/bundle"):
            with self.subTest(dest=dest), self.assertRaises(ValueError):
                runtimes.export_runtime_bundle("daemon", dest, root=self.root)
        self.assertFalse((self.root / "web/bundle").exists())
        self.assertFalse((self.root / "skills").exists())

    def test_exact_contents_hashes_and_modes_for_all_runtimes(self):
        self.write_assets(SKILLS)
        self.write_assets({"skills/.cache/data": b"excluded", "skills/orbit/.hidden": b"excluded"})
        os.mkfifo(self.root / "web/pipe")
        os.mkfifo(self.root / "skills/orbit/pipe")
        for name, entrypoint in ENTRYPOINTS.items():
            with self.subTest(runtime=name):
                dest = self.dest / name
                result = runtimes.export_runtime_bundle(name, str(dest), root=str(self.root))
                expected = set(python_files(name))
                if name in ("daemon", "workspace"):
                    expected.update(WEB)
                    expected.update(SKILLS)
                self.assertEqual(result, {
                    "runtime": name, "dest": str(dest), "files_copied": len(expected),
                    "manifest_path": str(dest / MANIFEST),
                })
                actual = {p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()}
                self.assertEqual(actual, expected | {MANIFEST})
                hashes = {}
                for path in expected:
                    data = (self.root / path).read_bytes()
                    self.assertEqual((dest / path).read_bytes(), data)
                    hashes[path] = hashlib.sha256(data).hexdigest()
                self.assertEqual(json.loads((dest / MANIFEST).read_text()), {
                    "schema": 1, "runtime": name, "entrypoint": entrypoint, "files": hashes,
                })
                for path in (self.dest.parent, self.dest, dest, *dest.rglob("*")):
                    mode = 0o700
                    if path.is_file():
                        mode = 0o644 if path.relative_to(dest).as_posix() in WEB else 0o600
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode, path)

    def test_missing_skills_directory_is_optional(self):
        for name in ("daemon", "workspace"):
            with self.subTest(runtime=name):
                dest = self.dest / name
                runtimes.export_runtime_bundle(name, dest, root=self.root)
                self.assertFalse((dest / "skills").exists())
                files = json.loads((dest / MANIFEST).read_text())["files"]
                self.assertEqual(set(files), set(python_files(name)) | set(WEB))

    def test_refuse_unsafe_skills_root_and_nested_links(self):
        skills = self.root / "skills"
        skills.write_bytes(b"not a directory")
        with self.assertRaises(PermissionError):
            runtimes.export_runtime_bundle("daemon", self.dest, root=self.root)
        skills.unlink()
        for path, target in ((skills, self.root / "web"), (skills, self.base / "missing"),
                             (skills / "orbit/references", self.root / "web"),
                             (skills / "orbit/SKILL.md", self.root / "extra.py")):
            with self.subTest(path=path, target=target):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to(target)
                with self.assertRaises(PermissionError):
                    runtimes.export_runtime_bundle("workspace", self.dest, root=self.root)
                path.unlink()
        self.assertFalse(self.dest.exists())

    def test_no_manifest_and_safe_replacement(self):
        self.dest.mkdir(parents=True)
        original = self.base / "original"
        original.write_bytes(b"preserve")
        os.link(original, self.dest / "orbit_hub.py")
        result = runtimes.export_runtime_bundle("hub", self.dest, root=self.root, include_manifest=False)
        self.assertIsNone(result["manifest_path"])
        self.assertEqual({p.relative_to(self.dest).as_posix() for p in self.dest.rglob("*") if p.is_file()},
                         set(python_files("hub")))
        self.assertEqual(original.read_bytes(), b"preserve")
        self.assertEqual((self.dest / "orbit_hub.py").read_bytes(),
                         (self.root / "orbit_hub.py").read_bytes())
        with patch.object(runtimes.os, "replace", side_effect=OSError("failed")), \
                self.assertRaises(OSError):
            runtimes.export_runtime_bundle("hub", self.dest, root=self.root)
        self.assertEqual({p.relative_to(self.dest).as_posix() for p in self.dest.rglob("*") if p.is_file()},
                         set(python_files("hub")))

    def test_refuse_source_links_and_missing_modules(self):
        link = self.base / "alias"
        link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(PermissionError):
            runtimes.export_runtime_bundle("hub", self.dest, root=link)
        for path, target in (("web/vendor/alias", self.base), ("web/link", self.root / "extra.py"),
                             ("orbit_workspace.py", self.root / "orbit_lib/orbit_db.py")):
            with self.subTest(path=path):
                file = self.root / path
                file.unlink(missing_ok=True)
                file.symlink_to(target)
                with self.assertRaises(PermissionError):
                    runtimes.export_runtime_bundle("workspace", self.dest, root=self.root)
                file.unlink()
        with self.assertRaises(FileNotFoundError):
            runtimes.export_runtime_bundle("workspace", self.dest, root=self.root)
        self.assertFalse(self.dest.exists())

    def test_refuse_destination_links_including_ancestors_and_manifest(self):
        self.write_assets(SKILLS)
        outside = self.base / "outside"
        outside.mkdir()
        protected = outside / "file"
        protected.write_bytes(b"preserve")
        targets = (".", "web", "web/vendor", "web/icons/mark.bin", "skills",
                   "skills/orbit/references", "skills/orbit/SKILL.md", "orbitd.py", MANIFEST)
        for i, path in enumerate(targets):
            with self.subTest(path=path):
                dest = self.dest / str(i)
                link = dest / path
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(protected if link.suffix else outside)
                with self.assertRaises(PermissionError):
                    runtimes.export_runtime_bundle("daemon", dest, root=self.root)
                self.assertTrue(link.is_symlink())
                self.assertFalse((dest / "orbit_lib/orbit_db.py").exists())
        with self.assertRaises(PermissionError):
            runtimes.export_runtime_bundle("hub", self.dest / "0/child", root=self.root)
        self.assertEqual(list(outside.iterdir()), [protected])
        self.assertEqual(protected.read_bytes(), b"preserve")


class NestedOrbitLibTests(Fixture):
    def setUp(self):
        super().setUp()
        self.lib = self.root / "orbit_lib"
        self.lib.mkdir(exist_ok=True)
        (self.lib / "__init__.py").write_bytes(b"")
        (self.lib / "orbit_forgejo.py").write_text("x = 1\n", encoding="utf-8")
        self.nested_spec = {
            **runtimes.RUNTIME_SPECS,
            "hub": {
                **runtimes.RUNTIME_SPECS["hub"],
                "python_files": ("orbit_hub.py", "orbit_lib/__init__.py", "orbit_lib/orbit_forgejo.py"),
            },
        }

    def test_verify_nested_files_and_subpackage_imports(self):
        with patch.dict(runtimes.RUNTIME_SPECS, self.nested_spec):
            self.assertEqual(runtimes.verify_runtime_boundaries(self.root, runtime="hub"), {
                "ok": True, "checked_runtimes": ["hub"], "missing_files": [], "violations": [],
            })
            (self.lib / "orbit_forgejo.py").write_text(
                "import orbit_lib.orbit_ws\n"
                "from orbit_lib import orbit_ws\n"
                "from orbit_lib.orbit_ws import x\n"
                "sibling('orbit_lib.orbit_ws')\n",
                encoding="utf-8",
            )
            report = runtimes.verify_runtime_boundaries(self.root, runtime="hub")
            self.assertFalse(report["ok"])
            self.assertEqual(
                [(v["file"], v["line"], v["import"]) for v in report["violations"]],
                [("orbit_lib/orbit_forgejo.py", line, "orbit_ws") for line in (1, 2, 3, 4)],
            )

    def test_refuse_symlinked_orbit_lib_and_export_nested_manifest(self):
        outside = self.base / "outside"
        outside.mkdir()
        real_file = outside / "real.py"
        real_file.write_text("ok = True\n", encoding="utf-8")
        with patch.dict(runtimes.RUNTIME_SPECS, self.nested_spec):
            for dest in (self.root / "orbit_lib", self.root / "orbit_lib/bundle"):
                with self.subTest(dest=dest), self.assertRaises(ValueError):
                    runtimes.export_runtime_bundle("hub", dest, root=self.root)
            (self.lib / "orbit_forgejo.py").unlink()
            (self.lib / "orbit_forgejo.py").symlink_to(real_file)
            report = runtimes.verify_runtime_boundaries(self.root, runtime="hub")
            self.assertFalse(report["ok"])
            self.assertEqual(report["missing_files"], [{"runtime": "hub", "file": "orbit_lib/orbit_forgejo.py"}])
            with self.assertRaises(PermissionError):
                runtimes.export_runtime_bundle("hub", self.dest / "file_link", root=self.root)
            shutil.rmtree(self.lib)
            self.lib.symlink_to(outside, target_is_directory=True)
            self.assertFalse(runtimes.verify_runtime_boundaries(self.root, runtime="hub")["ok"])
            with self.assertRaises(PermissionError):
                runtimes.export_runtime_bundle("hub", self.dest / "dir_link", root=self.root)
            self.lib.unlink()
            self.lib.mkdir()
            (self.lib / "__init__.py").write_bytes(b"")
            (self.lib / "orbit_forgejo.py").write_text("x = 2\n", encoding="utf-8")
            dest = self.dest / "clean"
            runtimes.export_runtime_bundle("hub", dest, root=self.root)
            self.assertEqual(stat.S_IMODE((dest / "orbit_lib").stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((dest / "orbit_lib/orbit_forgejo.py").stat().st_mode), 0o600)
            manifest = json.loads((dest / MANIFEST).read_text(encoding="utf-8"))
            self.assertEqual(
                manifest["files"]["orbit_lib/orbit_forgejo.py"],
                hashlib.sha256(b"x = 2\n").hexdigest(),
            )


class SystemdTests(unittest.TestCase):
    def test_service_commands_and_hardening(self):
        for name in ("daemon", "workspace", "hub"):
            with self.subTest(runtime=name):
                text = runtimes.render_systemd_unit(name, workdir="/srv/orbit")
                lines = text.splitlines()
                self.assertEqual([line for line in lines if line.startswith("[")],
                                 ["[Unit]", "[Service]", "[Install]"])
                script = "/srv/orbit/" + ENTRYPOINTS[name]
                self.assertIn(f"ExecStart=/usr/bin/python3 -I {script} --host 127.0.0.1", lines)
                for line in ("WorkingDirectory=/srv/orbit", "NoNewPrivileges=true", "PrivateTmp=true"):
                    self.assertIn(line, lines)
                self.assertNotIn("Environment=", text)

    def test_custom_options_and_word_boundaries(self):
        unit = runtimes.render_systemd_unit(
            "daemon", workdir="/opt/Orbit app", python_bin="/srv/bin/python", host="::1",
            port=65535, path_prefix="/opt/CLI tools",
            extra_args=("--require-auth", "--db", "/data/my db"),
        )
        self.assertIn('Environment="PATH=/opt/CLI tools:/usr/local/bin:/usr/bin:/bin"', unit)
        self.assertIn('ExecStart=/srv/bin/python -I "/opt/Orbit app/orbitd.py" --host ::1 '
                      '--port 65535 --require-auth --db "/data/my db"', unit)

    def test_reject_unsafe_service_parameters(self):
        for name in ("accounts", "unknown"):
            with self.subTest(runtime=name), self.assertRaises(ValueError):
                runtimes.render_systemd_unit(name, workdir="/opt")
        with self.assertRaises(ValueError):
            runtimes.render_systemd_unit("workspace", workdir="/opt", host="0.0.0.0")
        invalid = {
            "workdir": ("relative", "/a/%i", "/tmp\nExecStart=/bad", "/x\\", "/tmp\x00"),
            "python_bin": ("python3", "/usr/bin/python\r", "/bin/$PROGRAM", None),
            "path_prefix": ("", "relative", "/opt/bin:/tmp", "/tmp\t", "/bin\x7f"),
            "host": ("", "-bad", "host:123", "a b", "x\n", "1.2.3.999", "bad;arg", None),
            "port": (0, -1, 65536, True, 1.2, "80"),
            "extra_args": ("--lan", None, [None], ["\n"], ["x\0"], ["a\u0085b"], [";"],
                           ["$HOME"], ["%i"], ["--token=example"], ["--host=example"], ["--port", "0"]),
        }
        for key, values in invalid.items():
            for value in values:
                kwargs = {"workdir": "/opt", key: value}
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    runtimes.render_systemd_unit("daemon", **kwargs)


class CliTests(Fixture):
    def setUp(self):
        super().setUp()
        self.script = self.root / "orbit_runtimes.py"
        shutil.copyfile(ROOT / self.script.name, self.script)

    def cli(self, *args, status=0):
        result = subprocess.run([sys.executable, "-I", "-B", self.script, *args], cwd=self.base,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, status, result.stderr or result.stdout)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout) if "--json" in args else result.stdout

    def test_list_verify_and_failure_status(self):
        rows = self.cli("list", "--json")
        self.assertEqual([row["name"] for row in rows], list(ENTRYPOINTS))
        self.assertIn("orbit_hub.py", self.cli("list"))
        report = self.cli("--json", "verify")
        self.assertTrue(report["ok"])
        self.assertEqual(report["checked_runtimes"], list(ENTRYPOINTS))
        failure = self.cli("verify", "--runtime", "accounts", "--root", self.base, "--json", status=1)
        self.assertFalse(failure["ok"])
        self.assertEqual(failure["checked_runtimes"], ["accounts"])
        (self.root / "orbit_workspace.py").write_text("import sqlite3\n")
        self.assertIn("forbidden import sqlite3", self.cli("verify", status=1))

    def test_export_from_isolated_fixture(self):
        for name in ENTRYPOINTS:
            with self.subTest(runtime=name):
                dest = self.dest / name
                result = self.cli("export", "--runtime", name, "--dest", dest, "--json")
                self.assertEqual(result["runtime"], name)
                self.assertEqual(result["manifest_path"], str(dest / MANIFEST))
                self.assertTrue((dest / MANIFEST).is_file())
                self.assertFalse((dest / self.script.name).exists())
        other = self.base / "without"
        self.assertIn("hub", self.cli("export", "--runtime", "hub", "--dest", other, "--no-manifest"))
        self.assertFalse((other / MANIFEST).exists())

    def test_systemd_text_json_and_invalid_input(self):
        for name in ("daemon", "workspace", "hub"):
            with self.subTest(runtime=name):
                args = ("systemd", "--runtime", name, "--workdir", "/opt/orbit",
                        "--host", "localhost", "--port", "8123", "--path-prefix", "/opt/bin",
                        "--python-bin", "/usr/local/bin/python3")
                text = self.cli(*args)
                self.assertIn(f"/usr/local/bin/python3 -I /opt/orbit/{ENTRYPOINTS[name]} "
                              "--host localhost --port 8123", text)
                self.assertIn("PATH=/opt/bin:", text)
                self.assertEqual(self.cli(*args, "--json"), {"runtime": name, "unit": text})
        error = self.cli("systemd", "--runtime", "hub", "--workdir", "/bad\nline", "--json", status=1)
        self.assertIn("error", error)
        self.assertNotIn("/bad", str(error))


if __name__ == "__main__":
    unittest.main()
