import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from orbit_lib import orbit_chrome as chrome
from orbit_lib import orbit_launch as launcher


class Launch(unittest.TestCase):
    def test_independent_program(self):
        with tempfile.TemporaryDirectory() as tmp:
            app=Path(tmp)/"app with spaces"
            report=Path(tmp)/"report"
            app.write_text("#!"+sys.executable+"\nimport sys,time,os\ntime.sleep(.15)\n"
                           "open(sys.argv[1],'w').write(str(os.getppid())+' '+str(os.getsid(0)))\n")
            app.chmod(0o700)
            parent=subprocess.Popen([sys.executable,"-B","-c",
                    "import sys; from orbit_lib import orbit_launch; orbit_launch.launch(sys.argv[1:])",str(app),str(report)])
            self.assertEqual(parent.wait(timeout=5),0)
            deadline=time.monotonic()+4
            while time.monotonic()<deadline and not (report.exists() and report.stat().st_size):
                time.sleep(.02)
            ppid,session=map(int,report.read_text().split())
            self.assertNotEqual(ppid,parent.pid)
            self.assertNotEqual(session,os.getsid(0))

    def test_arguments(self):
        self.assertEqual(launcher.command("/bin/true",False),["/bin/true"])
        with patch("shutil.which",return_value="/bin/term"):
            self.assertEqual(launcher.command("/bin/true",True),["/bin/term","-e","/bin/true"])
        with patch("shutil.which",side_effect=lambda name: "/usr/bin/gnome-terminal" if name=="gnome-terminal" else None):
            self.assertEqual(launcher.command("/bin/true",True),["/usr/bin/gnome-terminal","--","/bin/true"])
        with self.assertRaises(ValueError):
            launcher.command("relative",False)


class ManagedWindow(unittest.TestCase):
    def test_matching_app(self):
        def matches(instance,tag):
            props=f'WM_CLASS(STRING) = "{instance}", "Google-chrome"\n_NET_STARTUP_ID(UTF8_STRING) = "{tag}"'
            with patch.object(chrome,"wm",return_value=props):
                return chrome.tagged("0x123","my-tag")
        self.assertTrue(matches("signin.example__","my-tag"))
        self.assertFalse(matches("google-chrome","my-tag"))
        self.assertFalse(matches("signin.example__","another-tag"))

    def run_track(self,first,last,success=True):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp)/"opened").touch()
            stop=Mock()
            stop.wait.side_effect=[False,True]
            result=Mock()
            result.is_set.return_value=success
            with patch.object(chrome,"windows",side_effect=[{"old"},first,last]), \
                 patch.object(chrome,"tagged",return_value=True),patch.object(chrome,"wm") as wm:
                chrome.track(tmp,"tag",stop,result)
                return [c.args for c in wm.call_args_list if "-c" in c.args]

    def test_scoped_close(self):
        self.assertEqual(self.run_track({"old","new"},{"old","new"}),[("wmctrl","-i","-c","new")])
        self.assertFalse(self.run_track({"new"},{"new"},False))
        self.assertFalse(self.run_track({"new"},{"other"}))
        self.assertFalse(self.run_track({"new"},{"new","other"}))
        self.assertFalse(self.run_track({"new","other"},{"new"}))


@unittest.skipUnless(os.environ.get("DISPLAY"),"Requires Tk")
class LaunchUI(unittest.TestCase):
    def test_open_agy_button(self):
        import tkinter as tk
        import orbit
        with tempfile.TemporaryDirectory() as tmp:
            p=orbit.AccountPanel(tk,tk.Tk(),Path(tmp)/"db")
            try:
                p.agy="/bin/true"
                with patch("tkinter.messagebox.askokcancel",return_value=True) as confirm, \
                        patch.object(orbit.launcher,"command",return_value=["/bin/term","-e","/bin/true"]) as cmd, \
                        patch.object(orbit.launcher,"launch") as start:
                    p.open_button.invoke()
                    p.open_button.invoke()
                    confirm.assert_called_once()
                    self.assertEqual(cmd.call_count,2)
                    self.assertEqual(start.call_count,2)
                    start.assert_called_with(["/bin/term","-e","/bin/true"])
            finally:
                p.close()

    def test_tagged_launch(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(chrome,"profiles",return_value=["Default"]):
            env=chrome.login_environment(tmp,"/bin/echo","Default","unique-tag")
            result=subprocess.run([env["BROWSER"],"https://example.org/"],env=env,text=True,
                                  capture_output=True,check=True)
            self.assertIn("--app=https://example.org/",result.stdout)
            self.assertEqual(env["DESKTOP_STARTUP_ID"],"unique-tag")
            self.assertNotIn("--new-window",result.stdout)
