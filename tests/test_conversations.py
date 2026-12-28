"""Tests for opt-in conversation headers, resume launcher, Chrome matching and skip-login."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import orbit
from orbit_lib import orbit_chrome as chrome
from orbit_lib import orbit_launch as launcher
import orbit_status as status


class Store(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / ".orbit-agy" / "accounts.sqlite3"
        ctx = orbit.open_directory(self.file)
        self.db = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        orbit.bulk(self.db, "atlas@example.org bluebird@example.org", "g")

    def payload(self, cid="conv-1", title="Refactor parser", folder="/tmp/project", **extra):
        data = {
            "product": "antigravity",
            "email": "atlas@example.org",
            "conversation_id": cid,
            "conversation_title": title,
            "workspace": {"project_dir": folder},
            "transcript_path": "/secret/DO_NOT_STORE/transcript.jsonl",
        }
        data.update(extra)
        return data

    def test_duplicate_cached_conversations_use_confirmed_account(self):
        with self.db:
            self.db.executemany("INSERT INTO accounts(id,label,email,kind) VALUES(?,?,?,?)", [
                (101,"Alpha","a@example.org","g"), (102,"Beta","b@example.org","g"),
            ])
        status.save_conversation(self.db,101,("same-id","Shared title","/tmp/a"),30)
        status.save_conversation(self.db,102,("same-id","Shared title","/tmp/b"),20)
        status.save_conversation(self.db,102,("distinct-id","Shared title","/tmp/b"),10)
        panel = Mock(db=self.db, cli_email="b@example.org")
        rows = orbit.AccountPanel.account_conversations(panel)
        groups = list(orbit.conversation_groups(rows))
        self.assertEqual([r["conversation_id"] for r in groups], ["same-id","distinct-id"])
        self.assertEqual([r["account"] for r in groups[0]["copies"]], [101,102])
        self.assertEqual(len(list(orbit.conversation_groups(rows,"a@example.org"))),1)

        orbit.AccountPanel.resume_cached_conversation(panel,"same-id")
        panel.resume_conversation.assert_called_once_with("same-id","/tmp/b","Shared title","b@example.org")
        panel.resume_conversation.reset_mock()
        for unknown in (None,"c@example.org"):
            panel.cli_email = unknown
            orbit.AccountPanel.resume_cached_conversation(panel,"same-id")
        panel.resume_conversation.assert_not_called()
        self.assertEqual(len(orbit.AccountPanel.account_conversations(panel)),3)

    def test_off_by_default(self):
        self.assertEqual(status.record(self.db, self.payload(), 1000), "Linked")
        self.assertEqual(self.db.execute("SELECT count(*) FROM conversations").fetchone()[0], 0)
        self.assertNotIn(b"Refactor parser", self.file.read_bytes())

    def test_opt_in_upsert_prune_and_cascade(self):
        orbit.prefer(self.db, "save_conversations", "yes")
        # Invalid IDs and relative paths are rejected/stripped; transcript_path never stored.
        status.record(self.db, self.payload(cid="--evil"), 100)
        status.record(self.db, self.payload(cid="bad id"), 101)
        self.assertEqual(self.db.execute("SELECT count(*) FROM conversations").fetchone()[0], 0)

        status.record(self.db, self.payload(cid="c0", title="Keep me", folder="relative/path"), 102)
        row = self.db.execute("SELECT * FROM conversations WHERE conversation_id='c0'").fetchone()
        self.assertEqual(row["title"], "Keep me")
        self.assertIsNone(row["project_dir"])
        # Empty follow-up title preserves prior title; absolute cwd populates project_dir.
        status.record(self.db, self.payload(cid="c0", title="", workspace={}, cwd="/tmp/work"), 105)
        row = self.db.execute("SELECT * FROM conversations WHERE conversation_id='c0'").fetchone()
        self.assertEqual(row["title"], "Keep me")
        self.assertEqual(row["project_dir"], "/tmp/work")
        self.assertNotIn(b"DO_NOT_STORE", self.file.read_bytes())

        # Prune beyond MAX_CONVERSATIONS (8) per account.
        for i in range(1, 12):
            status.record(self.db, self.payload(cid=f"c{i}", title=f"Thread {i}"), 200 + i)
        rows = self.db.execute(
            "SELECT conversation_id FROM conversations WHERE account=1 ORDER BY updated_at DESC"
        ).fetchall()
        self.assertEqual(len(rows), status.MAX_CONVERSATIONS)
        self.assertEqual(rows[0][0], "c11")
        self.assertNotIn("c0", [r[0] for r in rows])

        # Removing the account cascades and deletes its conversation headers.
        with self.db:
            self.db.execute("DELETE FROM accounts WHERE id=1")
        self.assertEqual(self.db.execute("SELECT count(*) FROM conversations").fetchone()[0], 0)


class ResumeLauncher(unittest.TestCase):
    def test_resume_command_validation(self):
        with patch("shutil.which", side_effect=lambda name: "/usr/bin/xterm" if name == "xterm" else None):
            self.assertEqual(
                launcher.resume_command("/bin/true", "ec33ebf9-0cba-4100"),
                ["/usr/bin/xterm", "-e", "/bin/true", "--resume", "ec33ebf9-0cba-4100"],
            )
        for bad in ("", "-flag", "--resume", "has space", "../up"):
            with self.assertRaises(ValueError):
                launcher.resume_command("/bin/true", bad)

    def test_launch_respects_cwd_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp) / "workspace"
            workdir.mkdir()
            out = Path(tmp) / "cwd.txt"
            app = Path(tmp) / "record_cwd.py"
            app.write_text(
                f"#!{sys.executable}\nimport os, sys\nopen(sys.argv[1], 'w').write(os.getcwd())\n"
            )
            app.chmod(0o700)
            launcher.launch([str(app), str(out)], cwd=str(workdir))
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline and not (out.exists() and out.stat().st_size):
                time.sleep(0.02)
            self.assertEqual(Path(out.read_text()).resolve(), workdir.resolve())

            out.unlink()
            launcher.launch([str(app), str(out)], cwd=str(Path(tmp) / "missing"))
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline and not (out.exists() and out.stat().st_size):
                time.sleep(0.02)
            self.assertEqual(Path(out.read_text()).resolve(), Path.home().resolve())


class LoginAndChromeUX(unittest.TestCase):
    def test_chrome_emails_and_match_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "google-chrome"
            for name in ("Default", "Profile 1", "Profile 2"):
                (root / name).mkdir(parents=True)
            (root / "Local State").write_text(json.dumps({
                "profile": {
                    "info_cache": {
                        "Default": {"name": "Personal", "user_name": "Atlas@example.org"},
                        "Profile 1": {"name": "Dup A", "user_name": "dup@example.org"},
                        "Profile 2": {"name": "Dup B", "user_name": "DUP@example.org"},
                    }
                }
            }))
            with patch.dict(os.environ, XDG_CONFIG_HOME=tmp):
                self.assertEqual(chrome.emails(["Default", "Profile 1"]), {
                    "Default": "atlas@example.org",
                    "Profile 1": "dup@example.org",
                })
                self.assertEqual(chrome.match_profile("atlas@example.org"), "Default")
                self.assertIsNone(chrome.match_profile("dup@example.org"))
                self.assertIsNone(chrome.match_profile("missing@example.org"))

    def test_panel_switch_skips_when_already_signed_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "calls.log"
            fake = Path(tmp) / "agy"
            fake.write_text(
                "#!/bin/sh\n"
                f'echo "$*" >> "{log}"\n'
                'if [ "$1" = login ] && [ "$2" = --status ]; then\n'
                '  echo "Signed in as atlas@example.org (Google OAuth)."\n'
                "  exit 0\n"
                "fi\n"
                "exit 99\n"
            )
            fake.chmod(0o700)
            identity = {"manage": False, "target": "Atlas@example.org"}
            msg = orbit.panel_switch(str(fake), identity=identity)
            self.assertEqual(msg, orbit.ALREADY_SIGNED_IN)
            self.assertEqual(identity["email"], "atlas@example.org")
            self.assertEqual(log.read_text().splitlines(), ["login --status"])


@unittest.skipUnless(os.environ.get("DISPLAY"), "Needs X")
class SelectorUI(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        self.tk = tk
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = tk.Tk()
        self.p = orbit.AccountPanel(tk, self.root, self.tmp / "accounts.sqlite3")
        self.addCleanup(self.p.close)
        orbit.bulk(self.p.db, "atlas@example.org bluebird@example.org", "g")
        orbit.prefer(self.p.db, "save_conversations", "yes")
        now = int(time.time())
        status.save_conversation(self.p.db, 1, ("conv-alpha", "Refactor parser", str(self.tmp)), now - 60)
        status.save_conversation(self.p.db, 1, ("conv-beta", "Audit auth", "/tmp"), now - 300)
        status.save_conversation(self.p.db, 2, ("conv-gamma", "Deploy script", "/tmp"), now - 120)
        self.p.refresh(1)
        self.root.update()

    def test_inline_resume_and_detached_selector(self):
        p = self.p
        self.assertEqual(len(p.conv_options), 2)
        self.assertIn("Refactor parser", p.conv_box.get())
        p.agy = "/bin/true"
        p.resume_path = os.path.realpath("/bin/true")
        with patch.object(orbit.launcher, "resume_command", return_value=["/bin/term", "-e", "/bin/true", "--resume", "conv-alpha"]) as cmd, \
                patch.object(orbit.launcher, "launch") as run_launch:
            p.resume_button.invoke()
            cmd.assert_called_once_with(os.path.realpath("/bin/true"), "conv-alpha")
            run_launch.assert_called_once_with(["/bin/term", "-e", "/bin/true", "--resume", "conv-alpha"], cwd=str(self.tmp))

        p.detach_button.invoke()
        self.root.update()
        sel = p.conv_window
        self.assertIsNotNone(sel)
        self.assertEqual(len(sel.items), 2)
        sel.query.set("auth")
        self.root.update()
        self.assertEqual(len(sel.items), 1)
        sel.query.set("")
        sel.scope_box.current(1)
        sel.refresh()
        self.root.update()
        self.assertEqual(len(sel.items), 3)
        sel.copy_btn.invoke()
        self.assertIn(self.root.clipboard_get(), ("conv-alpha", "conv-beta", "conv-gamma"))
        p.refresh(2)
        sel.scope_box.current(0)
        sel.refresh()
        self.assertEqual(len(sel.items), 1)
        sel.clear_btn.invoke()
        self.root.update()
        self.assertEqual(len(sel.items), 0)
        self.assertEqual(len(p.conv_options), 0)

    def test_active_badge_and_chrome_match(self):
        p = self.p
        p.cli_email = "atlas@example.org"
        p.refresh(1)
        self.root.update()
        self.assertTrue(p.list.set("1", "Account").startswith("● "))
        self.assertIn("Active in agy", p.title["text"])

        chrome_root = self.tmp / "google-chrome"
        (chrome_root / "Profile 3").mkdir(parents=True)
        (chrome_root / "Local State").write_text(json.dumps({
            "profile": {"info_cache": {"Profile 3": {"name": "Work", "user_name": "atlas@example.org"}}}
        }))
        with patch.dict(os.environ, XDG_CONFIG_HOME=str(self.tmp)):
            p.match_chrome_profiles()
        self.root.update()
        self.assertEqual(p.rows["1"]["chrome_profile"], "Profile 3")
        self.assertIsNone(p.rows["2"]["chrome_profile"])
        self.assertIn("Work  (Profile 3)", p.facts.get("1.0", "end"))

    def test_resume_warns_on_account_mismatch(self):
        p = self.p
        p.agy = "/bin/true"
        p.resume_path = os.path.realpath("/bin/true")
        p.cli_email = "atlas@example.org"
        p.refresh(2)
        self.root.update()
        with patch("tkinter.messagebox.askyesno", return_value=False) as ask, \
                patch.object(orbit.launcher, "launch") as run_launch:
            p.resume_button.invoke()
            ask.assert_called_once()
            run_launch.assert_not_called()
            self.assertIn("Resume canceled", p.note["text"])
        with patch("tkinter.messagebox.askyesno", return_value=True) as ask, \
                patch.object(orbit.launcher, "resume_command", return_value=["/bin/term", "-e", "/bin/true", "--resume", "conv-gamma"]), \
                patch.object(orbit.launcher, "launch") as run_launch:
            p.resume_button.invoke()
            ask.assert_called_once()
            run_launch.assert_called_once()
