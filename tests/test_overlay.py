import os
import tempfile
import time
import unittest
from pathlib import Path
import orbit


class Report(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(orbit.clean_report("\033[32mGroup  51%\033[0m\r\nReset 4h\x00"),
                         "Group  51%\nReset 4h")


@unittest.skipUnless(os.environ.get("DISPLAY"), "Needs an X display")
class Window(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.path = self.folder / "mock cli"
        self.path.write_text('#!/bin/sh\n[ "$1" = usage ] || exit 2\necho call >> calls\necho "Demo  51% left"\n')
        self.path.chmod(0o700)
        self.root = tk.Tk()
        self.ui = orbit.Overlay(tk,self.root,self.path,tmp.name)
        self.addCleanup(self.ui.close)
        self.root.update()
        self.wait()

    def wait(self):
        end = time.monotonic()+3
        while self.ui.job and time.monotonic()<end:
            self.root.update()
            time.sleep(.01)
        self.assertIsNone(self.ui.job)

    def test_toggle(self):
        self.assertIn("51%", self.ui.body.get("1.0","end"))
        self.assertIsNotNone(self.ui.timer)
        self.root.withdraw()
        self.root.update()
        self.assertIsNone(self.ui.timer)
        self.ui.refresh()
        self.root.deiconify()
        self.root.update()
        self.assertEqual((self.folder/"calls").read_text(),"call\n")
        self.ui.cycle()
        self.ui.cycle()
        self.assertIsNone(self.ui.timer)
        self.ui.refresh()
        self.wait()
        self.assertIsNone(self.ui.timer)
        self.assertEqual((self.folder/"calls").read_text(),"call\ncall\n")

    def test_error(self):
        self.path.write_text("#!/bin/sh\nexit 1\n")
        self.ui.refresh()
        self.wait()
        self.assertGreater(self.ui.due-time.monotonic(),590)
        self.assertNotIn("51%", self.ui.body.get("1.0","end"))

    def test_timeout(self):
        self.path.write_text("#!/bin/sh\nexec sleep 10\n")
        self.ui.refresh()
        job = self.ui.job
        self.ui.refresh()
        self.assertIs(self.ui.job,job)
        self.ui.deadline = 0
        self.wait()
        self.assertEqual(self.ui.failures,1)
