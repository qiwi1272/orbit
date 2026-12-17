import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import orbit


class Interfaces(unittest.TestCase):
    def test_commands(self):
        self.assertEqual(orbit.COMMANDS, {
            "status": ("login", "--status"), "login": ("login",),
            "logout": ("logout",), "quota": ("usage",),
        })

    def test_directory_and_config_without_client(self):
        with tempfile.TemporaryDirectory() as home, patch.dict("os.environ", {"HOME": home}), \
                patch("orbit.subprocess.Popen", side_effect=AssertionError("unexpected child")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            with patch("sys.argv", ["orbit.py", "--status-config"]):
                orbit.main()
            self.assertTrue(json.loads(out.getvalue())["statusLine"]["stack_with_default"])
            self.assertEqual(list(Path(home).iterdir()), [])
            with orbit.open_directory(orbit.account_file()):
                pass
            self.assertTrue(orbit.account_file().is_file())
            self.assertFalse((Path(home)/".gemini").exists())

    def test_local_panel_does_not_resolve_cli(self):
        with patch("sys.argv", ["orbit.py"]), patch("orbit.overlay") as show, \
                patch("orbit.shutil.which", side_effect=AssertionError("unexpected CLI lookup")):
            orbit.main()
            show.assert_called_once_with(None, None)
