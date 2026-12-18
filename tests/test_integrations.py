"""Tests for rich statusLine text, usageIndicators, terminal title, and notification hooks."""
import datetime
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import orbit
import orbit_notify as notify
import orbit_status as status
import orbit_title as title


class Integrations(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.file = self.home / ".orbit-agy" / "accounts.sqlite3"
        ctx = orbit.open_directory(self.file)
        self.db = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        orbit.bulk(self.db, "work@example.org", "g")
        with self.db:
            self.db.execute("UPDATE accounts SET label='Work' WHERE id=1")

    def test_rich_status_line_and_seven_day_warning(self):
        now = orbit.desk.local_stamp(datetime.date(2030, 5, 1), 12, 0)
        payload = {
            "product": "antigravity",
            "email": "work@example.org",
            "quota": {
                "gemini-5h": {"remaining_fraction": 0.82, "reset_in_seconds": 4500},
                "gemini-weekly": {"remaining_fraction": 0.64},
            },
        }
        # > 7 days away: no plan warning in status line
        orbit.desk.commit(self.db, 1, ("2030-05-20", "Renews", "AI Pro", "Google One", None))
        line = status.format_status_line(self.db, payload, now)
        self.assertEqual(line, "Orbit · Work | 5h 82.0% (1h 15m) · Wk 64.0%")

        # Within 7 days (Promotion with nearer Renews): warning appears
        orbit.desk.commit(self.db, 1, ("2030-07-01", "Promotion", "AI Pro", "Google One", None, "2030-05-06"))
        line = status.format_status_line(self.db, payload, now)
        self.assertIn("Renews 06 May (5d left)", line)

        # Overdue expiry
        orbit.desk.commit(self.db, 1, ("2030-04-28", "Expires", "AI Pro", "Google One", None))
        line = status.format_status_line(self.db, payload, now)
        self.assertIn("Past end", line)

    def test_terminal_title_helper(self):
        with patch.dict(os.environ, {"HOME": str(self.home)}):
            self.assertEqual(
                title.format_title({
                    "email": "work@example.org",
                    "agent_state": "idle",
                    "workspace": {"project_dir": "/home/user/orbit"},
                }),
                "[Work] · idle · orbit",
            )
            self.assertEqual(
                title.format_title({"email": "other@example.org", "cwd": "/tmp/demo"}),
                "[other] · demo",
            )
            self.assertEqual(title.format_title(None), "agy")

    def test_notify_hook_summary_and_dispatch(self):
        with patch.dict(os.environ, {"HOME": str(self.home)}):
            t, b = notify.summary({
                "email": "work@example.org",
                "hook_event_name": "Stop",
                "cwd": "/tmp/orbit",
            })
            self.assertEqual(t, "Antigravity · Work")
            self.assertEqual(b, "Turn finished in orbit")
            with patch("shutil.which", return_value="/usr/bin/notify-send"),                     patch("subprocess.run") as run:
                self.assertTrue(notify.notify({"email": "work@example.org", "cwd": "/tmp/orbit"}))
                run.assert_called_once()
            with patch("shutil.which", return_value=None):
                self.assertFalse(notify.notify({}))

    def test_settings_and_hook_config_roundtrip(self):
        settings = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        orbit.configure_indicators(settings, True)
        self.assertEqual(json.loads(settings.read_text())["usageIndicators"], orbit.USAGE_INDICATORS)
        orbit.configure_title(settings, True)
        self.assertEqual(json.loads(settings.read_text())["title"], orbit.title_config()["title"])
        orbit.configure_title(settings, False)
        self.assertNotIn("title", json.loads(settings.read_text()))
        orbit.configure_indicators(settings, False)
        self.assertEqual(json.loads(settings.read_text()), {})

        hooks = self.home / ".gemini" / "config" / "hooks.json"
        hooks.parent.mkdir(parents=True, exist_ok=True)
        hooks.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "other"}]}]}}))
        orbit.configure_hook(hooks, True)
        stops = json.loads(hooks.read_text())["hooks"]["Stop"]
        self.assertEqual(len(stops), 2)
        orbit.configure_hook(hooks, False)
        stops = json.loads(hooks.read_text())["hooks"]["Stop"]
        self.assertEqual(stops, [{"hooks": [{"type": "command", "command": "other"}]}])
