"""Fictional agy usage and status reports. Tests never invoke a real provider."""
import datetime
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import orbit
import orbit_status as feed
from orbit import desk

EMAIL = "a@example.org"
PLAN = ("2030-05-10", "Renews", "AI Pro", "Google One", 2000000000)


def usage():
    groups = [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0,
             "reset_in_seconds": 1200},
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": .583,
             "reset_time": "2030-01-01T00:00:00Z", "reset_in_seconds": 42},
            {"id": "hidden", "disabled": True, "remaining_fraction": .6},
        ]},
        {"name": "Third party", "buckets": [
            {"id": "3p-5h", "remaining_fraction": .9},
            {"id": "new-family", "window": "weekly", "remaining_amount": 1210},
            {"id": "daily", "reset_in_seconds": 86000},
        ]},
    ]
    return dict(status="SUCCESS", response="DO_NOT_STORE", usage=dict(total_tokens=9988),
                command=dict(name="usage", data=dict(groups=groups)))


def status(**changes):
    return dict(product="antigravity", email=EMAIL, **changes)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.file = self.home / ".orbit-agy" / "accounts.sqlite3"

    def connect(self):
        ctx = orbit.open_directory(self.file)
        db = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        return db


class Readings(Base):
    def test_cli_limits(self):
        identity, rows = feed.usage_report(usage(), 800)
        self.assertIsNone(identity)
        self.assertEqual(rows[0], ["gemini-5h", "0.0%", 2000])
        self.assertEqual(rows[1], ["gemini-weekly", "58.3%", 1893456000])
        self.assertEqual(len(rows), 5)
        groups = desk.by_group(rows)
        self.assertEqual(groups["Gemini"]["5-hour"], ("0.0%", 2000))
        self.assertEqual(groups["Claude / GPT"]["5-hour"], ("90.0%", None))
        self.assertEqual(groups["new-family"]["Weekly"], ("1,210", None))
        self.assertNotIn("daily", groups)
        self.assertEqual(rows[-1], ["daily", "", 86800])

    def test_no_guesses(self):
        bad = usage()
        bad["email"] = EMAIL
        bad["command"]["data"]["email"] = "b@example.org"
        for report in [None, {}, bad, dict(usage(),status="ERROR"),
                       dict(usage(),command={"name": "other"}), dict(usage(),command=None),
                       dict(status="SUCCESS",command=dict(name="usage",data=dict(groups=[]))),
                       dict(status="SUCCESS",response="Gemini 84%",usage={"total_tokens":12})]:
            with self.assertRaises(ValueError):
                feed.usage_report(report, 1200)

    def test_expired_and_stale(self):
        self.assertEqual(desk.display(("0%", 800), 1, 200), "0%  /  10m")
        self.assertEqual(desk.display(("0%", 800), 1, 800), "Check again")
        self.assertEqual(desk.display(("28%", None), 1, 3601), "Stale")
        self.assertEqual(desk.display(("28%", None), 10, 1), "Stale")
        self.assertEqual(desk.display(None, None, 900), "-")
        self.assertNotIn("100%", desk.quota_line("x","100%",400,20,410))
        self.assertIn("Stale 28%", desk.quota_line("x","28%",None,1,3601))

    def test_account_list_keeps_last_stale_amount(self):
        def cell(reading, captured, now):
            return desk.display(reading, captured, now, keep_stale_amount=True)

        self.assertEqual(cell(("0.0%", None), 1, 3601), "0.0% (Stale)")
        self.assertEqual(cell(("28%", 800), 1, 800), "28% (Stale)")
        self.assertEqual(cell(("51%", 4201), 1, 3601), "51% (Stale)  /  10m")
        self.assertEqual(cell(("67%", None), 3600, 3601), "67%")
        self.assertEqual(cell(None, None, 3601), "-")
        self.assertEqual(cell(("", None), 1, 3601), "Stale")
        self.assertEqual(cell(("", 800), 1, 800), "Check again")

    def test_migrate_05(self):
        self.file.parent.mkdir()
        db = sqlite3.connect(self.file)
        db.execute("CREATE TABLE accounts(id INTEGER PRIMARY KEY, label TEXT, email TEXT, kind TEXT,"
                   "plan_end TEXT, session_end INTEGER, manual_reset INTEGER, last_seen INTEGER,"
                   "tier TEXT, quota_json TEXT, UNIQUE(email,kind))")
        db.execute("INSERT INTO accounts VALUES(7,'A',?,'g','2031-05-06',900,800,700,'Plus',?)",
                   (EMAIL, json.dumps([["test-weekly","4%",1000]])))
        db.commit()
        db.close()
        db = self.connect()
        row = db.execute("SELECT * FROM accounts").fetchone()
        self.assertEqual(row["quota_at"],700)
        self.assertEqual(row["manual_reset"],800)
        self.assertEqual(row["plan_end"],"2031-05-06")
        self.assertEqual(orbit.buckets(row), [["test-weekly","4%",1000]])
        desk.commit(db,7,PLAN)
        self.assertEqual(self.connect().execute("SELECT quota_at FROM accounts").fetchone()[0],700)

    def test_plan_edits_and_status_are_independent(self):
        db = self.connect()
        orbit.bulk(db,EMAIL,"g")
        feed.record(db,status(plan_tier="Pro"),100)
        feed.record(db,status(quota={"gemini-weekly":dict(remaining_fraction=.7)}),101)
        feed.record(db,status(),180)
        desk.commit(db,1,PLAN)
        row = db.execute("SELECT * FROM accounts").fetchone()
        self.assertEqual((row["tier"],row["last_seen"],row["quota_at"]),("Pro",180,101))
        self.assertEqual(orbit.buckets(row)[0][1],"70.0%")
        self.assertEqual(row["quota_source"],"agy status line")
        self.assertEqual(desk.plan_label(row,2000000000),"Review renewal")
        feed.record(db,status(quota={"3p-5h":dict(remaining_fraction=0)}),181)
        row = db.execute("SELECT * FROM accounts").fetchone()
        self.assertEqual(row["quota_at"],181)
        self.assertEqual(row["session_end"],PLAN[-1])
        self.assertEqual(row["event"],"Renews")
        with self.assertRaises(ValueError):
            desk.commit(db,1,("2030-02-29",*PLAN[1:]))
        with self.assertRaises(ValueError):
            desk.commit(db,999,PLAN)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux shell gate")
    def test_first_heartbeat_does_not_suppress_quota(self):
        db = self.connect()
        orbit.bulk(db,EMAIL,"g")
        cmd=["/bin/sh","-c",orbit.status_config()["statusLine"]["command"]]
        def send(payload):
            proc=subprocess.run(cmd,input=json.dumps(payload),env=dict(os.environ,HOME=str(self.home)),
                                capture_output=True,check=True,text=True)
            self.assertIn("Orbit · ",proc.stdout)
        send(status())
        tick=self.file.parent/"status.tick"
        self.assertFalse(tick.exists())
        send(status(quota={"gemini-5h":dict(remaining_fraction=.9)}))
        self.assertTrue(tick.exists())
        self.assertIn("90.0%",db.execute("SELECT quota_json FROM accounts").fetchone()[0])

    def test_link_account_and_stale_preview(self):
        db = self.connect()
        orbit.bulk(db,EMAIL+" b@example.org")
        raw = dict(usage(),email=EMAIL.upper())
        report=feed.usage_report(raw,100)
        for wrong in [2,200]:
            with self.assertRaises(ValueError):
                feed.save_usage(db,wrong,report,100)
        feed.save_usage(db,1,report,100)
        with self.assertRaises(ValueError):
            feed.save_usage(db,1,report,99)
        self.assertNotIn(b"DO_NOT_STORE",self.file.read_bytes())
        self.assertEqual(db.execute("SELECT count(quota_json) FROM accounts").fetchone()[0],1)
        self.assertEqual(db.execute("SELECT count(last_seen) FROM accounts").fetchone()[0],0)

    def test_promotion_shows_nearer_date(self):
        db = self.connect()
        orbit.bulk(db, EMAIL, "g")
        now = desk.local_stamp(datetime.date(2030, 5, 1), 12, 0)
        # Renews nearer than Expires
        desk.commit(db, 1, ("2030-07-01", "Promotion", "AI Pro", "Google One", None, "2030-05-10"))
        row = db.execute("SELECT * FROM accounts WHERE id=1").fetchone()
        self.assertEqual(desk.active_plan(row, now), ("Renews", "2030-05-10"))
        self.assertEqual(desk.plan_label(row, now), "Renews 10 May")
        # Expires nearer than Renews
        desk.commit(db, 1, ("2030-05-05", "Promotion", "AI Pro", "Google One", None, "2030-06-01"))
        row = db.execute("SELECT * FROM accounts WHERE id=1").fetchone()
        self.assertEqual(desk.active_plan(row, now), ("Expires", "2030-05-05"))
        self.assertEqual(desk.plan_label(row, now), "Expires 05 May (4d left)")
        # Same day prefers Expires
        desk.commit(db, 1, ("2030-05-01", "Promotion", "AI Pro", "Google One", None, "2030-05-01"))
        row = db.execute("SELECT * FROM accounts WHERE id=1").fetchone()
        self.assertEqual(desk.plan_label(row, now), "Expires today")
        # Past Renews + future Expires prompts Review renewal
        desk.commit(db, 1, ("2030-07-01", "Promotion", "AI Pro", "Google One", None, "2030-04-20"))
        row = db.execute("SELECT * FROM accounts WHERE id=1").fetchone()
        self.assertEqual(desk.plan_label(row, now), "Review renewal")
        # Past Expires overrides past Renews
        desk.commit(db, 1, ("2030-04-25", "Promotion", "AI Pro", "Google One", None, "2030-04-20"))
        row = db.execute("SELECT * FROM accounts WHERE id=1").fetchone()
        self.assertEqual(desk.plan_label(row, now), "Past end")
        # Single date or neither set
        desk.commit(db, 1, (None, "Promotion", "AI Pro", "Google One", None, "2030-05-12"))
        row = db.execute("SELECT * FROM accounts WHERE id=1").fetchone()
        self.assertEqual(desk.plan_label(row, now), "Renews 12 May")
        desk.commit(db, 1, (None, "Promotion", "AI Pro", "Google One", None, None))
        row = db.execute("SELECT * FROM accounts WHERE id=1").fetchone()
        self.assertEqual(desk.plan_label(row, now), "Set date")
        # Switching away from Promotion clears plan_renew
        desk.commit(db, 1, ("2030-06-01", "Promotion", "AI Pro", "Google One", None, "2030-05-15"))
        desk.commit(db, 1, ("2030-06-01", "Expires", "AI Pro", "Google One", None, "2030-05-15"))
        row = db.execute("SELECT * FROM accounts WHERE id=1").fetchone()
        self.assertIsNone(row["plan_renew"])
        # Invalid renew date rejected
        with self.assertRaises(ValueError):
            desk.commit(db, 1, ("2030-06-01", "Promotion", "AI Pro", "Google One", None, "2030-02-29"))

    def test_local_dates(self):
        self.assertEqual(desk.countdown(100,2,5,30),192700)
        with self.assertRaises(ValueError):
            desk.countdown(1,0,24,0)
        day=datetime.date(2028,2,29)
        self.assertEqual(datetime.datetime.fromtimestamp(desk.local_stamp(day,10,32)).strftime("%Y-%m-%d %H:%M"),
                         "2028-02-29 10:32")
        if hasattr(time,"tzset") and Path("/usr/share/zoneinfo/America/New_York").exists():
            try:
                with patch.dict(os.environ,{"TZ":"America/New_York"}):
                    time.tzset()
                    for day,h in [(datetime.date(2026,3,8),2),(datetime.date(2026,11,1),1)]:
                        with self.assertRaises(ValueError):
                            desk.local_stamp(day,h,30)
            finally:
                time.tzset()


