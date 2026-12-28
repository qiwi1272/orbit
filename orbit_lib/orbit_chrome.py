"""Chrome display names and a login-scoped Linux browser launcher."""
import json
import os
from pathlib import Path
import re
import shlex
import time


def root():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home()/".config")/"google-chrome"


def profiles():
    try:
        return sorted(p.name for p in root().iterdir()
                      if re.fullmatch(r"Default|Profile [0-9]+",p.name)
                      and not p.is_symlink() and p.is_dir())
    except OSError:
        return []


def info_cache():
    try:
        source = root()/"Local State"
        if source.is_file() and not source.is_symlink() and source.stat().st_size < 16777216:
            cache = json.loads(source.read_bytes())["profile"]["info_cache"]
            if isinstance(cache, dict):
                return cache
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return {}


def labels(ids):
    cache = info_cache()
    result = {}
    for folder in ids:
        entry = cache.get(folder)
        name = entry.get("name") if isinstance(entry,dict) else None
        if isinstance(name,str) and name.isprintable() and name.strip() and name != folder:
            result[folder] = name.strip()[:42]+"  ("+folder+")"
        else:
            result[folder] = folder
    return result


def emails(ids):
    cache = info_cache()
    result = {}
    for folder in ids:
        entry = cache.get(folder)
        raw = entry.get("user_name") if isinstance(entry, dict) else None
        if isinstance(raw, str) and raw.isprintable():
            value = raw.strip().lower()
            if value and len(value) <= 254 and "@" in value and not any(c.isspace() for c in value):
                result[folder] = value
    return result


def match_profile(email, ids=None):
    target = (email or "").strip().lower()
    if not target:
        return None
    ids = profiles() if ids is None else ids
    matches = [folder for folder, addr in emails(ids).items() if addr == target]
    return matches[0] if len(matches) == 1 else None


def login_environment(folder, browser, profile, tag=None):
    """Use normal browser dispatch. Do not inspect login output or handle callbacks."""
    if profile not in profiles() or not os.path.isabs(browser) or not os.access(browser,os.X_OK):
        raise ValueError("Chrome or its profile is unavailable. Check Edit account.")
    opener = Path(folder)/"xdg-open"
    command = shlex.join([browser, "--profile-directory="+profile, "--new-window","--window-size=760,840","--window-position=410,48"])
    suffix = '"$1"'
    if tag:
        command = shlex.join([browser,"--profile-directory="+profile,"--window-size=720,760","--window-position=400,48"])
        suffix = '--app="$1"'
    marker = shlex.quote(str(Path(folder)/"opened"))
    script = f"""#!/bin/sh
set -eu
[ "$#" -eq 1 ] || exit 2
case "$1" in https://*) ;; *) exit 2 ;; esac
unset BROWSER
export PATH={shlex.quote(os.environ.get('PATH',os.defpath))}
: > {marker}
exec {command} {suffix}
"""
    opener.write_text(script,encoding="utf-8")
    opener.chmod(0o700)
    if not os.access(opener,os.X_OK):
        raise ValueError("Chrome launcher unavailable. Sign-in unchanged.")
    env = dict(os.environ, BROWSER=str(opener), PATH=str(folder)+os.pathsep+os.environ.get("PATH",os.defpath))
    if tag:
        env["DESKTOP_STARTUP_ID"]=tag
    return env


def wm(*args):
    import subprocess
    return subprocess.run(args,capture_output=True,timeout=1,check=True,
                          text=True,errors="replace").stdout


def windows():
    # Only query window IDs and startup tags. No browsing history or tab URLs.
    return set(re.findall(r"0x[0-9a-fA-F]+",wm("xprop","-root","_NET_CLIENT_LIST")))


def tagged(wid,tag):
    import subprocess
    try:
        props=wm("xprop","-id",wid,"_NET_STARTUP_ID","WM_CLASS")
    except (OSError,subprocess.SubprocessError):
        return False
    # Ordinary multi-tab Chrome windows are never candidates.
    match = re.search(r'^WM_CLASS\([^)]*\) = "([^"]+)", "([^"]+)"$',props,re.M)
    if not match or "chrome" not in match[2].lower():
        return False
    if match[1].lower() in ("google-chrome","google-chrome-stable","chrome",match[2].lower()):
        return False
    return any(line.startswith("_NET_STARTUP_ID(") and line.endswith('= "'+tag+'"')
               for line in props.splitlines())


def track(folder,tag,stop,success):
    """Only manage a newly created X11 window carrying this login's startup ID."""
    import subprocess
    try:
        before=windows()
        deadline=time.monotonic()+20
        while not stop.wait(.25) and time.monotonic()<deadline:
            if not (Path(folder)/"opened").exists():
                continue
            found=[w for w in windows()-before if tagged(w,tag)]
            if len(found)>1:
                return
            if not found:
                continue
            wid=found[0]
            def request(*args):
                if tagged(wid,tag):
                    wm("wmctrl","-i","-r",wid,*args)
            request("-b","remove,fullscreen")
            request("-b","remove,maximized_vert,maximized_horz")
            request("-e","0,400,48,720,760")
            stop.wait(245)
            if success.is_set():
                current=[w for w in windows()-before if tagged(w,tag)]
                if current==[wid] and tagged(wid,tag):
                    wm("wmctrl","-i","-c",wid)
            return
    except (OSError,subprocess.SubprocessError):
        return
