import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import orbit


class PanelFirst(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file=Path(tmp.name)/"data"
        self.db=self.enter_store()

    def enter_store(self):
        ctx=orbit.open_directory(self.file)
        db=ctx.__enter__()
        self.addCleanup(ctx.__exit__,None,None,None)
        return db

    def test_ten(self):
        batch=",".join(f"test{i}@example.org" for i in range(10))
        self.assertEqual(orbit.bulk(self.db,batch),10)
        self.assertEqual(orbit.bulk(self.db,batch),0)
        with self.assertRaises(ValueError):
            orbit.bulk(self.db,",".join(f"extra{i}@example.org" for i in range(11)))
        with self.assertRaises(ValueError):
            orbit.bulk(self.db,"demo@example.org bad")
        self.assertEqual(self.db.execute("SELECT count(*) FROM accounts").fetchone()[0],10)

    def test_default(self):
        with patch("sys.argv",["orbit.py"]),patch("orbit.overlay") as open_view:
            orbit.main()
            open_view.assert_called_once_with(None,None)

    def test_fail_closed(self):
        calls=[]
        def operation(name):
            calls.append(name)
            return 0
        self.assertIn("sign-out",orbit.switch_flow(operation))
        self.assertEqual(calls,["status","logout","status"])

    @unittest.skipUnless(os.environ.get("DISPLAY"),"Needs X")
    def test_switch_and_watch(self):
        import tkinter as tk
        root=tk.Tk()
        self.addCleanup(root.destroy)
        p=orbit.AccountPanel(tk,root,self.file)
        root.update()
        self.assertFalse(root.attributes("-topmost"))
        orbit.bulk(self.db,"demo@example.org")
        p.pause_watch()
        p.watch()
        root.update()
        self.assertEqual(len(p.rows),1)
        p.agy="/bin/false"
        with patch.dict(os.environ,{"GEMINI_API_KEY":"","AGY_ADC_AUTH":""}),patch.object(p,"start_switch") as start:
            p.switch()
            win=next(w for w in root.winfo_children() if isinstance(w,tk.Toplevel))
            for widget in win.winfo_children():
                if isinstance(widget,tk.Checkbutton):
                    widget.invoke()
            next(w for w in win.winfo_children() if isinstance(w,tk.Button) and w["text"]=="Continue").invoke()
            p.switch()
            self.assertEqual(start.call_count,2)
        root.withdraw()
        root.update()
        self.assertIsNone(p.watcher)

    @unittest.skipUnless(os.environ.get("DISPLAY"),"Needs X")
    def test_login_labels_and_optional_tips(self):
        import tkinter as tk
        orbit.bulk(self.db,"a@example.org")
        p=orbit.AccountPanel(tk,tk.Tk(),self.file)
        try:
            p.refresh(1)
            p.root.update()
            self.assertEqual(p.switch_button["text"],"Login")
            p.switch_button.event_generate("<Enter>")
            p.root.update()
            self.assertTrue(p.tip_label.winfo_ismapped())
            self.assertIn("Antigravity CLI",p.tip_label["text"])
            with patch("orbit.feed_path",return_value=self.file.parent/"settings.json"):
                p.options()
                p.root.update()
                p.tips_check.invoke()
                p.tips_check.winfo_toplevel().destroy()
        finally:
            p.close()
        p=orbit.AccountPanel(tk,tk.Tk(),self.file)
        try:
            p.root.update()
            self.assertFalse(p.tips_enabled)
            p.switch_button.event_generate("<Enter>")
            p.root.update()
            self.assertFalse(p.tip_label.winfo_ismapped())
            self.assertEqual(p.note["text"],"")
        finally:
            p.close()

    @unittest.skipUnless(os.environ.get("DISPLAY"),"Needs X")
    def test_unlinked_usage_preserves_details_at_minimum_size(self):
        import tkinter as tk
        p=orbit.AccountPanel(tk,tk.Tk(),self.file)
        self.addCleanup(p.close)
        orbit.bulk(self.db," ".join(f"team{i}@example.org" for i in range(10)))
        p.root.geometry("930x620")
        p.refresh(1)
        p.root.update()
        before=p.detail.winfo_height()
        p.pending=((None,[("gemini-5h","25%",None)]),int(time.time()))
        p.refresh(1)
        p.root.update()
        self.assertTrue(p.link_button.winfo_ismapped())
        self.assertEqual(before,p.detail.winfo_height())
        self.assertTrue(p.list.bbox("1"))
        self.assertLess(p.list.yview()[1],1.0)