@unittest.skipUnless(os.environ.get("DISPLAY"),"Needs Tk on a virtual or real display")
class Panel(Base):
    def setUp(self):
        super().setUp()
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.ttk = tk,ttk
        self.root=tk.Tk()
        self.p=orbit.AccountPanel(tk,self.root,self.file)
        self.addCleanup(lambda: self.p.close() if self.p is not None else None)
        orbit.bulk(self.p.db," ".join(x+"@example.org" for x in "abcde"),"g")
        self.p.refresh()
        self.root.update()

    def widgets(self, parent, kind):
        for child in parent.winfo_children():
            if isinstance(child,kind):
                yield child
            yield from self.widgets(child,kind)

    def click(self, parent, name):
        button=next(b for b in self.widgets(parent,self.tk.Button) if b["text"]==name)
        button.invoke()
        self.root.update()

    def test_five_date_edits(self):
        p=self.p
        p.list.focus_force()
        p.list.event_generate("<Control-k>")
        self.root.update()
        today=datetime.date.today().isoformat()
        for i in range(5):
            form=p.form
            self.assertEqual(form.pos,i)
            self.assertFalse(list(self.widgets(form.win,self.tk.Scale)))
            form.plan_button.invoke()
            self.root.update()
            self.click(form.win,"Today")
            self.assertEqual(form.end,today)
            self.assertEqual(form.win.grab_current(),form.win)
            form.event.current(1)
            form.source.current(1)
            form.product.current(3)
            if i==0:
                form.session_button.invoke()
                child=next(self.widgets(form.win,self.tk.Toplevel))
                boxes=list(self.widgets(child,self.ttk.Combobox))
                boxes[1].current(2)
                boxes[2].current(30)
                self.click(child,"Apply")
                self.assertAlmostEqual(form.session,time.time()+9000,delta=3)
            self.click(form.win,"Save & next" if i<4 else "Save")
        self.assertTrue(all(row["plan_end"]==today and row["event"]=="Renews"
                            and row["source"]=="Google One" for row in p.rows.values()))
        self.assertTrue(all(row["quota_at"] is None for row in p.rows.values()))
        self.assertIsNone(self.root.grab_current())

    def run_fake(self, body):
        fake=self.home/"simulated agy"
        fake.write_text('#!/bin/sh\n[ "$#" = 2 ] && [ "$1" = usage ] && [ "$2" = --json ] || exit 2\n'+body)
        fake.chmod(0o700)
        self.p.agy=str(fake)
        with patch.dict(os.environ,{"GEMINI_API_KEY":"","AGY_ADC_AUTH":""}), \
                patch("tkinter.messagebox.askokcancel",return_value=True):
            self.p.read_button.invoke()
            deadline=time.monotonic()+4
            while self.p.usage_job and time.monotonic()<deadline:
                self.root.update()
                time.sleep(.01)
            self.root.update()
        self.assertIsNone(self.p.usage_job)
        self.assertEqual(self.p.read_button["state"],"normal")

    def test_live_read_unattributed(self):
        self.run_fake("echo '"+json.dumps(usage())+"'\n")
        p=self.p
        choice=next(self.widgets(p.preview,self.ttk.Combobox))
        self.assertEqual(choice.current(),-1)
        self.click(p.preview,"Save reading")
        self.assertIsNone(p.selected()["quota_at"])
        choice.current(2)
        choice.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.click(p.preview,"Save reading")
        self.assertEqual(p.selected()["email"],"c@example.org")
        self.assertIsNone(p.rows["1"]["quota_at"])
        self.assertTrue(p.list.set("3","5-hour").startswith("0.0%"))
        self.assertIn("linked by you",p.detail.get("1.0","end"))
        p.set_group("Claude / GPT")
        self.assertEqual(p.list.set("3","5-hour"),"90.0%")
        self.assertEqual(p.list.set("3","Weekly"),"-")
        p.clear_report()
        self.assertIsNone(p.selected()["quota_at"])
        self.assertIsNone(p.selected()["quota_source"])

    def test_match_and_failure(self):
        self.run_fake("echo '"+json.dumps(dict(usage(),email="b@example.org"))+"'\n")
        self.assertFalse(hasattr(self.p,"preview"))
        self.assertEqual(self.p.selected()["email"],EMAIL)
        self.assertIsNone(self.p.selected()["quota_at"])
        at=self.p.rows["2"]["quota_at"]
        self.assertIsNotNone(at)
        self.run_fake("echo 'bad output'\n")
        self.assertIn("Previous readings kept",self.p.note["text"])
        self.assertEqual(self.p.rows["2"]["quota_at"],at)

    def test_copy_setup_in_panel(self):
        with patch("orbit.feed_path",return_value=self.home/"config"/"settings.json"):
            self.p.options()
        self.root.update()
        self.click(self.root,"Copy status line JSON")
        self.assertEqual(json.loads(self.root.clipboard_get()),orbit.status_config())
        self.click(self.root,"Done")

    def test_close_running_read(self):
        fake=self.home/"slow command"
        fake.write_text("#!/bin/sh\nexec sleep 10\n")
        fake.chmod(0o700)
        self.p.agy=str(fake)
        with patch.dict(os.environ,{"GEMINI_API_KEY":"","AGY_ADC_AUTH":""}), \
                patch("tkinter.messagebox.askokcancel",return_value=True):
            self.p.read_usage()
            job=self.p.usage_job
            folder=Path(self.p.usage_tmp.name)
            self.p.read_usage()
            self.assertIs(self.p.usage_job,job)
            self.assertEqual(self.p.switch_button["state"],"disabled")
            self.p.close()
            self.p=None
            self.assertIsNotNone(job.poll())
            self.assertFalse(folder.exists())

    def test_silent_switch_read_and_unmatched_review(self):
        p=self.p
        fake=self.home/"test agy"
        fake.write_text("#!/bin/sh\n[ \"$1 $2\" = 'usage --json' ] || exit 1\necho '"+json.dumps(usage())+"'\n")
        fake.chmod(0o700)
        orbit.prefer(p.db,"read_after_switch","yes")
        with patch.dict(os.environ,{"GEMINI_API_KEY":"","AGY_ADC_AUTH":""}), \
                patch("orbit.panel_switch",return_value=orbit.SWITCH_OK):
            p.start_switch(str(fake),EMAIL)
            end=time.monotonic()+4
            while (p.busy or p.usage_job) and time.monotonic()<end:
                self.root.update()
                time.sleep(.01)
        self.assertIsNotNone(p.pending)
        self.assertIsNone(p.selected()["quota_at"])
        self.assertIsNone(self.root.grab_current())
        self.assertIn("58.3%",p.unlinked_text["text"])
        self.assertIn(EMAIL,p.link_button["text"])
        pending=p.pending
        p.review_button.invoke()
        self.root.update()
        self.assertEqual(next(self.widgets(p.preview,self.ttk.Combobox)).current(),-1)
        p.preview.destroy()
        p.pending=pending
        p.refresh(2)
        p.link_button.invoke()
        self.assertIsNone(p.pending)
        self.assertIsNone(p.rows["1"]["quota_at"])
        self.assertIsNotNone(p.rows["2"]["quota_at"])


