"""Offline remote profile storage, validation and SSH preview tests."""
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
from types import MappingProxyType
import unittest
from unittest.mock import patch

from orbit_lib import orbit_remotes as remotes


BOOKMARK = {"name": "dev", "url": "http://127.0.0.1:4781"}
TUNNEL = dict(BOOKMARK, ssh_host="user@192.168.1.20", local_port=4781)


class ProfileTests(unittest.TestCase):
    def test_isolated_entry_point(self):
        subprocess.run([sys.executable, "-I", "-B", remotes.__file__], check=True,
                       stdin=subprocess.DEVNULL, timeout=10)

    def test_defaults_and_normalized_url(self):
        self.assertEqual(remotes.DEFAULT_REMOTES_PATH, Path.home() / ".orbit-agy/remotes.json")
        source = dict(BOOKMARK, url=BOOKMARK["url"] + "/")
        self.assertEqual(remotes.validate_profile(MappingProxyType(source)), {
            **BOOKMARK, "ssh_host": None, "remote_port": 4780, "local_port": None,
            "use_mullvad_exclude": False, "notes": "",
        })
        self.assertTrue(source["url"].endswith("/"))
        for url in ("http://localhost", "https://[::1]:4780", "http://192.168.1.20:4780",
                    "https://172.16.0.1", "https://10.255.255.254/site"):
            with self.subTest(url=url):
                self.assertEqual(remotes.validate_profile(dict(BOOKMARK, url=url))["url"], url)

    def test_rejects_invalid_shape_names_and_urls(self):
        for value in (None, [], "dev", {}, {"name": "dev"}, {"url": BOOKMARK["url"]}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                remotes.validate_profile(value)
        for name in ("", None, 4, "-dev", "_dev", "a/b", "a b", "a\n", "é", "x" * 65):
            with self.subTest(name=name), self.assertRaises(ValueError):
                remotes.validate_profile(dict(BOOKMARK, name=name))
        for url in (None, 12, "ssh://localhost", "http://remote.example", "http://8.8.8.8",
                    "http://172.32.0.1", "http://127.0.0.1:65536", "http://localhost?x=1",
                    "http://localhost/#fragment", "http://user:fictional@localhost"):
            with self.subTest(url=url), self.assertRaises(ValueError) as caught:
                remotes.validate_profile(dict(BOOKMARK, url=url))
            self.assertNotIn("fictional", str(caught.exception))

    def test_secret_fields_are_never_echoed_or_accepted(self):
        for key in ("Token", "PASSWORD", "Secret", "private_key", "Authorization", "COOKIE",
                    "mNEMONIC", "Seed", "api_token", "privateKey", "ssh_bin", "extra"):
            with self.subTest(key=key), self.assertRaises(ValueError) as caught:
                remotes.validate_profile({**TUNNEL, key: "fictional"})
            self.assertNotIn("fictional", str(caught.exception))
        for fields in ({"notes": {"token": "fictional"}}, {"notes": "api_Token=fictional"},
                       {"notes": "0x" + "a1" * 32}, {"url": "http://localhost/" + "b2" * 32},
                       {"notes": "Bearer fictional"}, {"url": "http://localhost/secret=fictional"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError) as caught:
                remotes.validate_profile({**TUNNEL, **fields})
            self.assertNotIn("fictional", str(caught.exception))

    def test_ports_booleans_and_notes(self):
        row = dict(TUNNEL, name="9._-" * 16, local_port=1, remote_port=65535,
                   use_mullvad_exclude=True, notes="é" * 400)
        self.assertEqual(remotes.validate_profile(row), row)
        for field in ("local_port", "remote_port"):
            for value in (0, -1, 65536, True, False, 1.0, "4780"):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    remotes.validate_profile({**row, field: value})
        with self.assertRaises(ValueError):
            remotes.validate_profile(dict(row, remote_port=None))
        for value in (0, 1, None, "true"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                remotes.validate_profile(dict(row, use_mullvad_exclude=value))
        for value in (None, 1, "a" * 401, "a\n", "\0", "a\tb", "\x7f", "\u202e"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                remotes.validate_profile(dict(row, notes=value))

    def test_ssh_destinations(self):
        for host in ("dev", "dev-1.local", "192.168.1.20", "user.name@dev_box", "_ops@::1"):
            with self.subTest(host=host):
                row = remotes.validate_profile(dict(TUNNEL, ssh_host=host))
                self.assertEqual(row["ssh_host"], host)
        for host in ("", 1, "-F", "u@-dev", "-o@dev", "a@@dev", "@dev", "u@", "dev:22",
                     "a:22", "dev\n", "d\x00ev", "dev\x7f", "dev -L", "u@d\tev", "a/host",
                     "a;id", "a|b", "a&&b", "a$(id)", "a`id`", "a*", "a'"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                remotes.validate_profile(dict(TUNNEL, ssh_host=host))


class StorageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "config" / "remotes.json"

    def test_missing_private_file_round_trip_and_default_path(self):
        with patch.object(remotes, "DEFAULT_REMOTES_PATH", self.path):
            self.assertEqual(remotes.load_profiles(), [])
            self.assertFalse(self.path.parent.exists())
            profile = dict(TUNNEL, notes="Portable – dev")
            self.assertEqual(remotes.save_profiles((profile,)), self.path)
            self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
            expected = [remotes.validate_profile(profile)]
            self.assertEqual(remotes.load_profiles(str(self.path)), expected)
            self.assertEqual(json.loads(self.path.read_text("utf-8")), expected)
            self.path.parent.chmod(0o755)
            remotes.save_profiles([])
            self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
            self.assertEqual(remotes.load_profiles(), [])

    def test_rejects_unsafe_modes_and_nonregular_files(self):
        remotes.save_profiles([BOOKMARK], self.path)
        for mode in (0o640, 0o604, 0o601, 0o660):
            self.path.chmod(mode)
            with self.subTest(mode=mode), self.assertRaises(PermissionError):
                remotes.load_profiles(self.path)
        self.path.chmod(0o400)
        self.assertEqual(remotes.load_profiles(self.path), [remotes.validate_profile(BOOKMARK)])
        fifo = self.root / "pipe"
        os.mkfifo(fifo, 0o600)
        for path in (fifo, self.root):
            with self.subTest(path=path), self.assertRaises(PermissionError):
                remotes.load_profiles(path)
            with self.assertRaises(PermissionError):
                remotes.save_profiles([], path)

    def test_refuses_symlinks_including_dangling_links(self):
        remotes.save_profiles([BOOKMARK], self.path)
        original = self.path.read_bytes()
        for target in (self.path, self.root / "missing"):
            link = self.root / ("link-" + target.name)
            link.symlink_to(target)
            with self.assertRaises(PermissionError):
                remotes.load_profiles(link)
            with self.assertRaises(PermissionError):
                remotes.save_profiles([], link)
            self.assertTrue(link.is_symlink())
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse((self.root / "missing").exists())

    def test_refuses_symlinked_parent_without_touching_target_directory(self):
        remotes.save_profiles([BOOKMARK], self.path)
        self.path.parent.chmod(0o755)
        link = self.root / "linked-dir"
        link.symlink_to(self.path.parent, target_is_directory=True)
        with self.assertRaises(PermissionError):
            remotes.load_profiles(link / self.path.name)
        with self.assertRaises(PermissionError):
            remotes.save_profiles([], link / self.path.name)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o755)
        self.assertEqual(remotes.load_profiles(self.path), [remotes.validate_profile(BOOKMARK)])

    def test_invalid_input_does_not_replace_previous_file(self):
        remotes.save_profiles([BOOKMARK], self.path)
        original = self.path.read_bytes()
        for rows in (None, {}, "", [1], [BOOKMARK, TUNNEL], [dict(TUNNEL, token="fictional")]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                remotes.save_profiles(rows, self.path)
            self.assertEqual(self.path.read_bytes(), original)

    def test_load_revalidates_entire_file(self):
        remotes.save_profiles([], self.path)
        for raw in (b"{", b"\xff", b"{}", b"null", b"[{}]", json.dumps([BOOKMARK, TUNNEL]).encode(),
                    json.dumps([dict(BOOKMARK, local_port=True)]).encode(),
                    json.dumps([dict(BOOKMARK, sessionToken="fictional")]).encode()):
            self.path.write_bytes(raw)
            with self.subTest(raw=raw), self.assertRaises(ValueError) as caught:
                remotes.load_profiles(self.path)
            self.assertNotIn("fictional", str(caught.exception))

    def test_failed_atomic_replace_leaves_original_and_no_temp_files(self):
        remotes.save_profiles([BOOKMARK], self.path)
        original = self.path.read_bytes()

        def fail(source, destination):
            self.assertEqual(Path(source).parent, self.path.parent)
            self.assertEqual(Path(destination), self.path)
            self.assertEqual(stat.S_IMODE(Path(source).stat().st_mode), 0o600)
            raise OSError("simulated failure")

        with patch.object(remotes.os, "replace", side_effect=fail), self.assertRaises(OSError):
            remotes.save_profiles([TUNNEL], self.path)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_upsert_resolve_and_delete(self):
        for lookup in (remotes.resolve_profile, remotes.delete_profile):
            with self.assertRaises(LookupError):
                lookup("missing", self.path)
            self.assertFalse(self.path.exists())
        dev = remotes.validate_profile(BOOKMARK)
        second = dict(dev, name="second")
        self.assertEqual(remotes.upsert_profile(BOOKMARK, str(self.path)), [dev])
        self.assertEqual(remotes.upsert_profile(second, self.path), [dev, second])
        updated = remotes.validate_profile(TUNNEL)
        self.assertEqual(remotes.upsert_profile(TUNNEL, self.path), [updated, second])
        self.assertEqual(remotes.resolve_profile("dev", self.path), updated)
        self.assertEqual(remotes.delete_profile("dev", self.path), [second])
        with self.assertRaises(LookupError):
            remotes.delete_profile("dev", self.path)
        self.assertEqual(remotes.load_profiles(self.path), [second])
        self.assertEqual(remotes.delete_profile("second", self.path), [])
        self.assertEqual(remotes.load_profiles(self.path), [])


class TunnelTests(unittest.TestCase):
    def test_loopback_forward_and_optional_wrapper(self):
        expected = ["/bin/ssh", "-N", "-o", "ExitOnForwardFailure=yes", "-L",
                    "127.0.0.1:4781:127.0.0.1:4780", "--", "user@192.168.1.20"]
        bins = {"ssh_bin": "/bin/ssh", "mullvad_bin": "/bin/mullvad-exclude"}
        excluded = dict(TUNNEL, use_mullvad_exclude=True)
        with patch.object(remotes.shutil, "which") as which:
            self.assertEqual(remotes.build_ssh_tunnel_argv(TUNNEL, **bins), expected)
            self.assertEqual(remotes.build_ssh_tunnel_argv(excluded, **bins),
                             [bins["mullvad_bin"], *expected])
            which.assert_not_called()
            which.return_value = None
            self.assertEqual(remotes.build_ssh_tunnel_argv(excluded, ssh_bin="/bin/ssh"), expected)
            which.assert_called_once_with("mullvad-exclude")

    def test_format_uses_shell_quoting_without_launching_anything(self):
        profile = dict(TUNNEL, remote_port=5000, use_mullvad_exclude=True)
        bins = {"ssh": "/opt/My SSH/ssh", "mullvad-exclude": "/bin/mullvad-exclude"}
        with patch.object(remotes.shutil, "which", side_effect=bins.get), \
                patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected launch")):
            command = remotes.format_ssh_tunnel_command(profile)
            self.assertEqual(command, shlex.join(remotes.build_ssh_tunnel_argv(profile)))
        self.assertEqual(shlex.split(command), [
            "/bin/mullvad-exclude", "/opt/My SSH/ssh", "-N", "-o", "ExitOnForwardFailure=yes",
            "-L", "127.0.0.1:4781:127.0.0.1:5000", "--", "user@192.168.1.20",
        ])

    def test_tunnel_requires_both_fields_and_revalidates(self):
        for profile in (BOOKMARK, dict(TUNNEL, ssh_host=None), dict(TUNNEL, local_port=None),
                        dict(TUNNEL, ssh_host="-F"), dict(TUNNEL, remote_port="4780")):
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                remotes.build_ssh_tunnel_argv(profile)
        for binary in ("", "-o", "ssh\0", "ssh\n", 1):
            with self.subTest(binary=binary), self.assertRaises(ValueError):
                remotes.build_ssh_tunnel_argv(TUNNEL, ssh_bin=binary)


if __name__ == "__main__":
    unittest.main()
