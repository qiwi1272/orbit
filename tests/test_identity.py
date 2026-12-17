import json
import os
from pathlib import Path
import tempfile
import time
import threading
import unittest
from unittest.mock import patch
import orbit
import orbit_status as status


class Identity(unittest.TestCase):
    def test_status(self):
        self.assertEqual(status.status_email(b"Signed in as Test@example.org (Google OAuth)."),"test@example.org")
        for raw in (b"Signed in.",b"Hint: a@example.org",b"Signed in as a@example.org\nSigned in as b@example.org"):
            self.assertIsNone(status.status_email(raw))

    def test_matching(self):
        a,b="a@example.org","b@example.org"
        self.assertEqual(status.attributed((None,[]),a,a),(a,[]))
        self.assertEqual(status.attributed((None,[]),a,None),(None,[]))
        with self.assertRaises(ValueError):
            status.attributed((None,[]),a,b)
        with self.assertRaises(ValueError):
            status.attributed((b,[]),a,a)

    @unittest.skipUnless(os.environ.get("DISPLAY"),"Needs X")
    def test_status_and_usage(self):
        import tkinter as tk
        with tempfile.TemporaryDirectory() as tmp:
            root=tk.Tk()
            p=orbit.AccountPanel(tk,root,Path(tmp)/"data")
            try:
                orbit.bulk(p.db,"a@example.org b@example.org","g")
                p.refresh()
                path=Path(tmp)/"agy"
                payload={"status":"SUCCESS","command":{"name":"usage","data":{"plan_tier":"Pro",
                         "groups":[{"buckets":[{"id":"gemini-5h","remaining_fraction":.21}]}]}}}
                path.write_text("#!/bin/sh\nif [ \"$1\" = login ]; then echo 'Signed in as b@example.org (Google OAuth).'; else echo '"+json.dumps(payload)+"'; fi\n")
                path.chmod(0o700)
                p.agy=str(path)
                with patch.dict(os.environ,{"GEMINI_API_KEY":"","AGY_ADC_AUTH":""}),patch("tkinter.messagebox.askokcancel",return_value=True):
                    p.read_usage()
                    end=time.monotonic()+5
                    while p.usage_job and time.monotonic()<end:
                        root.update()
                        time.sleep(.01)
                self.assertEqual(p.rows["2"]["tier"],"Pro")
                self.assertIsNone(p.rows["1"]["quota_at"])
                self.assertIn("21.0%",p.rows["2"]["quota_json"])
                release=threading.Event()
                def signed_in(path,route,identity):
                    release.wait(2)
                    identity["email"]="c@example.org"
                    return orbit.SWITCH_OK
                orbit.prefer(p.db,"discover_login","yes")
                p.tips_enabled=False
                with patch("orbit.panel_switch",side_effect=signed_in):
                    p.start_switch(str(path),"a@example.org")
                    root.update()
                    self.assertTrue(p.login_status.winfo_ismapped())
                    self.assertIn("a@example.org",p.login_status["text"])
                    p.refresh(2)
                    self.assertIn("a@example.org",p.login_status["text"])
                    self.assertFalse(any(isinstance(w,tk.Toplevel) for w in root.winfo_children()))
                    release.set()
                    end=time.monotonic()+3
                    while p.busy and time.monotonic()<end:
                        root.update()
                        time.sleep(.01)
                self.assertFalse(p.login_status.winfo_ismapped())
                self.assertEqual(p.rows["3"]["email"],"c@example.org")
                self.assertIn("Expected a@example.org",p.note["text"])
            finally:
                p.close()
