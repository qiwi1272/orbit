"""Orbit 0.17.0 • Linux account panel and Workspace launcher. Python 3.9+."""
import argparse
import re
import sqlite3
from datetime import date, datetime
import shlex
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import webbrowser

# -I omits the script directory from sys.path. Load only trusted project siblings.
import importlib.util


def sibling(name):
    module = sys.modules.get(name) or sys.modules.get(f"orbit_lib.{name}")
    if module is not None:
        sys.modules.setdefault(name, module)
        return module
    here = Path(__file__).resolve().parent
    for path in (here / f"{name}.py", here / "orbit_lib" / f"{name}.py"):
        if path.is_file():
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            alias = f"orbit_lib.{name}" if path.parent.name == "orbit_lib" else None
            if alias:
                sys.modules.setdefault(alias, module)
            try:
                spec.loader.exec_module(module)
            except BaseException:
                sys.modules.pop(name, None)
                if alias and sys.modules.get(alias) is module:
                    sys.modules.pop(alias, None)
                raise
            return module
    raise FileNotFoundError(f"Orbit module not found: {name}")


db_store = sibling("orbit_db")
desk = sibling("orbit_checkin")
chrome = sibling("orbit_chrome")
launcher = sibling("orbit_launch")
status_feed = sibling("orbit_status")

COMMANDS = {
    "status": ("login", "--status"),
    "login": ("login",),
    "logout": ("logout",),
    "quota": ("usage",),
}


WORKSPACE_PORT = 4780


def workspace_listening(port=WORKSPACE_PORT):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False


def open_workspace_url(url):
    for name in ("google-chrome", "google-chrome-stable", "chromium"):
        browser = shutil.which(name)
        if browser and os.path.isabs(browser) and os.access(browser, os.X_OK):
            launcher.launch([browser, "--app=" + url])
            return
    webbrowser.open(url)


def account_file():
    return db_store.account_file()


def open_directory(file):
    return db_store.open_directory(file)


