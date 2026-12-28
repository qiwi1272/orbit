"""Offline hygiene checks for public source files and the four runtime bundles."""
from __future__ import annotations

from collections.abc import Iterable
import hashlib
import importlib.util
import sys
import json
from pathlib import Path
import re
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def _repo_files() -> tuple[Path, ...]:
    paths = [
        *ROOT.glob("orbit*.py"),
        *(ROOT / "orbit_lib").glob("*.py"),
        *(p for p in (ROOT / "web").iterdir() if p.is_file() and p.suffix in (".html", ".js", ".css")),
        *(p for p in (ROOT / "docs").glob("*.md")),
        *(p for p in (ROOT / "skills").rglob("*.md") if p.is_file()),
        *(p for p in (ROOT / "tests").glob("*.py")),
    ]
    for name in ("README.md", "CHANGELOG.md", "CONTRIBUTING.md", "AGENTS.md", "SECURITY.md"):
        candidate = ROOT / name
        if candidate.is_file():
            paths.append(candidate)
    return tuple(sorted(set(paths)))


TARGET_FILES = _repo_files()

ALLOWED_HOME_USERS = frozenset({"user", "hub", "a", "ab", "alice", "bob", "dev", "orbit"})
_TEN_HOST_RE = re.compile(r"(?<!\d)10\.0\.0\.(?:25[0-4]|2[0-4]\d|1\d\d|[1-9]\d?)(?!\d)")
_HOME_PATH_RE = re.compile(r"/home/([A-Za-z0-9._-]+)")
_VENDOR_HOST_RE = re.compile(r"\b" + "rad" + "xa" + r"\b", re.IGNORECASE)
_SECRET_RE = re.compile(r"\bghp_[A-Za-z0-9]{10,}|\bgithub_pat_[A-Za-z0-9_]{10,}|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")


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


orbit_runtimes = sibling("orbit_runtimes")


def scan_files(paths: Iterable[Path]) -> list[tuple[str, int, str]]:
    """Return (relative_path, line_no, rule) for generic public-hygiene violations."""
    hits = []
    for path in paths:
        name = str(path.relative_to(ROOT) if path.is_relative_to(ROOT) else path)
        with path.open(encoding="utf-8", errors="replace") as source:
            for number, line in enumerate(source, 1):
                if _TEN_HOST_RE.search(line):
                    hits.append((name, number, "hardcoded_10_host_ip"))
                for match in _HOME_PATH_RE.finditer(line):
                    if match.group(1) not in ALLOWED_HOME_USERS:
                        hits.append((name, number, "non_placeholder_home_path"))
                if _VENDOR_HOST_RE.search(line):
                    hits.append((name, number, "hardware_specific_hub_name"))
                if _SECRET_RE.search(line):
                    hits.append((name, number, "credential_material"))
    return hits


class PublicReleaseTests(unittest.TestCase):
    def test_no_internal_wave_contracts(self):
        self.assertEqual(sorted(p.name for p in (ROOT / "docs").glob("wave*-contract.md")), [])

    def test_scanner_catches_generic_hygiene_issues(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "example.txt"
            path.write_text("\n".join([
                "host=" + "10.0." + "0.42",
                "cidr=10.0.0.0/24",
                "home=" + "/ho" + "me/exampleperson/work",
                "placeholder=/home/user/Projects",
                "board=" + "Rad" + "xa Zero 3E",
                "tok=" + "ghp_" + "A" * 20,
                "key=-----BEGIN " + "OPENSSH PRIVATE KEY-----",
            ]) + "\n", encoding="utf-8")
            hits = scan_files([path])
            self.assertEqual(
                [(line, rule) for _, line, rule in hits],
                [
                    (1, "hardcoded_10_host_ip"),
                    (3, "non_placeholder_home_path"),
                    (5, "hardware_specific_hub_name"),
                    (6, "credential_material"),
                    (7, "credential_material"),
                ],
            )

    def test_owned_files_leak_free(self):
        hits = scan_files(TARGET_FILES)
        self.assertEqual(hits, [])

    def test_all_runtime_exports_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            for runtime in ("daemon", "workspace", "hub", "accounts"):
                with self.subTest(runtime=runtime):
                    dest = Path(tmp) / runtime
                    orbit_runtimes.export_runtime_bundle(runtime, dest, root=ROOT)
                    manifest_path = dest / "runtime-manifest.json"
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    self.assertEqual(manifest["runtime"], runtime)
                    hashes = {
                        path.relative_to(dest).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                        for path in dest.rglob("*") if path.is_file() and path != manifest_path
                    }
                    self.assertEqual(hashes, manifest["files"])
                    self.assertIn(manifest["entrypoint"], hashes)
                    if runtime in ("daemon", "workspace"):
                        self.assertIn("skills/orbit/SKILL.md", hashes)


if __name__ == "__main__":
    unittest.main()
