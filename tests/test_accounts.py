import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import orbit
import orbit_status as status


def fixture():
    return {
        "email":"demo@example.org", "product":"antigravity", "plan_tier":"Plus",
        "agent_state":"idle", "conversation_id":"IGNORE_THIS_ID",
        "conversation_title":"IGNORE_THIS_TITLE", "workspace":{"project_dir":"IGNORE_THIS_FOLDER"},
        "transcript_path":"IGNORE_THIS_PATH", "quota":{
            "gemini-weekly":{"remaining_fraction":.8, "reset_time":"2029-01-01T00:00:00Z",
                             "extra":"IGNORE_THIS_FIELD"},
            "other":{"remaining_amount":32, "reset_in_seconds":100},
            "skip":{"remaining_fraction":.8, "disabled":True}
        }
    }


class TempTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.home = Path(d.name)
        self.file = self.home/".orbit-agy"/"accounts.sqlite3"

    def populate(self):
        with orbit.open_directory(self.file) as db:
            with db:
                db.execute("INSERT INTO accounts(label,email,kind) VALUES('Test','Demo@example.org','g')")


class Store(TempTest):
    def test_stale_quota_stays_visible_in_account_list(self):
        self.populate()
        p=Mock(group="Gemini")
        p.list.get_children.return_value=[]
        p.list.exists.return_value=False
        p.root.winfo_ismapped.return_value=False
        p.active_email.return_value=None
        now=int(time.time())
        report=fixture()
        report["quota"]["gemini-5h"]={"remaining_fraction":0}
        report["quota"]["gemini-weekly"]={"remaining_fraction":.8}
        with orbit.open_directory(self.file) as p.db, patch("orbit.time.time",return_value=now):
            orbit.AccountPanel.refresh(p)
            self.assertEqual(p.list.insert.call_args.kwargs["values"][3:5], ("-", "-"))
            status.record(p.db,report,now-3600)
            orbit.AccountPanel.refresh(p)
            row=p.list.insert.call_args.kwargs
            self.assertEqual(row["values"][3:5], ("0.0% (Stale)", "80.0% (Stale)"))
            self.assertEqual(row["tags"], ("soon",))

            report["quota"]["gemini-5h"]["remaining_fraction"]=.45
            status.record(p.db,report,now)
            p.list.exists.return_value=True
            orbit.AccountPanel.refresh(p)
            self.assertEqual(p.list.item.call_args.kwargs["values"][3], "45.0%")

    def test_migration_and_commit(self):
        self.file.parent.mkdir()
        db = sqlite3.connect(self.file)
        db.execute("CREATE TABLE accounts(id INTEGER PRIMARY KEY AUTOINCREMENT,label TEXT,"
                   " email TEXT COLLATE NOCASE,kind TEXT, UNIQUE(email,kind))")
        db.execute("INSERT INTO accounts VALUES(7,'Test','demo@example.org','e')")
        db.commit()
        db.close()
        with orbit.open_directory(self.file) as db:
            orbit.desk.commit(db, 7, ("2030-04-26", "Expires", "AI Pro", "Google One", 1902923940))
            row = db.execute("SELECT * FROM accounts").fetchone()
            self.assertEqual(row["id"],7)
            self.assertEqual(row["plan_end"],"2030-04-26")
            self.assertEqual(row["session_end"],1902923940)
            self.assertEqual(orbit.activity(row,0),"No report")

    def test_dates(self):
        import datetime
        now = orbit.desk.local_stamp(datetime.date(2030, 4, 26), 23, 59)
        self.assertEqual(orbit.plan_info("2030-04-26", now), ("Today", "soon"))
        self.assertEqual(orbit.plan_info("2030-04-26", now + 60)[1], "late")
        self.assertEqual(orbit.deadline(now, now)[1], "late")
        self.assertEqual(orbit.deadline(None, now)[1], "neutral")

    def test_helper_process(self):
        self.populate()
        cfg=orbit.status_config()["statusLine"]
        before=fixture()
        proc=subprocess.run(["/bin/sh","-c",cfg["command"]],env=dict(os.environ,HOME=str(self.home)),
                            text=True,input=json.dumps(before),capture_output=True,check=True)
        self.assertEqual(proc.stdout.strip(),"Orbit · Test | Wk 80.0%")
        self.assertNotIn(b'IGNORE_THIS',self.file.read_bytes())
        self.assertNotIn("IGNORE_THIS",proc.stdout+proc.stderr)
        with orbit.open_directory(self.file) as db:
            row=db.execute("SELECT * FROM accounts").fetchone()
            limits=orbit.buckets(row)
            self.assertEqual(limits[0],["gemini-weekly","80.0%",1861920000])
            self.assertEqual(limits[1],["other","32",row["last_seen"]+100])
            self.assertEqual(len(limits),2)
            self.assertEqual(row["tier"],"Plus")
            self.assertIsNone(row["session_end"])
            self.assertIsNone(row["plan_end"])

    def test_ambiguity(self):
        self.populate()
        with orbit.open_directory(self.file) as db:
            f=fixture()
            for change in [{"email":"new@example.org"},{"product":"unknown"},{"agent_state":"error"}]:
                status.record(db,dict(f,**change),700)
            with db:
                db.execute("INSERT INTO accounts(label,email,kind) VALUES('Duplicate','demo@example.org','s')")
            self.assertEqual(status.record(db,f,800),"Ambiguous email")
            self.assertEqual(db.execute("SELECT count(last_seen) FROM accounts").fetchone()[0],0)

    def test_throttle_staleness(self):
        self.populate()
        with orbit.open_directory(self.file) as db:
            for sec in (1000,1001,1059):
                status.record(db,fixture(),sec)
            self.assertEqual(db.total_changes,1)
            status.record(db,fixture(),1060)
            self.assertEqual(db.total_changes,2)
            row=db.execute("SELECT * FROM accounts").fetchone()
            self.assertTrue(orbit.activity(row,1060).startswith("Recent"))
            self.assertTrue(orbit.activity(row,1240).startswith("Seen"))
            self.assertEqual(orbit.activity(row,1059),"No report")

    def test_malformed_data(self):
        self.assertEqual(status.limits({"A":{"remaining_fraction":True},
                                        "B":{"reset_time":"bad","remaining_amount":float("nan")}},1),[])
        self.assertEqual(status.limits({"evil\x1b[91m":{"reset_in_seconds":1}},10),[])


