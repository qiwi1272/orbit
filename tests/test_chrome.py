import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from orbit_lib import orbit_chrome as browser


class ProfileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)/"google-chrome"
        for name in ("Default","Profile 2","Guest Profile","Cache"):
            (self.root/name).mkdir(parents=True)
        env = patch.dict(os.environ, XDG_CONFIG_HOME=tmp.name)
        env.start()
        self.addCleanup(env.stop)

    def test_profile(self):
        import json
        ids=browser.profiles()
        self.assertEqual(ids,["Default","Profile 2"])
        state=self.root/"Local State"
        state.write_text(json.dumps({"profile":{"info_cache":{p:{"name":"Work"} for p in ids}}}))
        self.assertEqual(browser.labels(ids),{"Default":"Work  (Default)","Profile 2":"Work  (Profile 2)"})
        state.write_text("bad data")
        self.assertEqual(browser.labels(ids)["Default"],"Default")

    def test_missing_before_logout(self):
        import orbit
        with patch("orbit.subprocess.run") as run:
            for invalid in ("Profile 7","--other","../Default"):
                with self.assertRaises(ValueError):
                    orbit.panel_switch("/agy",("/bin/false",invalid))
            run.assert_not_called()

    def handoff(self,launch):
        import orbit
        fake=self.root/"fake agy"
        chrome=self.root/"fake chrome"
        chrome.write_text("""#!/bin/sh
printf '%s\\n' "$@" > "$XDG_CONFIG_HOME/result"
""")
        fake.write_text("""#!/bin/sh
case "$*" in
"login --status") exit 0 ;;
"logout") exit 1 ;;
"login") """+launch+" ;;\nesac\n")
        # First status is signed out. A successful login updates the simulated status.
        fake.write_text(fake.read_text().replace("exit 0", 'test -f "$XDG_CONFIG_HOME/done"').replace(
            launch+" ;;",launch+' && touch "$XDG_CONFIG_HOME/done" ;;'))
        for executable in (fake,chrome):
            executable.chmod(0o700)
        return orbit.panel_switch(str(fake),(str(chrome),"Profile 2"))

    def test_browser(self):
        import orbit
        for launcher in ('"$BROWSER"', 'xdg-open'):
            with self.subTest(launcher=launcher):
                for name in ('done','result'):
                    (self.root.parent/name).unlink(missing_ok=True)
                url='https://example.org/test?a=2&b=4'
                self.assertEqual(self.handoff(launcher+" '"+url+"'"),orbit.SWITCH_OK)
                self.assertEqual((self.root.parent/'result').read_text().splitlines(),
                                 ["--profile-directory=Profile 2","--new-window","--window-size=760,840","--window-position=410,48",url])

    def test_bypass(self):
        self.assertIn("bypassed",self.handoff("true"))

    @unittest.skipUnless(os.environ.get("DISPLAY"),"Needs X")
    def test_choose_name_and_remember(self):
        import tkinter as tk
        from tkinter import ttk
        import orbit
        (self.root/"Local State").write_text('{"profile":{"info_cache":{"Profile 2":{"name":"Work"}}}}')
        root=tk.Tk()
        panel=orbit.AccountPanel(tk,root,self.root.parent/"data")
        self.addCleanup(panel.close)
        orbit.bulk(panel.db,"test@example.org","g")
        panel.refresh()
        root.update()
        panel.edit(panel.selected())
        root.update()
        box=[w for w in panel.editor.winfo_children() if isinstance(w,ttk.Combobox)][-1]
        box.current(2)
        self.assertIn("Work",box.get())
        panel.editor.focus_force()
        panel.editor.event_generate("<Return>")
        root.update()
        self.assertEqual(panel.selected()["chrome_profile"],"Profile 2")
        panel.agy="/bin/false"
        with patch.dict(os.environ,{"GEMINI_API_KEY":"","AGY_ADC_AUTH":""}), \
                patch("orbit.shutil.which",return_value="/bin/true"),patch.object(panel,"start_switch") as start:
            panel.switch()
            dlg=next(w for w in root.winfo_children() if isinstance(w,tk.Toplevel))
            next(w for w in dlg.winfo_children() if isinstance(w,tk.Checkbutton)).invoke()
            next(w for w in dlg.winfo_children() if isinstance(w,tk.Button) and w["text"]=="Continue").invoke()
            panel.switch()
            self.assertEqual(start.call_count,2)
            self.assertEqual(start.call_args.args[2],("/bin/true","Profile 2"))