def span(seconds):
    m = max(0, int(seconds) // 60)
    if m >= 1440:
        return f"{m//1440}d {m%1440//60}h"
    return f"{m//60}h {m%60}m" if m >= 60 else (f"{m}m" if m else "<1m")


def plan_info(end, now):
    if not end:
        return "Unknown", "neutral"
    days = (date.fromisoformat(end) - datetime.fromtimestamp(now).date()).days
    if days < 0:
        return "Past end", "late"
    return ("Today" if not days else f"{days}d left", "soon" if days <= 7 else "ok")


def deadline(end, now, past="Past due"):
    if end is None:
        return "Unknown", "neutral"
    if end <= now:
        return past, "late"
    return span(end - now), "soon" if end-now <= 86400 else "ok"


def activity(row, now):
    seen = row["last_seen"]
    if seen is None or seen > now:
        return "No report"
    age = now - seen
    return ("Recent " if age < 180 else "Seen ") + span(age) + " ago"


def buckets(row):
    return json.loads(row["quota_json"] or "[]")


def status_config():
    script = Path(__file__).resolve().with_name("orbit_status.py")
    if sys.platform.startswith("linux"):
        gate = script.with_name("orbit_gate.sh")
        command = "exec " + shlex.join(["/bin/sh", str(gate), sys.executable, str(script)])
    else:
        command = shlex.join([sys.executable, "-I", "-S", str(script)])
    return {"statusLine": {"type": "command", "command": command, "stack_with_default": True}}


def feed_path():
    return Path.home() / ".gemini" / "antigravity-cli" / "settings.json"


def feed_settings(path):
    """Only edit plain JSON with unambiguous keys in the standard location."""
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError
        return result

    if any(p.is_symlink() for p in (path, path.parent, path.parent.parent)):
        raise ValueError
    if not path.exists():
        return None, {}
    if not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ValueError
    raw = path.read_bytes()
    settings = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(settings, dict):
        raise ValueError
    return raw, settings


def _write_json_checked(path, original, settings):
    data = json.dumps(settings, indent=2, allow_nan=False) + "\n"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    f = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(f.name)
    try:
        with f:
            f.write(data.encode("utf-8"))
        if feed_settings(path)[0] != original:
            raise ValueError
        if original is None:
            os.link(temp, path)
        else:
            os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def configure_feed(path, connect):
    original, settings = feed_settings(path)
    line = status_config()["statusLine"]
    if connect and "statusLine" not in settings:
        settings["statusLine"] = line
    elif not connect and settings.get("statusLine") == line:
        del settings["statusLine"]
    else:
        raise ValueError
    _write_json_checked(path, original, settings)


USAGE_INDICATORS = ["context", "quota", "reset"]


def configure_indicators(path, enable):
    original, settings = feed_settings(path)
    if enable:
        settings["usageIndicators"] = list(USAGE_INDICATORS)
    elif settings.get("usageIndicators") == USAGE_INDICATORS:
        del settings["usageIndicators"]
    else:
        raise ValueError
    _write_json_checked(path, original, settings)


def title_config():
    script = Path(__file__).resolve().with_name("orbit_title.py")
    command = shlex.join([sys.executable, "-I", "-S", str(script)])
    return {"title": {"type": "command", "command": command}}


def configure_title(path, connect):
    original, settings = feed_settings(path)
    entry = title_config()["title"]
    if connect and "title" not in settings:
        settings["title"] = entry
    elif not connect and settings.get("title") == entry:
        del settings["title"]
    else:
        raise ValueError
    _write_json_checked(path, original, settings)


def hook_path():
    return Path.home() / ".gemini" / "config" / "hooks.json"


def hook_config():
    script = Path(__file__).resolve().with_name("orbit_notify.py")
    command = shlex.join([sys.executable, "-I", "-S", str(script)])
    return {"type": "command", "command": command}


def configure_hook(path, connect):
    original, data = feed_settings(path)
    entry = hook_config()
    hooks = data.get("hooks")
    if hooks is None:
        hooks = {}
    elif not isinstance(hooks, dict):
        raise ValueError
    stop_list = hooks.get("Stop")
    if stop_list is None:
        stop_list = []
    elif not isinstance(stop_list, list):
        raise ValueError
    wrapper = {"hooks": [entry]}
    present = wrapper in stop_list
    if connect and not present:
        stop_list = [*stop_list, wrapper]
        hooks = dict(hooks, Stop=stop_list)
        data = dict(data, hooks=hooks)
    elif not connect and present:
        stop_list = [item for item in stop_list if item != wrapper]
        hooks = dict(hooks)
        if stop_list:
            hooks["Stop"] = stop_list
        else:
            hooks.pop("Stop", None)
        data = dict(data)
        if hooks:
            data["hooks"] = hooks
        else:
            data.pop("hooks", None)
    else:
        raise ValueError
    _write_json_checked(path, original, data)


def clean_report(raw):
    # Keep the CLI's columns and reset information without interpreting unknown units.
    raw = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", raw)
    return "\n".join("".join(c for c in line.expandtabs(4) if c.isprintable()).rstrip()
                     for line in raw.splitlines()).strip()


BG, TILE, INK, SUB, MINT = desk.BG, desk.TILE, desk.INK, desk.MUTED, desk.MINT
COLORS = {"ok": INK, "neutral": SUB, "soon": "#ffce73", "late": "#ff9388"}


def quota_fraction(text):
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if raw.endswith("%"):
        try:
            val = float(raw[:-1])
            if 0.0 <= val <= 100.0:
                return val / 100.0
        except ValueError:
            return None
    return None


def quota_bar_color(frac, stale=False):
    if stale:
        return COLORS["soon"]
    if frac <= 0.15:
        return COLORS["late"]
    if frac <= 0.40:
        return COLORS["soon"]
    return MINT


def make_quota_bar(tk, parent, frac, stale=False, width=64, height=8, bg=TILE):
    canvas = tk.Canvas(parent, width=width, height=height, bg=bg, highlightthickness=0, bd=0)
    canvas.create_rectangle(0, 1, width, height - 1, fill=desk.BLUE, outline="")
    fill_w = max(2, int(round(width * max(0.0, min(1.0, frac))))) if frac > 0 else 0
    if fill_w:
        canvas.create_rectangle(0, 1, fill_w, height - 1, fill=quota_bar_color(frac, stale), outline="")
    return canvas


def row_sort_key(col, row, group_data, now):
    if col == "Account":
        return (0, (row["label"] or "").lower(), (row["email"] or "").lower())
    if col == "Plan":
        prod = row["product"]
        if not prod or prod == "Unspecified":
            prod = row["tier"] or ""
        return (0 if prod else 1, prod.lower())
    if col == "Plan date":
        _, iso = desk.active_plan(row, now)
        return (0, iso) if iso else (1, "9999-99-99")
    if col in ("5-hour", "Weekly"):
        reading = group_data.get("5-hour" if col == "5-hour" else "Weekly")
        if not reading:
            return (1, 0.0)
        frac = quota_fraction(reading[0])
        return (0, frac) if frac is not None else (1, 0.0)
    if col == "Last reading":
        at = row["quota_at"]
        return (0, at) if at is not None else (1, -1)
    return (0, row["id"])


def chip(tk, parent, text, command, primary=False):
    return tk.Button(parent, text=text, command=command, relief="flat", bd=0,
                     bg=MINT if primary else desk.BLUE, fg=BG if primary else INK,
                     font=("DejaVu Sans",9,"bold" if primary else "normal"),
                     disabledforeground="#28524b" if primary else "#8da4b6",
                     activebackground="#aae8d7", activeforeground=BG, highlightthickness=0, cursor="hand2", padx=12, pady=7)


def short(text, size):
    return text if len(text) <= size else text[:size-1] + "…"


def preference(db, name):
    row = db.execute("SELECT value FROM preferences WHERE name=?", (name,)).fetchone()
    return row[0] if row else ""


def prefer(db, name, value):
    with db:
        db.execute("INSERT OR REPLACE INTO preferences VALUES (?,?)", (name,value))


def bulk(db, text, kind="g"):
    emails = list(dict.fromkeys(x.lower() for x in re.split(r"[,;\s]+",text.strip()) if x))
    if not 1 <= len(emails) <= 10:
        raise ValueError("Paste 1 to 10 email addresses.")
    if any(len(x)>254 or not re.fullmatch(r"[\w.+%-]+@[\w.-]+\.[\w-]+", x) for x in emails):
        raise ValueError("Check the list. Paste email addresses only.")
    count = 0
    with db:
        for email in emails:
            count += db.execute("INSERT OR IGNORE INTO accounts(label,email,kind) VALUES(?,?,?)",
                                (email.split("@")[0][:48],email,kind)).rowcount
    return count


SWITCH_OK = "CLI signed in. Verify the actual email in agy."
ALREADY_SIGNED_IN = "CLI already signed in as target account."


def switch_flow(run, initial_status=None):
    state=run("status") if initial_status is None else initial_status
    if state==0:
        if run("logout")!=0 or run("status")!=1:
            return "Could not confirm sign-out. Check the official CLI."
    elif state!=1:
        return "CLI status unavailable. No changes requested."
    if run("login")!=0 or run("status")!=0:
        return "Sign-in incomplete. You may be signed out. Retry in agy."
    return SWITCH_OK


def panel_switch(path, route=None, identity=None):
    with tempfile.TemporaryDirectory(prefix="orbit-") as folder:
        import secrets, threading
        managed=bool(route and identity is not None and identity.get("manage"))
        target=identity.get("target") if identity is not None else None
        tag="orbit-"+secrets.token_hex(16)+"_TIME0" if managed else None
        login_env=chrome.login_environment(folder,*route,tag=tag) if route else None
        watcher=None
        done,success=threading.Event(),threading.Event()
        def run(op):
            nonlocal watcher
            if op=="login" and managed and os.environ.get("DISPLAY") and shutil.which("wmctrl") and shutil.which("xprop"):
                watcher=threading.Thread(target=chrome.track,args=(folder,tag,done,success),daemon=True)
                watcher.start()
            if op=="status" and identity is not None:
                check=subprocess.run([path,*COMMANDS[op]],cwd=folder,stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=40)
                identity["email"]=status_feed.status_email(check.stdout) if check.returncode==0 else None
                return check.returncode
            return subprocess.run([path,*COMMANDS[op]],cwd=folder,stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                  env=login_env if op=="login" else None,
                                  timeout=240 if op=="login" else 40).returncode
        try:
            initial_status=None
            if target and identity is not None:
                initial_status=run("status")
                if initial_status==0 and identity.get("email")==target.lower():
                    return ALREADY_SIGNED_IN
            message=switch_flow(run,initial_status=initial_status)
            if message==SWITCH_OK:
                success.set()
        finally:
            done.set()
            if watcher:
                watcher.join(2)
        if route and message==SWITCH_OK and not (Path(folder)/"opened").exists():
            return "Signed in, but agy bypassed the Chrome launcher. Verify the account in agy."
        return message


def conversation_groups(rows, needle=""):
    """Group display rows by exact cached ID without dropping account provenance."""
    groups = {}
    for row in rows:
        groups.setdefault(row["conversation_id"], []).append(row)
    for copies in groups.values():
        if not needle or any(needle in " ".join(
            (row["label"], row["email"], row["title"] or "", row["conversation_id"],
             row["project_dir"] or "")).lower() for row in copies):
            yield dict(copies[0], copies=tuple(copies))


class ConversationSelector:
    """Detachable floating selector for cached recent conversation headers."""
    def __init__(self, panel):
        from tkinter import ttk
        tk = panel.tk
        self.panel = panel
        win = self.win = tk.Toplevel(panel.root)
        win.title("Orbit — Conversations")
        win.configure(bg=BG, padx=16, pady=12)
        win.minsize(640, 340)
        win.bind("<Escape>", lambda _: self.close())
        win.protocol("WM_DELETE_WINDOW", self.close)
        top = tk.Frame(win, bg=BG)
        top.pack(fill="x", pady=(0, 8))
        desk.label(top, "Recent conversations", MINT, 12, True).pack(side="left")
        self.scope = tk.StringVar(win, value="selected")
        self.scope_box = ttk.Combobox(top, state="readonly", width=17,
                                      values=["Selected account", "All accounts"])
        self.scope_box.current(0)
        self.scope_box.pack(side="right")
        self.scope_box.bind("<<ComboboxSelected>>", lambda _: self.refresh())
        search_bar = tk.Frame(win, bg=BG)
        search_bar.pack(fill="x", pady=(0, 8))
        desk.label(search_bar, "Filter", SUB, 9).pack(side="left", padx=(0, 8))
        self.query = tk.StringVar(win, value="")
        self.search_entry = ttk.Entry(search_bar, textvariable=self.query)
        self.search_entry.pack(side="left", fill="x", expand=True)
        self.query.trace_add("write", lambda *_: self.refresh())
        frame = tk.Frame(win, bg=TILE)
        frame.pack(fill="both", expand=True)
        cols = ("Account", "Conversation", "Workspace", "Updated")
        self.tree = ttk.Treeview(frame, columns=cols, show="headings", height=8,
                                 style="Orbit.Treeview", selectmode="browse")
        for col, width in zip(cols, (120, 260, 170, 96)):
            self.tree.heading(col, text=col, anchor="w")
            self.tree.column(col, width=width, minwidth=70)
        scroll = ttk.Scrollbar(frame, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Double-1>", lambda _: self.resume())
        self.tree.bind("<Return>", lambda _: self.resume())
        self.tree.bind("<<TreeviewSelect>>", lambda _: self.update_buttons())
        foot = tk.Frame(win, bg=BG)
        foot.pack(fill="x", pady=(10, 0))
        self.status = desk.label(foot, "", SUB, 9)
        self.status.pack(side="left", fill="x", expand=True)
        self.resume_btn = chip(tk, foot, "Resume in agy", self.resume, True)
        self.resume_btn.pack(side="right")
        self.copy_btn = chip(tk, foot, "Copy ID", self.copy_id)
        self.copy_btn.pack(side="right", padx=(0, 6))
        self.clear_btn = chip(tk, foot, "Clear", self.clear)
        self.clear_btn.pack(side="right", padx=(0, 6))
        chip(tk, foot, "Close", self.close).pack(side="right", padx=(0, 6))
        self.items = {}
        self.refresh()

    def current(self):
        sel = self.tree.selection()
        return self.items.get(sel[0]) if sel else None

    def update_buttons(self):
        item = self.current()
        state = "normal" if item and not self.panel.busy else "disabled"
        self.resume_btn.config(state=state)
        self.copy_btn.config(state="normal" if item else "disabled")
        has_clear = len(item["copies"]) == 1 if item else bool(self.panel.selected())
        self.clear_btn.config(state="normal" if has_clear and self.items else "disabled")

    def refresh(self):
        if not self.win.winfo_exists():
            return
        all_accounts = self.scope_box.current() == 1
        self.tree.configure(displaycolumns=("Account", "Conversation", "Workspace", "Updated")
                            if all_accounts else ("Conversation", "Workspace", "Updated"))
        selected = self.panel.selected()
        account_id = None if all_accounts else (selected["id"] if selected else -1)
        rows = self.panel.account_conversations(account_id)
        needle = self.query.get().strip().lower()
        prev = self.tree.selection()
        prev_key = prev[0] if prev else None
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self.items = {}
        now = int(time.time())
        for row in conversation_groups(rows, needle):
            if len(self.items) == 64:
                break
            title = row["title"] or row["conversation_id"][:12]
            folder = row["project_dir"] or ""
            iid = row["conversation_id"]
            self.items[iid] = row
            place = short(Path(folder).name if folder else "Home", 24)
            age_text = span(max(0, now - row["updated_at"])) + " ago"
            self.tree.insert("", "end", iid=iid, values=(
                (short(row["label"], 16) if len(row["copies"]) == 1
                 else f"{len(row['copies'])} accounts"), short(title, 38), place, age_text))
        if prev_key and prev_key in self.items:
            self.tree.selection_set(prev_key)
        elif self.items:
            first = next(iter(self.items))
            self.tree.selection_set(first)
        if not self.items:
            enabled = preference(self.panel.db, "save_conversations") == "yes"
            hint = "No matching conversations." if needle else (
                "No saved conversations yet." if enabled else
                "Enable in Settings to cache conversation headers from agy.")
            self.status.config(text=hint)
        else:
            self.status.config(text=f"{len(self.items)} conversation" + ("s" if len(self.items) != 1 else ""))
        self.update_buttons()

    def resume(self):
        item = self.current()
        if item:
            self.panel.resume_cached_conversation(item["conversation_id"])

    def copy_id(self):
        item = self.current()
        if item:
            self.win.clipboard_clear()
            self.win.clipboard_append(item["conversation_id"])
            self.status.config(text="Copied " + short(item["conversation_id"], 24))

    def clear(self):
        item = self.current()
        if item and len(item["copies"]) != 1:
            return
        row = self.panel.selected()
        target = item["account"] if item else (row["id"] if row else None)
        if target is not None:
            self.panel.clear_conversations(target)

    def close(self):
        if self.panel.conv_window is self:
            self.panel.conv_window = None
        if self.win.winfo_exists():
            self.win.destroy()


class AccountPanel:
    """One local directory shared by the CLI menu and the floating panel."""
    def __init__(self, tk, root, file):
        from tkinter import ttk
        self.tk, self.root = tk, root
        self.timer = self.editor = None
        self.rows = {}
        self.cli_email=None
        self.switch_target=None
        self.connection = open_directory(file)
        self.db = self.connection.__enter__()
        self.db.execute("PRAGMA busy_timeout=50")
        root.title("Orbit — Accounts")
        root.configure(bg=BG, padx=20, pady=15)
        root.minsize(930, 620)
        self.group=preference(self.db,"group") or "Gemini"
        self.chrome_labels=chrome.labels(chrome.profiles())
        self.usage_job=self.usage_poll=self.usage_path=self.resume_path=None
        self.conv_window=None
        self.conv_options=[]
        self.conv_context=None
        self.sort_col=None
        self.sort_desc=False
        self.active_tab="quota"
        self.agy=None
        self.quota=None
        self.busy=False
        self.watcher=None
        self.version=self.db.execute("PRAGMA data_version").fetchone()[0]
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Escape>", lambda _: self.close())
        root.bind("<Destroy>", self.destroyed)
        root.bind("<Map>", self.mapped)
        root.bind("<Unmap>", self.unmapped)
        head = tk.Frame(root, bg=BG)
        head.pack(fill="x")
        self.tips_enabled=preference(self.db,"hide_tips")!="yes"
        mark=tk.Canvas(head,width=36,height=36,highlightthickness=0,bg=BG)
        mark.pack(side="left",padx=(0,7))
        mark.create_oval(5,5,31,31,outline=MINT,width=2)
        mark.create_oval(14,14,22,22,fill=MINT,outline="")
        mark.create_oval(23,2,33,12,fill=MINT,outline=BG,width=2)
        desk.label(head,"Orbit",INK,16,True).pack(side="left")
        self.summary=desk.label(head,"",SUB,10)
        self.summary.pack(side="left",padx=13)
        settings=chip(tk,head,"Settings",self.options)
        settings.pack(side="right")
        add=chip(tk,head,"+ Add account",lambda: self.edit(None))
        add.pack(side="right",padx=7)
        batch=chip(tk,head,"Import list",self.batch)
        batch.pack(side="right")
        self.workspace_button=chip(tk,head,"Workspace",self.open_workspace)
        self.workspace_button.pack(side="right",padx=(0,7))
        self.pending=None
        self.review_button=chip(tk,head,"Review usage",self.review_pending)
        tools=tk.Frame(root,bg=BG)
        tools.pack(fill="x",pady=(15,9))
        desk.label(tools,"Model group",SUB,9).pack(side="left",padx=(0,10))
        self.group_box=ttk.Combobox(tools,state="readonly",width=20)
        self.group_box.pack(side="left")
        self.group_box.bind("<<ComboboxSelected>>",lambda _:self.set_group(self.group_box.get()))
        self.read_button=chip(tk,tools,"Check usage",self.read_usage)
        self.read_button.pack(side="right")
        self.review=desk.label(tools,"",SUB,9)
        self.review.pack(side="right",padx=14)

        # Reserve a stable footer so changing hints never shifts the account table.
        footer=tk.Frame(root,bg=BG)
        footer.pack(side="bottom",fill="x",pady=(10,0))
        self.more=menu=tk.Menu(footer,tearoff=0,bg=TILE,fg=INK,activebackground=MINT,
                               activeforeground=BG,relief="flat",bd=0,font=("DejaVu Sans",10))
        menu.add_command(label="Reload saved data",command=self.refresh)
        if isinstance(root,tk.Tk):
            menu.add_command(label="Open live CLI quota",command=self.show_usage)
        self.clear_index=menu.index("end")+1
        menu.add_command(label="Clear selected CLI report",command=self.clear_report)
        self.clear_conv_index=menu.index("end")+1
        menu.add_command(label="Clear selected conversations",command=self.clear_conversations)
        menu.add_separator()
        if isinstance(root,tk.Tk):
            menu.add_command(label="Minimize",command=root.iconify)
        menu.add_command(label="Close",command=self.close)
        def popup_menu():
            menu.tk_popup(more.winfo_rootx(),more.winfo_rooty()-menu.winfo_reqheight())
        more=chip(tk,footer,"More  ▴",popup_menu)
        more.pack(side="right")
        self.default_hint="Quota left / time to reset    ·    All times local    ·    Double-click an account to edit dates"
        self.note=tk.Label(footer,bg=BG,fg=MINT,anchor="w",justify="left",wraplength=815,
                           text=self.default_hint if self.tips_enabled else "",
                           font=("DejaVu Sans",9))
        self.note.pack(fill="x",side="left",expand=True)
        self.tip_label=desk.label(footer,"",SUB,9)
        self.tip_label.config(wraplength=775,justify="left")
        self.login_status=desk.label(footer,"",MINT,10,True)
        self.login_status.config(justify="left",wraplength=815)
        self.unlinked=tk.Frame(root,bg=TILE,padx=9,pady=6)
        self.link_button=chip(tk,self.unlinked,"Link reading",self.link_pending,True)
        self.link_button.pack(side="right")
        self.unlinked_text=tk.Label(self.unlinked,bg=TILE,fg=COLORS["soon"],justify="left",anchor="w")
        self.unlinked_text.pack(side="left",fill="x",expand=True)
        frame = self.table_frame = tk.Frame(root, bg=TILE)
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TCombobox",padding=5,borderwidth=0,arrowsize=13,
                        arrowcolor=SUB,background=desk.BLUE,lightcolor=desk.BLUE,darkcolor=desk.BLUE)
        style.configure("Vertical.TScrollbar",background=desk.BLUE,troughcolor=TILE,
                        bordercolor=TILE,arrowcolor=SUB,arrowsize=11,lightcolor=TILE,darkcolor=TILE)
        style.layout("Orbit.Treeview",[("Treeview.treearea",{"sticky":"nswe"})])
        style.configure("Orbit.Treeview", background=TILE, fieldbackground=TILE, foreground=INK,
                        rowheight=41, padding=0, borderwidth=0, font=("DejaVu Sans",10))
        style.map("Orbit.Treeview", background=[("selected", "#1c4947")],
                  foreground=[("selected", "#ffffff")])
        style.configure("Orbit.Treeview.Heading", foreground=SUB, background="#202f40",
                        font=("DejaVu Sans", 9, "bold"), padding=(6,8), relief="flat")
        style.map("Orbit.Treeview.Heading", background=[("active", "#233746")])
        columns = ["Account","Plan","Plan date","5-hour","Weekly","Last reading"]
        style.map("TCombobox",fieldbackground=[("disabled",TILE),("readonly","#273e4d")],
                  foreground=[("disabled",SUB),("readonly",INK)])
        style.configure("TEntry",fieldbackground=desk.BLUE,foreground=INK,insertcolor=INK,
                        padding=6,bordercolor=desk.BLUE,lightcolor=desk.BLUE,darkcolor=desk.BLUE)
        style.map("TEntry",fieldbackground=[("disabled",TILE),("readonly",TILE)],
                  foreground=[("disabled",SUB)],bordercolor=[("focus",MINT)])
        root.option_add("*Checkbutton.highlightBackground",BG)
        root.option_add("*Checkbutton.highlightColor",MINT)
        root.option_add("*Checkbutton.activeBackground",desk.BLUE)
        root.option_add("*Checkbutton.activeForeground",INK)
        root.option_add("*TCombobox*Listbox.background",TILE)
        root.option_add("*TCombobox*Listbox.foreground",INK)
        root.option_add("*TCombobox*Listbox.selectBackground",MINT)
        root.option_add("*TCombobox*Listbox.selectForeground",BG)
        self.list = ttk.Treeview(frame, columns=columns, show="headings", height=5,
                                 style="Orbit.Treeview", selectmode="browse")
        self.col_titles=dict(zip(columns,["Account","Plan","Plan date","5-hour quota","Weekly quota","Last checked"]))
        for col,width in zip(columns,[156,126,164,161,172,139]):
            self.list.heading(col, text=self.col_titles[col], anchor="w",
                              command=lambda c=col: self.sort_by(c))
            self.list.column(col, width=width, minwidth=90)
        self.list.tag_configure("recent", foreground=MINT)
        self.list.tag_configure("soon", foreground=COLORS["soon"])
        self.list.tag_configure("late", foreground=COLORS["late"])
        scroll = ttk.Scrollbar(frame, command=self.list.yview)
        def scroll_table(first,last):
            if float(first)>0 or float(last)<1:
                if not scroll.winfo_manager():
                    scroll.pack(side="right",fill="y",before=self.list)
            else:
                scroll.pack_forget()
            scroll.set(first,last)
        self.list.configure(yscrollcommand=scroll_table)
        self.list.pack(side="left", fill="both", expand=True)
        self.list.bind("<<TreeviewSelect>>", lambda _: self.describe())
        self.list.bind("<Double-1>", lambda _: self.check_in())
        self.list.bind("<Return>", lambda _: self.check_in())
        self.row_menu=tk.Menu(root,tearoff=0,bg=TILE,fg=INK,activebackground=MINT,
                              activeforeground=BG,relief="flat",bd=0,font=("DejaVu Sans",10))
        self.row_menu.add_command(label="Login",command=self.switch)
        self.row_menu.add_command(label="Check usage",command=self.read_usage)
        self.row_menu.add_command(label="Set dates",command=self.check_in)
        self.row_menu.add_command(label="Edit account",command=lambda: self.edit(self.selected()))
        self.row_menu.add_command(label="Open agy",command=self.open_agy)
        self.row_menu.add_separator()
        self.row_menu.add_command(label="Clear CLI report",command=self.clear_report)
        def show_row_menu(ev):
            iid=self.list.identify_row(ev.y)
            if iid:
                self.list.selection_set(iid)
                self.describe()
                self.row_menu.tk_popup(ev.x_root,ev.y_root)
        self.list.bind("<Button-3>",show_row_menu)
        root.bind("<Control-k>",lambda _: self.check_in())
        line = tk.Frame(root, bg=BG)
        self.switch_button=chip(tk,line,"Login",self.switch,True)
        self.switch_button.config(width=11)
        self.switch_button.pack(side="right",padx=(7,0))
        self.open_button=chip(tk,line,"Open agy",self.open_agy)
        self.open_button.pack(side="right",padx=(7,0))
        self.edit_button = chip(tk, line, "Edit account", lambda: self.edit(self.selected()))
        self.edit_button.pack(side="right",padx=(7,0))
        self.record_button=chip(tk,line,"Set dates",self.check_in)
        self.record_button.pack(side="right")
        self.title=desk.label(line,"",INK,11,True)
        self.title.pack(fill="x",expand=True,side="left")
        info=tk.Frame(root,bg=TILE,padx=14,pady=10)
        # Reserve the controls and details first. Scroll the table on short displays.
        info.pack(side="bottom",fill="x",pady=(3,0))
        line.pack(side="bottom",fill="x",pady=(12,6))
        frame.pack(fill="both",expand=True)
        self.facts=tk.Text(info,height=7,width=34,wrap="word",bg=TILE,fg=INK,
                           relief="flat",highlightthickness=0,bd=0,spacing3=3,
                           font=("DejaVu Sans",9),state="disabled",tabs=(101,))
        self.facts.pack(side="left",fill="y")
        tk.Frame(info,bg=desk.BLUE,width=1).pack(side="left",fill="y",padx=12)
        right_pane=tk.Frame(info,bg=TILE)
        right_pane.pack(side="left",fill="both",expand=True)
        tab_bar=tk.Frame(right_pane,bg=TILE)
        tab_bar.pack(fill="x",pady=(0,6))
        self.quota_tab_btn=chip(tk,tab_bar,"Quota",lambda: self.select_tab("quota"),True)
        self.quota_tab_btn.config(padx=10,pady=3)
        self.quota_tab_btn.pack(side="left")
        self.conv_tab_btn=chip(tk,tab_bar,"Conversations",lambda: self.select_tab("conversations"))
        self.conv_tab_btn.config(padx=10,pady=3)
        self.conv_tab_btn.pack(side="left",padx=(6,0))
        self.quota_tab=tk.Frame(right_pane,bg=TILE)
        self.detail=tk.Text(self.quota_tab,height=7,width=50,wrap="word",bg=TILE,fg=INK,
                            relief="flat",bd=0,highlightthickness=0,spacing3=3,
                            font=("DejaVu Sans",9),state="disabled",tabs=(175,290))
        detailbar=ttk.Scrollbar(self.quota_tab,command=self.detail.yview)
        def scroll_details(first,last):
            if float(first)>0 or float(last)<1:
                if not detailbar.winfo_manager():
                    detailbar.pack(side="right",fill="y",before=self.detail)
            else:
                detailbar.pack_forget()
            detailbar.set(first,last)
        self.detail.config(yscrollcommand=scroll_details)
        self.detail.pack(fill="both",expand=True)
        self.conv_tab=tk.Frame(right_pane,bg=TILE)
        desk.label(self.conv_tab,"Recent agy threads for this account",SUB,9).pack(anchor="w",pady=(2,6))
        self.conv_box=ttk.Combobox(self.conv_tab,state="readonly",width=42,height=8)
        self.conv_box.pack(fill="x",pady=(0,8))
        conv_actions=tk.Frame(self.conv_tab,bg=TILE)
        conv_actions.pack(fill="x")
        self.resume_button=chip(tk,conv_actions,"Resume",self.resume_selected,True)
        self.resume_button.config(width=9)
        self.resume_button.pack(side="left")
        self.detach_button=chip(tk,conv_actions,"Detach ↗",self.detach_conversations)
        self.detach_button.pack(side="left",padx=(7,0))
        self.quota_tab.pack(fill="both",expand=True)
        for view in (self.detail,self.facts):
            for tag,color in COLORS.items():
                view.tag_configure(tag,foreground=color)
            view.tag_configure("accent",foreground=MINT,font=("DejaVu Sans",9,"bold"),spacing3=6)
        self.tip(self.title,lambda: self.selected()["email"] if self.selected() else "Choose Add account or Import list to get started.")
        self.tip(settings,"Change login, usage and help settings.")
        self.tip(add,"Save one account. You can set its dates and Chrome profile later.")
        self.tip(batch,"Paste several email addresses. Existing accounts keep their settings.")
        self.tip(self.group_box,"Compare this model group’s 5-hour and weekly limits across accounts.")
        self.tip(self.read_button,"Check the signed-in Antigravity CLI account, even if a different row is selected.")
        self.tip(self.review,"Dates include plan changes and session deadlines. Reports expire after an hour or a reset.")
        self.tip(self.list,"Quota shows how much is left and how long until it resets. Double-click to edit dates.")
        self.tip(self.switch_button,"Sign out of the Antigravity CLI and sign in with Google, or skip if already active.")
        self.tip(self.edit_button,"Change the account label or Chrome profile.")
        self.tip(self.record_button,"Set a plan date or sign-in deadline. Press Ctrl+K to open.")
        self.tip(self.open_button,"Open agy in a terminal using its current sign-in. Closing Orbit leaves it running.")
        self.tip(self.conv_box,"Recent conversation headers cached from the agy status line for this account.")
        self.tip(self.resume_button,"Open this conversation with agy --resume in a terminal. Uses agy's current sign-in.")
        self.tip(self.detach_button,"Open a floating conversation selector window with search and account filtering.")
        self.tip(self.workspace_button,"Start local Orbit Workspace (127.0.0.1:4780) and open it in your browser.")
        self.tip(more,"Reload saved data, view or clear CLI reports, or close Orbit.")
        self.refresh()

    def tip(self,widget,message):
        def enter(_):
            if not self.tips_enabled or self.busy or self.usage_job is not None:
                return
            self.tip_label.config(text=message() if callable(message) else message)
            self.tip_label.place(x=0,rely=.5,anchor="w",relwidth=1,width=-95,relheight=1)
        for event in ("<Enter>","<FocusIn>"):
            widget.bind(event,enter,add="+")
        for event in ("<Leave>","<FocusOut>","<ButtonPress>","<KeyPress>","<Unmap>"):
            widget.bind(event,lambda _:self.tip_label.place_forget(),add="+")

    def select_tab(self, name):
        self.active_tab = name
        if name == "conversations":
            self.quota_tab.pack_forget()
            self.conv_tab.pack(fill="both", expand=True)
            self.quota_tab_btn.config(bg=desk.BLUE, fg=INK, font=("DejaVu Sans", 9, "normal"))
            self.conv_tab_btn.config(bg=MINT, fg=BG, font=("DejaVu Sans", 9, "bold"))
        else:
            self.conv_tab.pack_forget()
            self.quota_tab.pack(fill="both", expand=True)
            self.quota_tab_btn.config(bg=MINT, fg=BG, font=("DejaVu Sans", 9, "bold"))
            self.conv_tab_btn.config(bg=desk.BLUE, fg=INK, font=("DejaVu Sans", 9, "normal"))

    def sort_by(self, col):
        if self.sort_col == col:
            self.sort_desc = not self.sort_desc
        else:
            self.sort_col = col
            self.sort_desc = False
        for c, title in self.col_titles.items():
            mark = (" ▾" if self.sort_desc else " ▴") if c == self.sort_col else ""
            self.list.heading(c, text=title + mark)
        self.refresh()

    def set_group(self,name):
        self.group=name
        prefer(self.db,"group",name)
        self.refresh()

    def check_in(self):
        row=self.selected()
        if row:
            self.form=desk.CheckIn(self,row)

    def discard_pending(self):
        self.pending=None
        self.review_button.pack_forget()
        self.unlinked.pack_forget()

    def show_pending(self,row):
        if not self.pending:
            return
        (email, rows), captured=self.pending
        now=int(time.time())
        groups=desk.by_group(rows)
        group=self.group if self.group in groups else next(iter(groups),None)
        if group:
            summary=short(group,18)+"    "+"    ".join(
                period+"  "+desk.display(groups[group].get(period),captured,now)
                for period in desk.WINDOWS)
        else:
            summary=short(desk.quota_line(*rows[0],captured,now),65)
        self.unlinked_text.config(text="Unlinked CLI usage    /    "+(short(email,44) if email else "No email reported")+"\n"+summary)
        eligible=bool(row) and (not email or row["email"].lower()==email)
        self.link_button.config(text="Link to "+short(row["email"],31) if eligible else "Select matching account",
                                state="normal" if eligible else "disabled")
        self.unlinked.pack(before=self.table_frame,fill="x",pady=(0,6))

    def link_pending(self):
        if not self.pending:
            return
        row=self.selected()
        if not row:
            return
        report,captured=self.pending
        try:
            status_feed.save_usage(self.db,row["id"],report,captured)
        except (ValueError,sqlite3.Error) as exc:
            self.note.config(text=str(exc))
            return
        self.discard_pending()
        self.refresh()
        self.note.config(text="Linked CLI usage to "+row["email"])

    def review_pending(self):
        if self.pending:
            report, captured=self.pending
            self.discard_pending()
            self.preview=desk.preview(self,report,captured,status_feed.save_usage)

    def read_usage(self, switched_path=None):
        from tkinter import messagebox
        if self.usage_job is not None or self.busy:
            return
        found=switched_path or self.agy or shutil.which("agy")
        if not found or not os.path.isabs(found) or not os.path.isfile(found) or not os.access(found,os.X_OK):
            self.note.config(text="Install official agy 1.5.22+ or set --agy /absolute/path/to/agy.")
            return
        if os.environ.get("GEMINI_API_KEY") or os.environ.get("AGY_ADC_AUTH","").lower() in ("true","1"):
            self.note.config(text="Use a shell without API key or ADC overrides for account usage.")
            return
        path=os.path.realpath(found)
        if switched_path is not None and path != switched_path:
            return
        if switched_path is None and self.usage_path != path:
            if not messagebox.askokcancel("Read current Antigravity quota?",
                    "Check CLI identity before and after agy usage --json? This may contact Google. "
                    "Unique email matches save automatically. Verify the official agy path and version 1.5.22 or later. "
                    "Orbit will remember the path until you close this window.\n\n"+path,parent=self.root):
                return
            self.usage_path=path
        self.after_switch = switched_path is not None
        self.read_path=path
        self.before_email=None
        self.discard_pending()
        self.usage_tmp=None
        self.usage_out=None
        try:
            self.usage_tmp=tempfile.TemporaryDirectory(prefix="orbit-read-")
            self.usage_out=tempfile.TemporaryFile(dir=self.usage_tmp.name)
            self.launch_read("before")
        except OSError:
            self.release_usage()
            self.note.config(text="Could not start agy. Check the executable path.")
            return
        self.tip_label.place_forget()
        self.read_button.config(state="disabled",text="Checking…")
        self.switch_button.config(state="disabled")
        self.note.config(text="Reading current CLI usage. No account changes.")
        self.poll_usage()

    def launch_read(self,phase):
        self.read_phase=phase
        self.usage_out.seek(0)
        self.usage_out.truncate()
        args=["usage","--json"] if phase=="usage" else ["login","--status"]
        self.usage_job=subprocess.Popen([self.read_path,*args],cwd=self.usage_tmp.name,
                stdin=subprocess.DEVNULL,stdout=self.usage_out,stderr=subprocess.DEVNULL,
                env=dict(os.environ,NO_COLOR="1"))
        self.usage_deadline=time.monotonic()+(30 if phase=="usage" else 8)

    def release_usage(self):
        if self.usage_poll is not None:
            self.root.after_cancel(self.usage_poll)
            self.usage_poll=None
        if self.usage_job is not None:
            if self.usage_job.poll() is None:
                self.usage_job.kill()
                self.usage_job.wait()
            self.usage_job=None
        if self.usage_out is not None:
            self.usage_out.close()
        if self.usage_tmp is not None:
            self.usage_tmp.cleanup()

    def poll_usage(self):
        # Tk stays responsive. A new poll owns the job only while it is pending.
        self.usage_poll=None
        job=self.usage_job
        try:
            if job.poll() is None and time.monotonic()<self.usage_deadline and os.fstat(
                    self.usage_out.fileno()).st_size<=status_feed.MAX_INPUT:
                self.usage_poll=self.root.after(120,self.poll_usage)
                return
            if job.returncode is None:
                raise ValueError
            self.usage_out.seek(0)
            raw=self.usage_out.read(status_feed.MAX_INPUT+1)
            if len(raw)>status_feed.MAX_INPUT:
                raise ValueError
            if self.read_phase=="before":
                self.before_email=status_feed.status_email(raw) if job.returncode==0 else None
                self.launch_read("usage")
                self.usage_poll=self.root.after(60,self.poll_usage)
                return
            if self.read_phase=="usage":
                if job.returncode!=0:
                    raise ValueError
                self.read_time=int(time.time())
                payload=json.loads(raw)
                self.read_report=status_feed.usage_report(payload,self.read_time)
                self.read_tier=status_feed.usage_tier(payload)
                self.launch_read("after")
                self.usage_poll=self.root.after(60,self.poll_usage)
                return
            captured=self.read_time
            after=status_feed.status_email(raw) if job.returncode==0 else None
            self.cli_email=after or (self.cli_email if self.after_switch else None)
            try:
                report=status_feed.attributed(self.read_report,self.before_email,after)
            except ValueError:
                self.note.config(text="Conflicting CLI identities. Reading discarded. Verify sign-in.")
                return
        except (ValueError,RecursionError,TypeError,OSError):
            self.note.config(text="No usable report. Check agy usage --json with agy 1.5.22+. Previous readings kept.")
            return
        finally:
            if self.usage_poll is None:
                self.release_usage()
                self.read_button.config(state="normal",text="Check usage")
                self.refresh()
        try:
            key = status_feed.save_usage(self.db, None, report, captured,self.read_tier)
        except (ValueError, sqlite3.Error) as exc:
            self.note.config(text=str(exc))
            return
        if key is not None:
            self.refresh()
            if self.after_switch and self.switch_target and report[0]!=self.switch_target.lower():
                self.note.config(text="Different account signed in. Updated "+report[0]+" instead of "+self.switch_target)
            else:
                self.note.config(text="Updated usage for "+report[0])
            return
        self.pending=(report,captured)
        if self.after_switch:
            self.review_button.pack(side="right",padx=4)
            self.show_pending(self.selected())
            self.note.config(text="Check the CLI email before linking. Choose Review usage to see all limits.")
        else:
            self.note.config(text="")
            self.review_pending()

    def show_usage(self):
        from tkinter import messagebox
        if self.quota and self.quota.root.winfo_exists():
            self.quota.root.deiconify()
            self.quota.root.lift()
            return
        found=self.agy or shutil.which("agy")
        if not found or not os.path.isabs(found) or not os.path.isfile(found) or not os.access(found,os.X_OK):
            self.note.config(text="Set --agy to the absolute path of the official CLI.")
            return
        path=os.path.realpath(found)
        if not messagebox.askokcancel("Current agy quota",
                f"Show usage for the signed-in CLI, independent of row selection?\n\nVerify this official executable first.\n{path}",parent=self.root):
            return
        self.scratch=tempfile.TemporaryDirectory(prefix="orbit-")
        win=self.tk.Toplevel(self.root)
        self.quota=Overlay(self.tk,win,path,self.scratch.name)
        self.quota.accounts_button.pack_forget()
        win.bind("<Destroy>",self.usage_closed)

    def usage_closed(self,event):
        if self.quota and event.widget==self.quota.root:
            self.scratch.cleanup()
            self.quota=None

    def batch(self):
        tk=self.tk
        win=tk.Toplevel(self.root)
        win.title("Import accounts")
        win.bind("<Escape>",lambda _:win.destroy())
        win.transient(self.root)
        win.configure(bg=BG,padx=16,pady=14)
        tk.Label(win,text="Paste emails separated by spaces, commas or lines.\nExisting labels and dates are preserved.",
                 justify="left",bg=BG,fg=INK).pack(anchor="w",pady=(0,8))
        box=tk.Text(win,height=10,width=48,bg=TILE,fg=INK,insertbackground=INK)
        box.pack()
        error=tk.Label(win,bg=BG,fg=COLORS["late"])
        error.pack()
        def submit():
            try:
                n=bulk(self.db,box.get("1.0","end"))
            except (ValueError,sqlite3.Error) as exc:
                error.config(text=str(exc))
                return
            win.destroy()
            self.refresh()
            self.note.config(text=f"Added {n} account"+("s" if n!=1 else "")+". Existing entries kept.")
        chip(tk,win,"Import",submit,True).pack(side="right")
        chip(tk,win,"Cancel",win.destroy).pack(side="right",padx=8)
        desk.grab(win)
        box.focus_set()

    def options(self):
        tk=self.tk
        win=tk.Toplevel(self.root)
        win.title("Orbit settings")
        win.bind("<Escape>",lambda _:win.destroy())
        win.transient(self.root)
        win.configure(bg=BG,padx=18,pady=14)
        def toggle(title,key):
            v=tk.BooleanVar(value=preference(self.db,key)=="yes")
            tk.Checkbutton(win,variable=v,text=title,bg=BG,fg=INK,selectcolor=TILE,
                           command=lambda: prefer(self.db,key,"yes" if v.get() else "")).pack(anchor="w")
        def section(title):
            desk.label(win,title,MINT,10,True).pack(anchor="w",pady=(10,4))
        section("Panel")
        tips=tk.BooleanVar(win,value=self.tips_enabled)
        def set_tips():
            self.tips_enabled=tips.get()
            prefer(self.db,"hide_tips","" if tips.get() else "yes")
            self.tip_label.place_forget()
            if not tips.get() and self.note["text"]==self.default_hint:
                self.note.config(text="")
            if tips.get() and not self.note["text"]:
                self.note.config(text=self.default_hint)
        self.tips_check=tk.Checkbutton(win,text="Show tips in the bottom bar",variable=tips,
                            bg=BG,fg=INK,selectcolor=TILE,command=set_tips)
        self.tips_check.pack(anchor="w")
        section("Login")
        toggle("Use a regular Chrome window and leave it open", "regular_window")
        toggle("Save new Google accounts after a confirmed CLI login", "discover_login")
        toggle("Check usage after login (requires agy 1.5.22 or later)", "read_after_switch")
        desk.label(win,"The same CLI can contact Google once to check your quota.",SUB,9).pack(anchor="w",pady=(3,5))
        def reset():
            prefer(self.db,"approved","")
            self.note.config(text="Orbit will ask before your next login.")
            win.destroy()
        login_actions=tk.Frame(win,bg=BG)
        login_actions.pack(anchor="w",pady=(5,7))
        chip(tk,login_actions,"Ask before every login",reset).pack(side="left")
        chip(tk,login_actions,"Match Chrome profiles",self.match_chrome_profiles).pack(side="left",padx=(8,0))
        section("Automatic usage updates")
        toggle("Save new Google accounts reported by the agy status line","auto")
        toggle("Remember recent conversation headers from the agy status line","save_conversations")
        desk.label(win,"Saves up to 8 recent titles, IDs and workspace paths per account. Never reads transcripts.",SUB,9).pack(anchor="w",pady=(2,4))
        desk.label(win,"Orbit saves email addresses on this device without encryption.",SUB,9).pack(anchor="w",pady=(1,5))
        setup=desk.label(win,"Antigravity CLI status line",INK,10,True)
        setup.pack(anchor="w",pady=(6,4))
        path = feed_path()
        desk.label(win,"Connect once to update matching accounts while you use agy.\n"
                   "The panel can be closed. Restart agy after changing this setting.",SUB,9).pack(anchor="w")
        def update_connection():
            try:
                _, config = feed_settings(path)
                if "statusLine" not in config:
                    connect = True
                elif config["statusLine"] == status_config()["statusLine"]:
                    connect = False
                else:
                    raise ValueError
            except (ValueError,OSError,RecursionError):
                action.config(text="Existing or unsupported settings kept",state="disabled")
                return
            action.config(text="Connect agy" if connect else "Disconnect agy",
                          command=lambda: change_connection(connect))
        def change_connection(connect):
            from tkinter import messagebox
            prompt = ("Allow agy to run Orbit's local status helper for CLI updates? "
                      "It receives session metadata and saves account activity, tier and quota."
                      if connect else "Remove Orbit's status line from agy settings?")
            if not messagebox.askokcancel("Antigravity CLI settings",
                    prompt+"\n\n"+str(path)+"\n\n"+status_config()["statusLine"]["command"],parent=win):
                return
            try:
                configure_feed(path,connect)
            except (ValueError,OSError,RecursionError):
                setup.config(text="Could not change settings. Check the file.",fg=COLORS["soon"])
            else:
                setup.config(text="Connected. Restart agy." if connect else "Disconnected. Restart agy.")
            update_connection()
        action=chip(tk,win,"Connect agy",lambda: None,True)
        action.pack(anchor="w",pady=(8,0))
        update_connection()
        def copy_setup():
            win.clipboard_clear()
            win.clipboard_append(json.dumps(status_config(),indent=2))
            setup.config(text="Copied. Keep Orbit open while pasting.")
        chip(tk,win,"Copy status line JSON",copy_setup).pack(anchor="w",pady=8)
        extras = tk.Frame(win, bg=BG)
        extras.pack(anchor="w", pady=(2, 6))
        def toggle_indicators():
            from tkinter import messagebox
            try:
                _, cfg = feed_settings(path)
                enable = cfg.get("usageIndicators") != USAGE_INDICATORS
            except (ValueError, OSError, RecursionError):
                setup.config(text="Could not read agy settings.", fg=COLORS["soon"])
                return
            msg = ("Enable agy's built-in usage indicators (context, quota, reset)?"
                   if enable else "Remove Orbit's usageIndicators setting from agy?")
            if not messagebox.askokcancel("Antigravity CLI settings", msg + "\n\n" + str(path), parent=win):
                return
            try:
                configure_indicators(path, enable)
            except (ValueError, OSError, RecursionError):
                setup.config(text="Could not update usageIndicators.", fg=COLORS["soon"])
            else:
                setup.config(text="Usage indicators updated. Restart agy.")
                refresh_extras()
        def toggle_title():
            from tkinter import messagebox
            try:
                _, cfg = feed_settings(path)
                enable = "title" not in cfg
            except (ValueError, OSError, RecursionError):
                setup.config(text="Could not read agy settings.", fg=COLORS["soon"])
                return
            msg = ("Show Orbit account label and agent state in the terminal title?"
                   if enable else "Remove Orbit's terminal title helper from agy?")
            if not messagebox.askokcancel("Antigravity CLI settings",
                    msg + "\n\n" + str(path) + "\n\n" + title_config()["title"]["command"], parent=win):
                return
            try:
                configure_title(path, enable)
            except (ValueError, OSError, RecursionError):
                setup.config(text="Could not update terminal title setting.", fg=COLORS["soon"])
            else:
                setup.config(text="Terminal title updated. Restart agy.")
                refresh_extras()
        hpath = hook_path()
        def toggle_notify():
            from tkinter import messagebox
            try:
                _, hcfg = feed_settings(hpath)
                stops = (hcfg.get("hooks") or {}).get("Stop") or []
                enable = {"hooks": [hook_config()]} not in stops
            except (ValueError, OSError, RecursionError):
                setup.config(text="Could not read hooks.json.", fg=COLORS["soon"])
                return
            msg = ("Enable Linux desktop notifications when an agy turn finishes?"
                   if enable else "Remove Orbit's notification hook from hooks.json?")
            if not messagebox.askokcancel("Antigravity hooks",
                    msg + "\n\n" + str(hpath) + "\n\n" + hook_config()["command"], parent=win):
                return
            try:
                configure_hook(hpath, enable)
            except (ValueError, OSError, RecursionError):
                setup.config(text="Could not update hooks.json.", fg=COLORS["soon"])
            else:
                setup.config(text="Notification hook updated.")
                refresh_extras()
        ind_btn = chip(tk, extras, "Usage indicators", toggle_indicators)
        ind_btn.pack(side="left")
        title_btn = chip(tk, extras, "Terminal title", toggle_title)
        title_btn.pack(side="left", padx=(6, 0))
        notify_btn = chip(tk, extras, "Desktop alerts", toggle_notify)
        notify_btn.pack(side="left", padx=(6, 0))
        def refresh_extras():
            try:
                _, cfg = feed_settings(path)
                ind_on = cfg.get("usageIndicators") == USAGE_INDICATORS
                ind_btn.config(text="Hide agy indicators" if ind_on else "Show agy indicators", state="normal")
                if "title" not in cfg:
                    title_btn.config(text="Connect title", state="normal")
                elif cfg["title"] == title_config()["title"]:
                    title_btn.config(text="Disconnect title", state="normal")
                else:
                    title_btn.config(text="Custom title kept", state="disabled")
            except (ValueError, OSError, RecursionError):
                ind_btn.config(state="disabled")
                title_btn.config(state="disabled")
            try:
                _, hcfg = feed_settings(hpath)
                stops = (hcfg.get("hooks") or {}).get("Stop") or []
                on = {"hooks": [hook_config()]} in stops
                notify_btn.config(text="Disable alerts" if on else "Enable alerts", state="normal")
            except (ValueError, OSError, RecursionError):
                notify_btn.config(state="disabled")
        refresh_extras()
        chip(tk,win,"Done",win.destroy,True).pack(side="right")
        desk.grab(win)

    def match_chrome_profiles(self):
        ids=chrome.profiles()
        self.chrome_labels=chrome.labels(ids)
        updates=[]
        for row in self.rows.values():
            if not row["chrome_profile"]:
                found=chrome.match_profile(row["email"],ids)
                if found:
                    updates.append((found,row["id"]))
        if updates:
            try:
                with self.db:
                    self.db.executemany("UPDATE accounts SET chrome_profile=? WHERE id=? AND chrome_profile IS NULL",updates)
            except sqlite3.Error:
                self.note.config(text="Could not save matched Chrome profiles.")
                return
            self.refresh()
            self.note.config(text=f"Matched {len(updates)} account"+("s" if len(updates)!=1 else "")+" to Chrome profiles.")
        else:
            self.note.config(text="No new Chrome profile matches found.")

    def account_conversations(self, account_id=None):
        sql = ("SELECT c.account, c.conversation_id, c.title, c.project_dir, c.updated_at, "
               "a.label, a.email FROM conversations c JOIN accounts a ON a.id=c.account ")
        if account_id is not None:
            return self.db.execute(sql + "WHERE c.account=? ORDER BY c.updated_at DESC, c.conversation_id ASC LIMIT ?",
                                   (account_id, status_feed.MAX_CONVERSATIONS)).fetchall()
        return self.db.execute(sql + "ORDER BY c.updated_at DESC, c.conversation_id ASC, c.account ASC").fetchall()

    def render_conversations(self, row):
        prev_cid = None
        if self.conv_context == (row["id"] if row else None) and self.conv_options:
            idx = self.conv_box.current()
            if 0 <= idx < len(self.conv_options):
                prev_cid = self.conv_options[idx]["conversation_id"]
        self.conv_options = []
        self.conv_context = row["id"] if row else None
        if not row:
            self.conv_box.config(values=[], state="disabled")
            self.conv_box.set("Select an account")
            self.resume_button.config(state="disabled")
            self.more.entryconfigure(self.clear_conv_index, state="disabled")
            if self.conv_window and self.conv_window.win.winfo_exists():
                self.conv_window.refresh()
            return
        rows = self.account_conversations(row["id"])
        self.conv_options = list(rows)
        if hasattr(self, "conv_tab_btn"):
            self.conv_tab_btn.config(text=f"Conversations ({len(rows)})" if rows else "Conversations")
        self.more.entryconfigure(self.clear_conv_index, state="normal" if rows else "disabled")
        if not rows:
            enabled = preference(self.db, "save_conversations") == "yes"
            self.conv_box.config(values=[], state="disabled")
            self.conv_box.set("No saved conversations for this account" if enabled else
                              "Enable in Settings to cache conversation headers")
            self.resume_button.config(state="disabled")
        else:
            now = int(time.time())
            labels = []
            selected_index = 0
            for i, item in enumerate(rows):
                if item["conversation_id"] == prev_cid:
                    selected_index = i
                title = item["title"] or item["conversation_id"][:12]
                place = Path(item["project_dir"]).name if item["project_dir"] else "Home"
                labels.append(f"{short(title, 30)}   ·   {short(place, 16)}   ·   {span(max(0, now - item['updated_at']))} ago")
            self.conv_box.config(values=labels, state="readonly")
            self.conv_box.current(selected_index)
            self.resume_button.config(state="normal" if not self.busy else "disabled")
        if self.conv_window and self.conv_window.win.winfo_exists():
            self.conv_window.refresh()

    def ensure_agy(self, title, prompt):
        from tkinter import messagebox
        found = self.agy or shutil.which("agy")
        if not found or not os.path.isabs(found) or not os.path.isfile(found) or not os.access(found, os.X_OK):
            self.note.config(text="Install official agy or set --agy /absolute/path/to/agy.")
            return None
        path = os.path.realpath(found)
        if path != self.usage_path and path != self.resume_path:
            if not messagebox.askokcancel(
                title,
                prompt + " Orbit will remember this path until you close the window.\n\n" + path,
                parent=self.root,
            ):
                return None
            self.resume_path = path
        return path

    def open_agy(self):
        if self.busy:
            return
        path = self.ensure_agy(
            "Open Antigravity CLI?",
            "Open agy in a terminal? The CLI uses its current sign-in.",
        )
        if not path:
            return
        try:
            launcher.launch(launcher.command(path, True))
            self.note.config(text="Opened agy in a terminal. Uses agy's current sign-in.")
        except (OSError, ValueError, subprocess.SubprocessError):
            self.note.config(text="Could not open agy. Check the executable and your terminal emulator.")

    def open_workspace(self):
        if self.busy:
            return
        url = f"http://127.0.0.1:{WORKSPACE_PORT}/"
        try:
            if not workspace_listening(WORKSPACE_PORT):
                daemon = Path(__file__).resolve().with_name("orbitd.py")
                if not daemon.is_file():
                    self.note.config(text="Workspace daemon (orbitd.py) is not installed in this folder.")
                    return
                launcher.launch([sys.executable, "-I", str(daemon), "--port", str(WORKSPACE_PORT)])
                deadline = time.monotonic() + 2.0
                ready = False
                while time.monotonic() < deadline:
                    if workspace_listening(WORKSPACE_PORT):
                        ready = True
                        break
                    time.sleep(0.1)
                if not ready:
                    self.note.config(text=f"Could not start Orbit Workspace on 127.0.0.1:{WORKSPACE_PORT}.")
                    return
            open_workspace_url(url)
            self.note.config(text=f"Opened Orbit Workspace at {url} (local only).")
        except (OSError, ValueError, subprocess.SubprocessError):
            self.note.config(text="Could not open Orbit Workspace. Check orbitd.py and your browser.")

    def resume_selected(self):
        index = self.conv_box.current()
        if self.busy or not (0 <= index < len(self.conv_options)):
            return
        item = self.conv_options[index]
        self.resume_cached_conversation(item["conversation_id"])

    def resume_cached_conversation(self, cid):
        copies = self.db.execute(
            "SELECT c.conversation_id,c.title,c.project_dir,a.email FROM conversations c "
            "JOIN accounts a ON a.id=c.account WHERE c.conversation_id=? "
            "ORDER BY c.updated_at DESC, c.account ASC", (cid,),
        ).fetchall()
        if not copies:
            return
        if len(copies) == 1:
            item = copies[0]
        else:
            active = (self.cli_email or "").lower()
            item = next((row for row in copies if active == row["email"].lower()), None)
            if item is None:
                self.note.config(text="Resume unavailable: the signed-in agy account has no confirmed copy.")
                return
        self.resume_conversation(item["conversation_id"], item["project_dir"], item["title"], item["email"])

    def resume_conversation(self, cid, project_dir, title="", account_email=None):
        from tkinter import messagebox
        if self.busy:
            return
        active = self.active_email(int(time.time()))
        if account_email and active and active != account_email.lower():
            if not messagebox.askyesno(
                "Different agy account active",
                f"agy is currently active as {active}, not {account_email}.\n\n"
                "Resume this conversation anyway using agy's current sign-in?",
                parent=self.root,
            ):
                self.note.config(text="Resume canceled. Switch to " + account_email + " first.")
                return
        path = self.ensure_agy(
            "Resume conversation in agy?",
            "Open this conversation in a terminal using agy --resume? The CLI uses its current sign-in.",
        )
        if not path:
            return
        try:
            launcher.launch(launcher.resume_command(path, cid), cwd=project_dir)
            self.note.config(text="Resumed " + short(title or cid[:12], 32) + " in agy. Uses agy's current sign-in.")
        except (OSError, ValueError, subprocess.SubprocessError):
            self.note.config(text="Could not resume conversation. Check agy and your terminal emulator.")

    def detach_conversations(self):
        if self.conv_window and self.conv_window.win.winfo_exists():
            self.conv_window.win.deiconify()
            self.conv_window.win.lift()
            self.conv_window.refresh()
            return
        self.conv_window = ConversationSelector(self)

    def clear_conversations(self, account_id=None):
        row = self.selected() if account_id is None else self.rows.get(str(account_id))
        target = row["id"] if row else account_id
        if target is None:
            return
        with self.db:
            self.db.execute("DELETE FROM conversations WHERE account=?", (target,))
        self.refresh()
        label = row["email"] if row else "account"
        self.note.config(text="Cleared saved conversations for " + label)

    def switch(self):
        row=self.selected()
        if self.busy or self.usage_job is not None or not row:
            return
        if os.environ.get("GEMINI_API_KEY") or os.environ.get("AGY_ADC_AUTH","").lower() in ("true","1"):
            self.note.config(text="Use a shell without API key or ADC overrides.")
            return
        found=self.agy or shutil.which("agy")
        if not found or not os.path.isabs(found) or not os.path.isfile(found) or not os.access(found,os.X_OK):
            self.note.config(text="Official agy executable missing. Set --agy /absolute/path/to/agy.")
            return
        path=os.path.realpath(found)
        target=row["email"]
        profile=row["chrome_profile"]
        route=None
        approval=path
        extra=""
        if profile:
            browser=shutil.which("google-chrome") or shutil.which("google-chrome-stable")
            if not browser or not os.path.isabs(browser) or profile not in chrome.profiles():
                self.note.config(text="Chrome or profile missing. Check Edit account. Sign-in unchanged.")
                return
            route=(browser,profile)
            approval=json.dumps([path,browser])
            extra="\nChrome: "+chrome.labels([profile])[profile]+"\n"+browser
        if preference(self.db,"approved")==approval:
            self.start_switch(path,target,route)
            return
        tk=self.tk
        win=tk.Toplevel(self.root)
        win.transient(self.root)
        win.configure(bg=BG,padx=18,pady=14)
        win.title("Log in to Antigravity CLI")
        tk.Label(win,text=f"Choose {target} when Google opens.\n\nOrbit will sign out of the current Antigravity CLI account first. Save your work before continuing.\n\nIf you cancel in the browser, you may stay signed out.\n\nCheck the CLI path before continuing.\n{path}{extra}",
                 wraplength=440,justify="left",bg=BG,fg=INK).pack(anchor="w")
        remember=tk.BooleanVar(value=False)
        tk.Checkbutton(win,variable=remember,text="Don’t ask again for these paths",
                       bg=BG,fg=INK,selectcolor=TILE).pack(anchor="w",pady=10)
        def confirm():
            if remember.get():
                prefer(self.db,"approved",approval)
            win.destroy()
            self.start_switch(path,target,route)
        chip(tk,win,"Continue",confirm,True).pack(side="right")
        chip(tk,win,"Cancel",win.destroy).pack(side="right",padx=8)
        win.bind("<Escape>",lambda _:win.destroy())
        desk.grab(win)

    def start_switch(self,path,target,route=None):
        import queue, threading
        results=queue.Queue()
        self.discard_pending()
        self.busy=True
        self.open_button.config(state="disabled")
        self.cli_email=None
        self.switch_target=target
        identity={"manage":preference(self.db,"regular_window")!="yes","target":target}
        row=self.selected()
        profile="Chrome · "+chrome.labels([route[1]])[route[1]] if route else "System browser"
        label=short(row["label"],24) if row else ""
        self.tip_label.place_forget()
        self.note.pack_forget()
        self.login_status.config(text=f"Choose {target} in Google    ·    {label}    ·    {profile}")
        self.login_status.pack(side="left",fill="x",expand=True)
        self.read_button.config(state="disabled")
        self.switch_button.config(state="disabled",text="Signing in…")
        def worker():
            try:
                results.put(panel_switch(path,route,identity))
            except ValueError as exc:
                results.put(str(exc))
            except (OSError,subprocess.TimeoutExpired):
                results.put("CLI interrupted or timed out. Check sign-in before retrying.")
        def check():
            try:
                message=results.get_nowait()
            except queue.Empty:
                self.root.after(100,check)
                return
            self.login_status.pack_forget()
            self.note.pack(fill="x",side="left",expand=True)
            self.busy=False
            already=message==ALREADY_SIGNED_IN
            success=message in (SWITCH_OK,ALREADY_SIGNED_IN)
            if already:
                self.cli_email=identity.get("email") or target.lower()
                message="Already signed in as "+self.cli_email+". No browser needed."
            elif success:
                self.cli_email=identity.get("email")
                if self.cli_email:
                    message="CLI signed in as "+self.cli_email
                    if preference(self.db,"discover_login")=="yes":
                        try:
                            with self.db:
                                self.db.execute("""INSERT OR IGNORE INTO accounts(label,email,kind)
                                  SELECT ?,?,'g' WHERE NOT EXISTS
                                  (SELECT 1 FROM accounts WHERE email=?)""",
                                  (self.cli_email.split("@")[0][:48],self.cli_email,self.cli_email))
                        except sqlite3.Error:
                            message+=". Could not save new account."
                    if self.cli_email!=target.lower():
                        message+=". Expected "+target
                else:
                    message="CLI signed in. Email unavailable. Verify "+target+" in Google."
            self.read_button.config(state="normal")
            self.note.config(text=message)
            self.refresh()
            if success and preference(self.db,"read_after_switch")=="yes":
                self.read_usage(switched_path=path)
        # Collect unreachable Tk objects on the UI thread before worker allocations.
        import gc
        gc.collect()
        threading.Thread(target=worker,daemon=True).start()
        check()

    def watch(self):
        self.watcher=None
        if self.root.winfo_ismapped():
            try:
                version=self.db.execute("PRAGMA data_version").fetchone()[0]
                if version!=self.version:
                    self.version=version
                    self.refresh()
            except sqlite3.Error:
                pass
            self.watcher=self.root.after(1500,self.watch)

    def active_email(self, now):
        if self.cli_email:
            return self.cli_email
        recent = [row for row in self.rows.values()
                  if row["last_seen"] is not None and 0 <= now - row["last_seen"] < 180]
        if not recent:
            return None
        top = max(row["last_seen"] for row in recent)
        leaders = [row for row in recent if row["last_seen"] == top]
        return leaders[0]["email"].lower() if len(leaders) == 1 else None

    def selected(self):
        item = self.list.selection()
        return self.rows.get(item[0]) if item else None

    def refresh(self, focus=None):
        self.stop()
        try:
            rows = self.db.execute("SELECT * FROM accounts ORDER BY label COLLATE NOCASE,id").fetchall()
        except sqlite3.Error:
            self.summary.config(text="Storage busy. Try More → Reload saved data.")
        else:
            self.rows = {str(row["id"]):row for row in rows}
            for iid in self.list.get_children():
                if iid not in self.rows:
                    self.list.delete(iid)
            now = int(time.time())
            self.reports = {key:desk.by_group(buckets(row)) for key,row in self.rows.items()}
            groups = sorted(set(desk.GROUPS.values()) | {group for data in self.reports.values() for group in data},
                            key=lambda name:(name!="Gemini", name))
            if self.group not in groups:
                self.group=groups[0] if groups else "Gemini"
            self.group_box.config(values=groups or ["Gemini"])
            self.group_box.set(self.group)
            alerts = missing = recheck = 0
            active = self.active_email(now)
            items = list(self.rows.items())
            if getattr(self, "sort_col", None):
                items.sort(
                    key=lambda pair: row_sort_key(
                        self.sort_col, pair[1], self.reports[pair[0]].get(self.group, {}), now
                    ),
                    reverse=self.sort_desc,
                )
            for index, (iid, row) in enumerate(items):
                _, active_end = desk.active_plan(row, now)
                _, p = plan_info(active_end, now)
                _, s = deadline(row["session_end"], now)
                observed = activity(row, now)
                is_active = active == row["email"].lower()
                tag = "recent" if (observed.startswith("Recent") or is_active) else ""
                if "late" in (p,s) or "soon" in (p,s):
                    tag = "late" if "late" in (p,s) else "soon"
                    alerts += 1
                if not active_end:
                    missing += 1
                data=self.reports[iid].get(self.group,{})
                at=row["quota_at"]
                balances=[desk.display(data.get(period),at,now,keep_stale_amount=True)
                          for period in desk.WINDOWS]
                observed=desk.age(now-at)+" ago" if at is not None and at<=now else "No reading"
                if any(x=="Check again" or x.startswith("Stale") or " (Stale)" in x for x in balances):
                    recheck+=1
                    if tag!="late":
                        tag="soon"
                elif any(x.split(" ")[0] in {"0.0%", "0"} for x in balances) and tag!="late":
                    tag="soon"
                product=row["product"]
                if not product or product=="Unspecified":
                    product=row["tier"] or "-"
                account_text=("● "+short(row["label"],15)) if is_active else short(row["label"],17)
                values=(account_text,short(product,14),desk.plan_label(row,now),*balances,observed)
                if self.list.exists(iid):
                    self.list.item(iid, values=values, tags=(tag,))
                    self.list.move(iid,"",index)
                else:
                    self.list.insert("", "end", iid=iid, values=values, tags=(tag,))
            self.summary.config(text=f"{len(rows)} account"+("s" if len(rows)!=1 else ""))
            notices=[]
            if missing:
                notices.append(f"{missing} plan date"+("s" if missing!=1 else "")+" missing")
            if alerts:
                notices.append(f"{alerts} due soon or overdue")
            if recheck:
                notices.append(f"{recheck} stale report"+("s" if recheck!=1 else ""))
            self.review.config(text="   ·   ".join(notices),
                               fg=COLORS["soon"] if alerts or recheck else SUB)
            if rows and (focus is not None or not self.selected()):
                iid = str(focus) if str(focus) in self.rows else next(iter(self.rows))
                self.list.selection_set(iid)
                self.list.see(iid)
            self.describe()
        if self.root.winfo_ismapped():
            self.timer = self.root.after(60000, self.refresh)

    def describe(self):
        row = self.selected()
        self.show_pending(row)
        self.render_conversations(row)
        self.open_button.config(state="normal" if not self.busy else "disabled")
        self.switch_button.config(state="normal" if row and not self.busy and self.usage_job is None else "disabled",
            text="Signing in…" if self.busy else "Login")
        self.record_button.config(state="normal" if row else "disabled")
        self.edit_button.config(state="normal" if row else "disabled")
        self.more.entryconfigure(self.clear_index,state="normal" if row and (row["last_seen"] or row["quota_at"]) else "disabled")
        for view in (self.facts,self.detail):
            view.config(state="normal")
            view.delete("1.0","end")
        def write(view,text,tag="neutral"):
            if view.compare("end-1c",">","1.0"):
                view.insert("end","\n")
            view.insert("end",text,tag)
        def fact(key,value,tag="ok"):
            write(self.facts,key+"\t")
            self.facts.insert("end",value,tag)
        def line(text,tag="neutral"):
            write(self.detail,text,tag)
        def when(t):
            return datetime.fromtimestamp(t).strftime("%d %b %Y, %H:%M") if t is not None else "Unknown"
        if not row:
            self.title.config(text="Add your first account")
            write(self.facts,"Accounts","accent")
            write(self.facts,"Add one email or import a list.\nYou can enter dates later.")
            line("Usage","accent")
            line("Check usage reads the signed-in Antigravity CLI account.\nFor automatic updates, open Settings and choose Connect agy.")
        else:
            now=int(time.time())
            active=self.active_email(now)
            matched=active==row["email"].lower()
            self.title.config(text=(short(row["email"],40)+"   ·   Active in agy") if matched else short(row["email"],49))
            write(self.facts,"Account details","accent")
            prof=row["chrome_profile"]
            fact("Browser",short(self.chrome_labels.get(prof,prof),22) if prof else "System browser",
                 "ok" if prof else "neutral")
            def fmt_date(iso):
                status, urgency = plan_info(iso, now)
                pretty = date.fromisoformat(iso).strftime("%d %b %Y")
                if urgency == "soon":
                    return f"{pretty} ({status})", urgency
                return pretty, urgency
            if row["event"]=="Promotion":
                renew=desk.row_value(row,"plan_renew")
                end=row["plan_end"]
                if renew:
                    fact("Renews",*fmt_date(renew))
                if end:
                    fact("Expires",*fmt_date(end))
                if not renew and not end:
                    fact("Plan date","Not set","neutral")
            elif row["plan_end"]:
                fact(row["event"] or "Expires",*fmt_date(row["plan_end"]))
            else:
                fact("Plan date","Not set","neutral")
            if row["source"] and row["source"]!="Unspecified":
                fact("Source",row["source"])
            if row["session_end"] is not None:
                fact("Session ends",when(row["session_end"]),deadline(row["session_end"],now)[1])
            if matched:
                write(self.facts,"Active in agy" if self.cli_email==row["email"].lower() else "Recent CLI activity","accent")
            data=buckets(row)
            if data:
                stamp=row["quota_at"]
                origin=row["quota_source"] or "agy"
                line("Quota remaining     ·     "+when(stamp)+"     ·     "+origin,"accent")
                def display_key(item):
                    group,period=desk.group_id(item[0])
                    return (group!=self.group,group or item[0],period or "")
                for name,left,reset in sorted(data,key=display_key):
                    group,period=desk.group_id(name)
                    title=group+"  ·  "+period if group else name
                    expired=reset is not None and reset<=now
                    stale=desk.stale(stamp,now)
                    value=left or "Unknown"
                    if expired:
                        value="Stale"
                    elif stale:
                        value="Stale "+value
                    timing="Check again" if expired else "Reset unknown" if reset is None else "Resets "+when(reset)
                    row_tag="soon" if stale or expired else "ok"
                    frac=quota_fraction(left)
                    if frac is not None:
                        if self.detail.compare("end-1c",">","1.0"):
                            self.detail.insert("end","\n")
                        self.detail.insert("end",f"{title}\t",row_tag)
                        self.detail.window_create("end",window=make_quota_bar(self.tk,self.detail,frac,stale or expired))
                        self.detail.insert("end",f" {value}\t{timing}",row_tag)
                    else:
                        line(f"{title}\t{value}\t{timing}",row_tag)
            else:
                line("No saved quota for this account","accent")
                if self.pending:
                    line("Review the unlinked report above before saving it.")
                else:
                    line("Check usage reads the signed-in Antigravity CLI account.")
                    line("For automatic updates, open Settings and choose Connect agy.")
            if row["tier"]:
                line("Reported plan    "+row["tier"])
            if row["last_seen"] is not None:
                line("Last CLI activity    "+when(row["last_seen"]))
        for view in (self.facts,self.detail):
            view.config(state="disabled")

    def edit(self, row):
        tk = self.tk
        from tkinter import ttk
        if self.editor and self.editor.winfo_exists():
            self.editor.lift()
            return
        win = self.editor = tk.Toplevel(self.root)
        win.title("Edit account" if row else "Add account")
        win.transient(self.root)
        win.configure(bg=BG, padx=18, pady=15)
        win.columnconfigure(1, weight=1)
        win.bind("<Escape>", lambda _: win.destroy())
        desk.label(win,"Edit account" if row else "Add account",MINT,12,True).grid(
            row=0,columnspan=3,sticky="w",pady=(0,9))
        fields = []
        for n, (title, value) in enumerate([
            ("Label", row["label"] if row else ""),
            ("Email", row["email"] if row else "")]):
            tk.Label(win, text=title, bg=BG, fg=INK).grid(row=n+1,column=0,sticky="w",padx=(0,12),pady=6)
            field = ttk.Entry(win, width=34)
            field.insert(0, value)
            if row and n == 1:
                field.config(state="disabled")
            field.grid(row=n+1,column=1,sticky="ew",pady=3)
            fields.append(field)
        current=row["chrome_profile"] if row else None
        profiles=chrome.profiles()
        if current and current not in profiles:
            profiles.append(current)
        tk.Label(win,text="Chrome profile",bg=BG,fg=INK).grid(row=3,column=0,sticky="w",padx=(0,12),pady=6)
        names=chrome.labels(profiles)
        profile=ttk.Combobox(win,state="readonly",values=["System browser"]+list(names.values()),width=40)
        profile.current(1+profiles.index(current) if current else 0)
        profile.grid(row=3,column=1,sticky="ew",pady=3)
        def auto_profile():
            found=chrome.match_profile(fields[1].get().strip(),profiles)
            if found:
                profile.current(1+profiles.index(found))
                warning.config(text="")
            else:
                warning.config(text="No unique Chrome profile matched that email.")
        chip(tk,win,"Match",auto_profile).grid(row=3,column=2,padx=(8,0))
        tk.Label(win, text="Use Set dates (Ctrl+K) to edit plan dates and reminders.\n"
                 "Orbit saves account details on this device without encryption.",
                 bg=BG, fg=SUB, justify="left").grid(row=4,columnspan=3,sticky="w",pady=8)
        warning = tk.Label(win, text="",wraplength=390,justify="left",bg=BG,fg=COLORS["late"])
        warning.grid(row=5,columnspan=3,sticky="w")
        def submit(*_):
            try:
                label, email = [x.get().strip() for x in fields]
                if not label.isprintable() or not 1 <= len(label) <= 48:
                    raise ValueError("Use a printable label of 1 to 48 characters.")
                if not row and (not email.isprintable() or len(email) > 254
                                or not re.fullmatch(r"[^@\s]+@[^@\s.]+(?:\.[^@\s.]+)+", email)):
                    raise ValueError("Enter an email address.")
                selected=profiles[profile.current()-1] if profile.current()>0 else None
                with self.db:
                    self.db.execute("BEGIN IMMEDIATE")
                    if row:
                        target = row["id"]
                        done = self.db.execute(
                            "UPDATE accounts SET label=?,chrome_profile=? WHERE id=?",
                            (label,selected,target))
                        if done.rowcount != 1:
                            raise ValueError("Account removed. Reopen the list.")
                    else:
                        if self.db.execute("SELECT 1 FROM accounts WHERE email=?", (email,)).fetchone():
                            raise ValueError("Already saved. Select the existing entry and edit it.")
                        self.db.execute(
                            "INSERT INTO accounts(label,email,kind,chrome_profile) VALUES(?,?,'g',?)",
                            (label,email,selected))
                        target = self.db.execute("SELECT last_insert_rowid()").fetchone()[0]
            except (ValueError,sqlite3.Error) as exc:
                warning.config(text=str(exc))
                return
            win.destroy()
            self.chrome_labels=chrome.labels(chrome.profiles())
            self.refresh(target)
        buttons = tk.Frame(win,bg=BG)
        buttons.grid(row=6,columnspan=3,sticky="ew")
        if row:
            def remove():
                from tkinter import messagebox
                if messagebox.askyesno("Remove account", "Remove this local entry and report? Sign-in stays unchanged.",parent=win):
                    with self.db:
                        self.db.execute("DELETE FROM accounts WHERE id=?",(row["id"],))
                    win.destroy()
                    self.refresh()
            chip(tk,buttons,"Remove",remove).pack(side="left")
        chip(tk,buttons,"Save",submit,True).pack(side="right")
        chip(tk,buttons,"Cancel",win.destroy).pack(side="right",padx=8)
        win.bind("<Return>",submit)
        desk.grab(win)
        fields[0].focus_set()

    def clear_report(self):
        row = self.selected()
        if row:
            with self.db:
                self.db.execute("UPDATE accounts SET last_seen=NULL,tier=NULL,quota_json=NULL,quota_at=NULL,quota_source=NULL WHERE id=?",
                                (row["id"],))
            self.refresh()
            self.note.config(text="Cleared the saved report for "+row["email"])

    def stop(self):
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None

    def mapped(self, event):
        if event.widget == self.root:
            self.refresh()
            if self.watcher is None:
                self.watch()

    def pause_watch(self):
        if self.watcher is not None:
            self.root.after_cancel(self.watcher)
            self.watcher=None

    def unmapped(self, event):
        if event.widget == self.root:
            self.stop()
            self.pause_watch()

    def destroyed(self, event):
        if event.widget == self.root:
            self.stop()
            self.pause_watch()
            if self.usage_job is not None:
                self.release_usage()
            self.connection.__exit__(None,None,None)

    def close(self):
        if self.busy:
            self.login_status.config(text="Finish signing in as "+self.switch_target+" in your browser before closing.")
            return
        if self.conv_window:
            self.conv_window.close()
        if self.quota:
            self.quota.close()
        self.root.destroy()


def open_panel(tk, window):
    try:
        return AccountPanel(tk, window, account_file())
    except (OSError, sqlite3.Error):
        from tkinter import messagebox
        messagebox.showerror("Orbit", "Cannot open the local account directory.", parent=window)
        window.destroy()


class Overlay:
    def __init__(self, tk, root, path, folder, interval=300):
        self.tk, self.root, self.path, self.folder = tk, root, path, folder
        self.interval = interval
        self.job = self.timer = self.check = None
        self.visible = False
        self.due = 0
        self.failures = 0
        self.stamp = ""
        bg, fg, mint = "#101921", "#e5eff7", "#72e5bc"
        root.title("Orbit  /  CLI quota")
        root.configure(bg=bg, padx=16, pady=12)
        root.minsize(410, 170)
        root.attributes("-topmost", False)
        head = tk.Frame(root, bg=bg)
        head.pack(fill="x")
        tk.Label(head, text="ORBIT   /   CLI QUOTA", bg=bg, fg=mint,
                 font=("DejaVu Sans", 10, "bold")).pack(side="left")
        self.picker = None
        def toggle_accounts():
            if self.picker and self.picker.root.winfo_exists():
                self.picker.close()
                return
            window = tk.Toplevel(root)
            window.transient(root)
            self.picker = open_panel(tk, window)
            if self.picker:
                x = min(root.winfo_rootx(),window.winfo_screenwidth()-760)
                y = min(root.winfo_rooty()+36,window.winfo_screenheight()-560)
                window.geometry(f"+{max(0,x)}+{max(0,y)}")
        self.accounts_button = chip(tk, head, "Accounts  ▾", toggle_accounts)
        self.accounts_button.pack(side="right",padx=(10,0))
        self.status = tk.Label(head, bg=bg, fg=fg)
        self.status.pack(side="right")
        self.body = tk.Text(root, bg="#192833", fg=fg, relief="flat", padx=10, pady=8,
                            width=66, height=7, insertofftime=0, wrap="none", font=("DejaVu Sans Mono", 10))
        self.body.pack(fill="both", expand=True, pady=(10,0))
        bar = tk.Scrollbar(root, orient="horizontal", command=self.body.xview)
        bar.pack(fill="x")
        self.body.configure(xscrollcommand=bar.set, state="disabled")
        controls = tk.Frame(root, bg=bg)
        controls.pack(fill="x", pady=(10,0))
        def button(text, command):
            b = tk.Button(controls, text=text, command=command, bg="#253946", fg=fg,
                          activebackground=mint, relief="flat", padx=9, pady=4)
            b.pack(side="left", padx=(0,6))
            return b
        button("Refresh", self.refresh)
        self.auto = button("", self.cycle)
        self.auto_label()
        button("Minimize", root.iconify)
        button("Close", self.close)
        root.bind("<Map>", self.map)
        root.bind("<Unmap>", self.unmap)
        root.bind("<Escape>", lambda _: self.close())
        root.bind("<Control-r>", lambda _: self.refresh())
        root.protocol("WM_DELETE_WINDOW", self.close)

    def cancel(self):
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None

    def auto_label(self):
        self.auto.config(text=f"Auto: {self.interval//60} min" if self.interval else "Auto: off")

    def cycle(self):
        self.interval = {300:900, 900:0, 0:300}[self.interval]
        self.auto_label()
        self.due = time.monotonic() + self.interval
        self.schedule()

    def map(self, event):
        if event.widget == self.root:
            self.visible = True
            if not self.stamp and not self.failures:
                self.refresh()
            else:
                self.schedule()

    def unmap(self, event):
        if event.widget == self.root:
            self.visible = False
            self.cancel()

    def schedule(self):
        self.cancel()
        if self.visible and self.interval and self.job is None:
            delay = max(1, int(1000 * (self.due - time.monotonic())))
            self.timer = self.root.after(delay, self.refresh)

    def refresh(self):
        self.cancel()
        if not self.visible or self.job is not None:
            return
        self.status.config(text="Checking…")
        try:
            self.output = tempfile.TemporaryFile(dir=self.folder)
            self.job = subprocess.Popen([str(self.path), "usage", "--json"], cwd=self.folder,
                                        stdin=subprocess.DEVNULL, stdout=self.output,
                                        stderr=subprocess.DEVNULL, env=dict(os.environ, NO_COLOR="1"))
        except OSError:
            if hasattr(self, "output"):
                self.output.close()
            self.finish("")
            return
        self.deadline = time.monotonic() + 30
        self.poll()

    def poll(self):
        self.check = None
        if self.job.poll() is None:
            if time.monotonic() < self.deadline:
                self.check = self.root.after(150, self.poll)
                return
            self.job.kill()
            self.job.wait()
        with self.output as out:
            out.seek(0)
            raw = out.read(65536).decode("utf-8", "replace") if self.job.returncode == 0 else ""
        self.job = None
        self.finish(clean_report(raw))

    def finish(self, report):
        rendered = False
        self.body.config(state="normal")
        self.body.delete("1.0", "end")
        if report:
            self.failures = 0
            self.stamp = time.strftime("%H:%M:%S")
            self.status.config(text="Updated " + self.stamp)
            try:
                now = int(time.time())
                _, rows = status_feed.usage_report(json.loads(report), now)
                for i, (name, left, reset) in enumerate(rows):
                    if i:
                        self.body.insert("end", "\n")
                    frac = quota_fraction(left)
                    if frac is not None:
                        self.body.window_create("end", window=make_quota_bar(self.tk, self.body, frac, bg="#192833"))
                        self.body.insert("end", "  ")
                    self.body.insert("end", desk.quota_line(name, left, reset, now, now))
                rendered = True
            except (ValueError, TypeError, RecursionError):
                pass
        else:
            self.failures += 1
            self.status.config(text="Unavailable")
            report = "Quota check failed. Verify sign-in and run agy usage in a terminal."
        if not rendered:
            self.body.insert("end", report)
        self.body.config(state="disabled")
        self.due = time.monotonic() + min(3600, self.interval * 2**min(self.failures,4))
        self.schedule()

    def close(self):
        if self.picker and self.picker.root.winfo_exists() and self.picker.busy:
            return
        self.cancel()
        if self.check is not None:
            self.root.after_cancel(self.check)
        if self.job is not None:
            self.job.kill()
            self.job.wait()
            self.output.close()
            self.job = None
        self.root.destroy()


def overlay(path, folder, agy=None):
    try:
        import tkinter as tk
    except ImportError:
        print("Install Python Tk support (python3-tk on Debian/Ubuntu).")
        return
    try:
        root = tk.Tk()
    except tk.TclError:
        print("Use a Linux graphical session with X11 or XWayland.")
        return
    if path is None:
        view=open_panel(tk, root)
        if view:
            view.agy=agy
            root.mainloop()
        return
    panel = Overlay(tk, root, path, folder)
    try:
        root.mainloop()
    finally:
        if panel.job is not None:
            panel.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agy", help="Absolute path to the official agy executable")
    parser.add_argument("--overlay", action="store_true", help="Open only the floating CLI quota window")
    parser.add_argument("--status-config", action="store_true", help="Print the optional CLI settings snippet")
    args = parser.parse_args()
    if args.status_config:
        print(json.dumps(status_config(), indent=2))
        return
    if not args.overlay:
        if args.agy:
            overlay(None, None, args.agy)
        else:
            overlay(None, None)
        return
    standalone = bool(args.agy)
    if not standalone and not sys.stdin.isatty():
        parser.error("Open Orbit in an interactive terminal.")
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("AGY_ADC_AUTH","").lower() in ("true","1"):
        parser.error("Use a shell configured for personal Google sign-in without API key or ADC overrides.")
    location = args.agy or shutil.which("agy")
    if not location or not Path(location).is_absolute():
        parser.error("Install Google Antigravity CLI or specify --agy with its absolute path.")
    path = Path(location).resolve()
    if (not path.is_file() or not os.access(path, os.X_OK)
        or (os.name == "nt" and path.suffix.lower() != ".exe")):
        parser.error("Expected an executable file (agy.exe on Windows).")
    print("Use only Google's official agy. Resolved executable:", repr(str(path)))
    if not standalone and input("Use this executable for this session? [y/N] ").strip().lower() != "y":
        return
    with tempfile.TemporaryDirectory(prefix="orbit-") as folder:
        overlay(path, folder)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nClosed. If interrupted during a switch, check sign-in before continuing.")
