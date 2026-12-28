"""Offline schema, private storage and environment tests for Orbit settings."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import MappingProxyType
import unittest
from unittest.mock import patch

from orbit_lib import orbit_settings as settings


DEFAULTS = {
    "forgejo_url": "",
    "forgejo_repos": [],
    "forgejo_provider": "auto",
    "forgejo_token_path": "",
    "use_mullvad_exclude": False,
    "lan_viewer_url": "",
    "default_harness": "shell",
    "default_codex_profile": "",
}
SAVED = {
    "forgejo_url": "https://localhost:3000/code",
    "forgejo_repos": ["team/repo", "team/second"],
    "forgejo_provider": "gitea",
    "forgejo_token_path": "/run/orbit/forgejo.token",
    "use_mullvad_exclude": True,
    "lan_viewer_url": "http://localhost:8080",
    "default_harness": "codex",
    "default_codex_profile": "dev_1.0-main",
}


class ValidationTests(unittest.TestCase):
    def test_isolated_import_keeps_search_path(self):
        script = (
            "import runpy, sys\n"
            "before = sys.path.copy()\n"
            "module = runpy.run_path(sys.argv[1])\n"
            "assert module['validate_settings']({})['default_harness'] == 'shell'\n"
            "assert sys.path == before\n"
        )
        subprocess.run([sys.executable, "-I", "-B", "-c", script, settings.__file__],
                       check=True, stdin=subprocess.DEVNULL, timeout=10)

    def test_constants_and_fresh_defaults(self):
        self.assertEqual(settings.DEFAULT_SETTINGS_PATH, Path.home() / ".orbit-agy/settings.json")
        self.assertEqual(settings.SCHEMA_VERSION, 1)
        self.assertEqual(set(settings.PROVIDERS), {"auto", "forgejo", "gitea", "git"})
        result = settings.validate_settings({})
        self.assertEqual(result, DEFAULTS)
        result["forgejo_repos"].append("team/new")
        self.assertEqual(settings.validate_settings({}), DEFAULTS)

    def test_normalizes_without_mutating_input(self):
        source = dict(SAVED, forgejo_url=SAVED["forgejo_url"] + "/",
                      lan_viewer_url=SAVED["lan_viewer_url"] + "//",
                      forgejo_repos=["team/repo", "team/second", "team/repo"])
        result = settings.validate_settings(MappingProxyType(source))
        self.assertEqual(result, SAVED)
        self.assertTrue(source["forgejo_url"].endswith("/"))
        result["forgejo_repos"].clear()
        self.assertEqual(len(source["forgejo_repos"]), 3)

    def test_rejects_non_objects_unknown_fields_and_wrong_types(self):
        for data in (None, False, [], "", 1, {"schema": 1}, {"settings": {}},
                     {"extra": True}, {"Forgejo_URL": ""}, {"token": "fictional"}):
            with self.subTest(data=data), self.assertRaises(ValueError) as error:
                settings.validate_settings(data)
            self.assertNotIn("fictional", str(error.exception))
        for key, default in DEFAULTS.items():
            for value in (None, {}, [], (), 0, 1, False, True, "", "true"):
                if type(value) is not type(default):
                    with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                        settings.validate_settings({key: value})

    def test_url_and_repo_validation(self):
        for key in ("forgejo_url", "lan_viewer_url"):
            for url in ("https://example.org", "http://user:fictional@localhost", "ftp://localhost",
                        "http://localhost:65536", "http://localhost?q=1", "http://localhost/#a"):
                with self.subTest(key=key, url=url), self.assertRaises(ValueError) as error:
                    settings.validate_settings({key: url})
                self.assertNotIn("fictional", str(error.exception))
        full = [f"Team-x/repo_{i}.git" for i in range(32)]
        self.assertEqual(settings.validate_settings({"forgejo_repos": full})["forgejo_repos"], full)
        for repos in (full + ["team/extra"], ["a/b"] * 33, ["a"], ["a/b/c"], ["a/.."],
                      ["./b"], ["org/r e p o"], ["ok/first", ""], [None], [{}], [["a/b"]]):
            with self.subTest(repos=repos), self.assertRaises(ValueError):
                settings.validate_settings({"forgejo_repos": repos})

    def test_provider_harness_and_codex_profile(self):
        for key, allowed, invalid in (
            ("forgejo_provider", settings.PROVIDERS, ("", "github", "AUTO")),
            ("default_harness", ("agy", "codex", "shell"), ("", "bash", "Codex")),
            ("default_codex_profile", ("", "dev_1.2-3", "z" * 64),
             ("-dev", "a/b", "dev\n", "a b", "z" * 65)),
        ):
            for value in allowed:
                with self.subTest(key=key, value=value):
                    self.assertEqual(settings.validate_settings({key: value})[key], value)
            for value in invalid:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    settings.validate_settings({key: value})

    def test_token_path_is_only_a_printable_absolute_path(self):
        key = "forgejo_token_path"
        for value in ("", "/run/orbit/tökén file", "/" + "z" * 1023):
            with self.subTest(value=value):
                self.assertEqual(settings.validate_settings({key: value})[key], value)
        for value in ("relative", "~/token", "/run/../token", "/run/..", "/tmp/\0bad",
                      "/run/bad\n", "/run/\u202e", "/" + "z" * 1024):
            with self.subTest(value=value), self.assertRaises(ValueError):
                settings.validate_settings({key: value})

    def test_credential_shapes_rejected_even_in_otherwise_valid_fields(self):
        for fields in (
            {"forgejo_url": "http://localhost/token=fictional"},
            {"lan_viewer_url": "http://localhost/secret%3Dfictional"},
            {"forgejo_token_path": "/run/Bearer fictional"},
            {"forgejo_token_path": "/run/PRIVATE_KEY:fictional"},
            {"forgejo_token_path": "/run/" + "a1" * 20},
            {"forgejo_repos": ["team/" + "A2" * 32]},
            {"default_codex_profile": "b3" * 32},
            {"default_codex_profile": "ghp_" + "fictional" * 3},
        ):
            with self.subTest(key=next(iter(fields))), self.assertRaises(ValueError) as error:
                settings.validate_settings(fields)
            self.assertNotIn("fictional", str(error.exception))


class SettingsFileTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "config" / "settings.json"


class StorageTests(SettingsFileTestCase):
    def test_missing_defaults_and_private_round_trip(self):
        with patch.object(settings, "DEFAULT_SETTINGS_PATH", self.path):
            self.assertEqual(settings.load_settings(), DEFAULTS)
            self.assertFalse(self.path.parent.exists())
            self.assertEqual(settings.save_settings(SAVED), self.path)
            self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
            self.assertEqual(json.loads(self.path.read_text("utf-8")), SAVED)
            self.assertEqual(settings.load_settings(str(self.path)), SAVED)
            settings.save_settings({"default_harness": "agy"})
            self.assertEqual(settings.load_settings(), dict(DEFAULTS, default_harness="agy"))

    def test_update_preserves_saved_fields_and_ignores_environment(self):
        with patch.dict(os.environ, {"ORBIT_FORGEJO_PROVIDER": "git"}, clear=True):
            self.assertEqual(settings.update_settings({"default_harness": "agy"}, self.path),
                             dict(DEFAULTS, default_harness="agy"))
            update = {"forgejo_repos": ["b/two", "a/one", "b/two"]}
            expected = dict(DEFAULTS, default_harness="agy", forgejo_repos=["b/two", "a/one"])
            self.assertEqual(settings.update_settings(update, self.path), expected)
            self.assertEqual(settings.load_settings(self.path), expected)

    def test_bad_writes_do_not_publish_any_data(self):
        for write in (settings.save_settings, settings.update_settings):
            with self.assertRaises(ValueError):
                write({"forgejo_token_path": "/run/password=fictional"}, self.path)
            self.assertFalse(self.path.parent.exists())
        settings.save_settings(SAVED, self.path)
        original = self.path.read_bytes()
        for write in (settings.save_settings, settings.update_settings):
            for data in (None, [], {"pat": "fictional"}, {"forgejo_url": "http://localhost/seed=x"},
                         {"forgejo_repos": ["a/invalid/slug"]}, {"use_mullvad_exclude": 1}):
                with self.subTest(write=write, data=data), self.assertRaises(ValueError):
                    write(data, self.path)
                self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_load_revalidates_json_and_rejects_duplicate_fields(self):
        settings.save_settings({}, self.path)
        for raw in (b"{", b"\xff", b"null", b"[]", b'{"extra":"fictional"}',
                    b'{"use_mullvad_exclude":1}', b'{"forgejo_repos":["bad"]}',
                    b'{"forgejo_url":"http://localhost/token=fictional","forgejo_url":""}'):
            self.path.write_bytes(raw)
            with self.subTest(raw=raw), self.assertRaises(ValueError) as error:
                settings.load_settings(self.path)
            self.assertNotIn("fictional", str(error.exception))
            with self.assertRaises(ValueError):
                settings.update_settings({}, self.path)
            self.assertEqual(self.path.read_bytes(), raw)

    def assert_path_refused(self, path):
        with self.assertRaises(PermissionError):
            settings.load_settings(path)
        with self.assertRaises(PermissionError):
            settings.save_settings({}, path)
        with self.assertRaises(PermissionError):
            settings.update_settings({}, path)

    def test_file_permissions_and_nonregular_files(self):
        settings.save_settings(SAVED, self.path)
        for mode in (0o640, 0o604, 0o601, 0o660):
            self.path.chmod(mode)
            with self.subTest(mode=mode):
                self.assert_path_refused(self.path)
        self.path.chmod(0o400)
        self.assertEqual(settings.load_settings(self.path), SAVED)
        pipe = self.root / "pipe"
        os.mkfifo(pipe, 0o600)
        real_open = os.open

        def checked_open(path, flags):
            # Check before opening so a regression cannot hang the test on the FIFO.
            self.assertTrue(flags & os.O_NOFOLLOW)
            self.assertTrue(flags & os.O_NONBLOCK)
            return real_open(path, flags)

        with patch.object(settings.os, "open", side_effect=checked_open) as opened:
            self.assert_path_refused(pipe)
        opened.assert_called()
        self.assert_path_refused(self.path.parent)

    def test_directory_permissions_and_unrelated_files(self):
        settings.save_settings(SAVED, self.path)
        self.path.parent.chmod(0o755)
        with self.assertRaises(PermissionError):
            settings.load_settings(self.path)
        settings.save_settings(SAVED, self.path)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
        (self.path.parent / "unrelated").touch()
        self.path.parent.chmod(0o755)
        self.assert_path_refused(self.path)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o755)

    def test_symlinks_including_dangling_links_and_ancestors(self):
        settings.save_settings(SAVED, self.path)
        original = self.path.read_bytes()
        for dest in (self.path, self.root / "missing"):
            link = self.root / ("link-" + dest.name)
            link.symlink_to(dest)
            self.assert_path_refused(link)
            self.assertTrue(link.is_symlink())
        parent = self.root / "linked-dir"
        parent.symlink_to(self.path.parent, target_is_directory=True)
        self.assert_path_refused(parent / self.path.name)
        self.assert_path_refused(parent / "nested" / self.path.name)
        self.assertFalse((self.path.parent / "nested").exists())
        self.assertFalse((self.root / "missing").exists())
        self.assertEqual(self.path.read_bytes(), original)

    def test_atomic_replace_and_failures_leave_no_temporary_files(self):
        settings.save_settings(SAVED, self.path)
        original = self.path.read_bytes()

        def fail_replace(source, target):
            self.assertEqual(Path(source).parent, self.path.parent)
            self.assertEqual(target, self.path)
            self.assertEqual(stat.S_IMODE(Path(source).stat().st_mode), 0o600)
            self.assertEqual(json.loads(Path(source).read_text("utf-8")), DEFAULTS)
            sync.assert_called_once()
            raise OSError("simulated rename failure")

        with patch.object(settings.os, "fsync", wraps=os.fsync) as sync, \
                patch.object(settings.os, "replace", side_effect=fail_replace), \
                self.assertRaises(OSError):
            settings.save_settings({}, self.path)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        for operation in ("fchmod", "fsync"):
            with patch.object(settings.os, operation, side_effect=OSError), self.assertRaises(OSError):
                settings.update_settings({"default_harness": "agy"}, self.path)
            self.assertEqual(self.path.read_bytes(), original)
            self.assertEqual(list(self.path.parent.iterdir()), [self.path])


class EnvironmentTests(SettingsFileTestCase):
    def test_no_file_no_overrides_and_independent_results(self):
        with patch.object(settings, "DEFAULT_SETTINGS_PATH", self.path):
            result = settings.resolve_effective_settings(env={})
        self.assertEqual(result, {"schema": 1, "settings": DEFAULTS, "effective": DEFAULTS,
                                  "overrides": [], "path": str(self.path)})
        result["effective"]["forgejo_repos"].append("team/repo")
        self.assertEqual(result["settings"], DEFAULTS)
        self.assertFalse(self.path.parent.exists())

    def test_all_overrides_are_validated_sorted_and_never_saved(self):
        settings.save_settings(SAVED, self.path)
        original = self.path.read_bytes()
        env = {
            "ORBIT_FORGEJO_URL": "http://localhost/git/",
            "ORBIT_FORGEJO_REPOS": " x/one ,y/two, x/one ",
            "ORBIT_FORGEJO_PROVIDER": "forgejo",
            "ORBIT_FORGEJO_TOKEN_FILE": "/run/orbit/other.token",
            "ORBIT_MULLVAD_EXCLUDE": "no",
            "ORBIT_LAN_VIEWER_URL": "https://localhost/view/",
            "ORBIT_DEFAULT_HARNESS": "shell",
            "ORBIT_FORGEJO_TOKEN": "fictional",
        }
        fields = {
            "forgejo_url": "http://localhost/git",
            "forgejo_repos": ["x/one", "y/two"],
            "forgejo_provider": "forgejo",
            "forgejo_token_path": "/run/orbit/other.token",
            "use_mullvad_exclude": False,
            "lan_viewer_url": "https://localhost/view",
        }
        result = settings.resolve_effective_settings(str(self.path), env)
        self.assertEqual(result, {"schema": 1, "settings": SAVED, "effective": {**SAVED, **fields},
                                  "overrides": sorted(fields), "path": str(self.path)})
        self.assertEqual(self.path.read_bytes(), original)

    def test_process_environment_and_explicit_empty_mapping(self):
        settings.save_settings(SAVED, self.path)
        with patch.dict(os.environ, {"ORBIT_FORGEJO_REPOS": "", "ORBIT_FORGEJO_URL": "",
                                     "ORBIT_FORGEJO_PROVIDER": "gitea"}, clear=True):
            result = settings.resolve_effective_settings(self.path)
            self.assertEqual(result["effective"], dict(SAVED, forgejo_repos=[], forgejo_url=""))
            self.assertEqual(result["overrides"], ["forgejo_provider", "forgejo_repos", "forgejo_url"])
            self.assertEqual(settings.resolve_effective_settings(self.path, {})["effective"], SAVED)

    def test_boolean_spellings(self):
        for value in ("1", "true", "yes", "TRUE", " Yes ", "0", "false", "no", " NO "):
            with self.subTest(value=value):
                env = {"ORBIT_MULLVAD_EXCLUDE": value}
                result = settings.resolve_effective_settings(self.path, env)
                self.assertEqual(result["overrides"], ["use_mullvad_exclude"])
                self.assertIs(result["effective"]["use_mullvad_exclude"],
                              value.strip().lower() in ("1", "true", "yes"))
        self.assertFalse(self.path.exists())

    def test_invalid_overrides_raise_without_echo_or_file_changes(self):
        settings.save_settings(SAVED, self.path)
        original = self.path.read_bytes()
        with self.assertRaises(ValueError):
            settings.resolve_effective_settings(self.path, [])
        for key, values in (
            ("ORBIT_FORGEJO_URL", ("https://example.org", "http://localhost/token=fictional")),
            ("ORBIT_LAN_VIEWER_URL", ("https://fictional@localhost", "http://localhost?x=1")),
            ("ORBIT_FORGEJO_REPOS", ("missing-owner", "a/b,,c/d", ",".join(["a/b"] * 33))),
            ("ORBIT_FORGEJO_PROVIDER", ("", "fictional")),
            ("ORBIT_FORGEJO_TOKEN_FILE", ("relative", "/run/../bad", "/run/Bearer fictional")),
            ("ORBIT_MULLVAD_EXCLUDE", ("", "maybe", "2", 1, True, None)),
        ):
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError) as error:
                    settings.resolve_effective_settings(self.path, {key: value})
                self.assertNotIn("fictional", str(error.exception))
        self.assertEqual(self.path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