@unittest.skipUnless(os.environ.get("DISPLAY"),"Requires X11 or XWayland")
class Panel(TempTest):
    def setUp(self):
        import tkinter as tk
        super().setUp()
        self.tk = tk
        self.root = tk.Tk()
        self.addCleanup(self.root.destroy)

    def test_edit(self):
        p=orbit.AccountPanel(self.tk,self.root,self.file)
        self.root.update()
        p.edit(None)
        self.root.update()
        from tkinter import ttk
        fields=[w for w in p.editor.winfo_children() if isinstance(w,ttk.Entry)]
        for w,value in zip(fields,["North","n@example.org"]):
            w.insert(0,value)
        p.editor.focus_force()
        p.editor.event_generate("<Return>")
        self.root.update()
        self.assertEqual(p.selected()["label"],"North")
        p.edit(p.selected())
        self.root.update()
        fields=[w for w in p.editor.winfo_children() if isinstance(w,ttk.Entry)]
        fields[0].delete(0,"end")
        fields[0].insert(0,"South")
        p.editor.focus_force()
        p.editor.event_generate("<Return>")
        self.root.update()
        self.assertEqual(p.selected()["label"],"South")
        self.assertIsNotNone(p.timer)
        self.root.withdraw()
        self.root.update()
        self.assertIsNone(p.timer)

    def test_snapshot_display_and_clear(self):
        self.populate()
        p=orbit.AccountPanel(self.tk,self.root,self.file)
        self.root.update()
        status.record(p.db,fixture(),int(time.time())-110)
        p.refresh()
        self.assertIn("Stale",p.detail.get("1.0","end"))
        p.clear_report()
        self.assertIsNone(p.selected()["last_seen"])
        self.assertIsNone(p.selected()["quota_json"])

    def test_dropdown(self):
        self.populate()
        with patch.object(orbit,"account_file",return_value=self.file):
            ui=orbit.Overlay(self.tk,self.root,Path("/bin/false"),self.home,0)
            self.root.update()
            ui.accounts_button.invoke()
            self.root.update()
            self.assertEqual(ui.picker.selected()["label"],"Test")
            ui.accounts_button.invoke()
            self.root.update()
            self.assertFalse(ui.picker.root.winfo_exists())
            if ui.job:
                ui.job.wait()
                self.root.after_cancel(ui.check)
                ui.poll()


@unittest.skipUnless(sys.platform.startswith("linux"),"Linux status gate")
class Gate(TempTest):
    def test_burst_and_parent_change(self):
        self.populate()
        env=dict(os.environ,HOME=str(self.home))
        cmd=["/bin/sh","-c",orbit.status_config()["statusLine"]["command"]]
        def send(data):
            return subprocess.run(cmd,env=env,input=json.dumps(data),text=True,
                                  capture_output=True,check=True).stdout.strip()
        first=send(fixture())
        self.assertEqual(first,"Orbit · Test | Wk 80.0%")
        stamp=self.file.parent/"status.tick"
        self.assertEqual(stamp.stat().st_mode & 0o777,0o600)
        self.assertEqual(send({}),first)
        stamp.write_text("0 1\n")
        self.assertEqual(send({}),"Orbit | No identity")
        self.assertNotIn("IGNORE_THIS",stamp.read_text())