class Setup(Base):
    def test_connect_disconnect(self):
        path=self.home/"client"/"settings.json"
        orbit.configure_feed(path,True)
        self.assertEqual(json.loads(path.read_text()),orbit.status_config())
        path.write_text(json.dumps(dict(orbit.status_config(),theme="dark")))
        orbit.configure_feed(path,False)
        self.assertEqual(json.loads(path.read_text()),{"theme":"dark"})
        orbit.configure_feed(path,True)
        self.assertEqual(json.loads(path.read_text())["theme"],"dark")

    def test_skip_existing_commands_and_unsupported_settings(self):
        path=self.home/"settings.json"
        for raw in ['{"statusLine":{"command":"existing"}}','{"a":1,"a":2}','[1]','{bad']:
            path.write_text(raw)
            for connect in [True,False]:
                with self.assertRaises(ValueError):
                    orbit.configure_feed(path,connect)
                self.assertEqual(path.read_text(),raw)

    def test_ambiguous_report(self):
        db=self.connect()
        with db:
            db.execute("INSERT INTO accounts(label,email,kind) VALUES('A',?,'g')", (EMAIL,))
            db.execute("INSERT INTO accounts(label,email,kind) VALUES('B',?,'e')", (EMAIL,))
        report=feed.usage_report(dict(usage(),email=EMAIL),900)
        self.assertIsNone(feed.save_usage(db,None,report,900))
        self.assertEqual(db.execute("SELECT count(quota_at) FROM accounts").fetchone()[0],0)
