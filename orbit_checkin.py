"""Local plan editor, read-only quota summaries and report preview."""
import calendar
import sqlite3
import time
from datetime import date, datetime

GROUPS = {"gemini": "Gemini", "3p": "Claude / GPT"}
WINDOWS = ("5-hour", "Weekly")
EVENTS = ("Expires", "Renews", "Trial ends", "Promotion")
PLANS = ("Unspecified", "Free", "AI Plus", "AI Pro", "AI Ultra", "Workspace", "Enterprise", "Other")
SOURCES = ("Unspecified", "Google One", "Play Store", "Admin console", "Invoice", "Email", "Other")
BG, TILE, INK, MUTED = "#101822", "#182431", "#eff5fa", "#aabcd0"
MINT, BLUE, GOLD = "#74e3c0", "#26384a", "#ffce73"


def local_stamp(day, hour, minute):
    dt = datetime.combine(day, datetime.min.time()).replace(hour=hour, minute=minute)
    stamp = int(dt.timestamp())
    if dt != datetime.fromtimestamp(stamp) or dt.replace(fold=1).timestamp() != stamp:
        raise ValueError("That local time is skipped or repeated. Use a countdown instead.")
    return stamp


def countdown(now, days, hours, minutes):
    if not (0 <= days <= 60 and 0 <= hours < 24 and 0 <= minutes < 60):
        raise ValueError("Invalid duration.")
    return int(now) + days*86400 + hours*3600 + minutes*60


def clock(stamp):
    return datetime.fromtimestamp(stamp).strftime("%d %b %Y, %H:%M") if stamp is not None else "Not set"


def age(seconds):
    minutes = int(seconds // 60)
    if minutes < 1:
        return "<1m"
    if minutes >= 1440:
        return f"{minutes//1440}d {minutes%1440//60}h"
    if minutes >= 60:
        return f"{minutes//60}h {minutes%60}m"
    return f"{minutes}m"


def group_id(bucket):
    name, _, period = bucket.rpartition("-")
    if not name or period not in ("5h", "weekly"):
        return None, None
    return GROUPS.get(name, name), "5-hour" if period == "5h" else "Weekly"


def by_group(rows):
    groups = {}
    for name, left, reset in rows:
        group, window = group_id(name)
        if group is not None:
            periods = groups.setdefault(group, {})
            # Never silently choose between two competing readings.
            periods[window] = None if window in periods else (left, reset)
    return groups


def stale(captured, now):
    return captured is None or not 0 <= now - captured < 3600


def display(reading, captured, now, *, keep_stale_amount=False):
    if not reading:
        return "-"
    left, reset = reading
    if reset is not None and reset <= now:
        return left + " (Stale)" if keep_stale_amount and left else "Check again"
    amount = left or "-"
    if stale(captured, now):
        amount = left + " (Stale)" if keep_stale_amount and left else "Stale"
    return amount + ("  /  " + age(reset-now) if reset is not None else "")


def quota_line(name, left, reset, captured, now):
    amount = (left + " left") if left else "Unknown"
    due = reset is not None and reset <= now
    if due:
        amount = "Stale"
    elif stale(captured, now):
        amount = "Stale " + (left or "")
    when = clock(reset)
    if due:
        when += "  /  Check again"
    elif reset is not None:
        when += "  /  in " + age(reset-now)
    group, window = group_id(name)
    title = f"{group}  /  {window}" if group else name
    return f"{title:<25}  {amount:<15}  Reset  {when}"


def row_value(row, key):
    try:
        return row[key]
    except (IndexError, KeyError):
        return None


def active_plan(row, now):
    """Return (kind, iso_date) for the nearest applicable plan date."""
    event = row_value(row, "event") or "Expires"
    end = row_value(row, "plan_end")
    if event != "Promotion":
        return (event, end) if end else (None, None)
    renew = row_value(row, "plan_renew")
    today = datetime.fromtimestamp(now).date()
    if end and date.fromisoformat(end) < today:
        return "Expires", end
    dates = [(kind, val) for kind, val in (("Renews", renew), ("Expires", end)) if val]
    if not dates:
        return None, None
    return min(dates, key=lambda item: (date.fromisoformat(item[1]), 0 if item[0] == "Expires" else 1))


def plan_label(row, now):
    event, iso = active_plan(row, now)
    if not iso:
        return "Set date"
    day = date.fromisoformat(iso)
    today = datetime.fromtimestamp(now).date()
    delta = (day - today).days
    if delta < 0:
        return "Review renewal" if event == "Renews" else "Past end"
    if delta == 0:
        return event + " today"
    base = event + day.strftime(" %d %b")
    return f"{base} ({delta}d left)" if delta <= 7 else base


def commit(db, account, plan):
    """Save reminders only. The CLI owns all measured usage fields."""
    if len(plan) == 5:
        end, event, product, source, session = plan
        renew = None
    elif len(plan) == 6:
        end, event, product, source, session, renew = plan
    else:
        raise ValueError("Invalid plan data.")
    if event != "Promotion":
        renew = None
    for stamp in (end, renew):
        if stamp:
            day = date.fromisoformat(stamp)
            if day.isoformat() != stamp or not 2000 <= day.year <= 2100:
                raise ValueError("Invalid date.")
    if event not in EVENTS or product not in PLANS or source not in SOURCES:
        raise ValueError("Unknown plan value.")
    with db:
        result = db.execute("""UPDATE accounts SET plan_end=?,event=?,product=?,source=?,
                                 session_end=?,plan_renew=? WHERE id=?""",
                            (end, event, product, source, session, renew, account))
        if result.rowcount != 1:
            raise ValueError("This account was removed.")


def button(parent, text, command, primary=False, **kwargs):
    import tkinter as tk
    return tk.Button(parent, text=text, command=command, bg=MINT if primary else BLUE,
                     fg=BG if primary else INK, relief="flat", bd=0, highlightthickness=0,
                     activebackground="#aceedb", activeforeground=BG,
                     padx=9, pady=6, cursor="hand2", **kwargs)


def label(parent, text, color=INK, size=10, bold=False):
    import tkinter as tk
    return tk.Label(parent, text=text, bg=parent.cget("bg"), fg=color,
                    font=("DejaVu Sans",size,"bold" if bold else "normal"), anchor="w")


def grab(win):
    import tkinter as tk
    for _ in range(25):
        if not win.winfo_exists():
            return
        try:
            win.grab_set()
            return
        except tk.TclError:
            win.update()
            time.sleep(0.01)


def popup(parent, title):
    import tkinter as tk
    win=tk.Toplevel(parent)
    win.title(title)
    win.configure(bg=BG,padx=16,pady=14)
    win.transient(parent)
    win.resizable(False,False)
    old=parent.grab_current()
    def restore(e):
        if e.widget==win and old and old.winfo_exists():
            try:
                old.grab_set()
            except tk.TclError:
                pass
    win.bind("<Destroy>",restore)
    win.bind("<Escape>",lambda e: win.destroy())
    grab(win)
    return win


def choose_date(parent, title, initial, callback, timed=False, relative=False):
    """Calendar dates use local wall time. Durations use elapsed time."""
    import tkinter as tk
    from tkinter import ttk
    win=popup(parent,title)
    now=datetime.now()
    seed=(datetime.fromtimestamp(initial) if timed else datetime.fromisoformat(initial)) if initial else now
    cursor=seed.date().replace(day=1)
    selected=seed.date()
    def finish(value):
        callback(value)
        win.destroy()
    label(win,title,MINT,12,True).pack(anchor="w",pady=(0,8))
    if timed and relative:
        label(win,"Time remaining",MUTED).pack(anchor="w")
        frame=tk.Frame(win,bg=BG)
        frame.pack(fill="x",pady=6)
        fields=[]
        for limits, unit in ((61,"d"),(24,"h"),(60,"m")):
            field=ttk.Combobox(frame,width=3,state="readonly",values=tuple(range(limits)),height=10)
            field.current(0)
            field.pack(side="left")
            label(frame,unit).pack(side="left",padx=(2,8))
            fields.append(field)
        button(frame,"Apply",lambda:finish(countdown(time.time(),*(int(f.get()) for f in fields))),True).pack(side="right")
        label(win,"Or choose the exact local date and time",MUTED,9).pack(anchor="w",pady=(10,0))
    top=tk.Frame(win,bg=BG)
    top.pack(fill="x",pady=8)
    heading=label(top,"",INK,11,True)
    def move(n):
        nonlocal cursor
        year,m=divmod(cursor.year*12+cursor.month-1+n,12)
        if 2000<=year<=2100:
            cursor=date(year,m+1,1)
            paint()
    button(top,"<",lambda:move(-1)).pack(side="left")
    heading.pack(side="left",padx=10)
    button(top,">",lambda:move(1)).pack(side="right")
    grid=tk.Frame(win,bg=BG)
    grid.pack()
    def pick(day):
        nonlocal selected
        selected=day
        if timed:
            paint()
        else:
            finish(day.isoformat())
    def paint():
        heading.config(text=cursor.strftime("%B %Y"))
        for child in grid.winfo_children():
            child.destroy()
        for c,d in enumerate(("Mo","Tu","We","Th","Fr","Sa","Su")):
            label(grid,d,MUTED,9).grid(row=0,column=c)
        for r,week in enumerate(calendar.Calendar().monthdayscalendar(cursor.year,cursor.month),1):
            for c,num in enumerate(week):
                if num:
                    day=cursor.replace(day=num)
                    b=button(grid,str(num),lambda d=day:pick(d),day==selected,width=2)
                    if day==date.today() and day!=selected:
                        b.config(fg=MINT)
                    b.grid(row=r,column=c,padx=2,pady=2)
        if timed:
            chosen.config(text=selected.strftime("%d %b %Y"))
    if timed:
        clockbar=tk.Frame(win,bg=BG)
        clockbar.pack(fill="x",pady=(10,0))
        chosen=label(clockbar,"")
        chosen.pack(side="left",padx=(0,8))
        times=[]
        for total,index in ((24,seed.hour),(60,seed.minute)):
            f=ttk.Combobox(clockbar,values=[f"{v:02}" for v in range(total)],state="readonly",width=3)
            f.current(index)
            f.pack(side="left",padx=2)
            times.append(f)
        msg=label(win,"",GOLD,9)
        msg.config(wraplength=310)
        msg.pack()
        def confirm():
            try:
                finish(local_stamp(selected,*(int(f.get()) for f in times)))
            except ValueError as exc:
                msg.config(text=str(exc))
        button(clockbar,"Set time",confirm,True).pack(side="right")
    paint()
    foot=tk.Frame(win,bg=BG)
    foot.pack(fill="x",pady=(8,0))
    button(foot,"Clear",lambda:finish(None)).pack(side="left")
    button(foot,"Cancel",win.destroy).pack(side="right")
    if not timed:
        button(foot,"Today",lambda:pick(date.today())).pack(side="right",padx=6)
    return win


class CheckIn:
    def __init__(self, panel, row):
        import tkinter as tk
        from tkinter import ttk
        self.panel=panel
        self.row=row
        win=self.win=popup(panel.root,"Orbit / Dates")
        self.email=label(win,row["email"],INK,13,True)
        self.email.config(wraplength=520)
        self.email.pack(anchor="w")
        ids=list(panel.rows)
        self.pos=ids.index(str(row["id"]))
        self.next_id=ids[self.pos+1] if self.pos+1<len(ids) else None
        label(win,f"Account {self.pos+1} of {len(ids)}    /    Use the date on your bill or in your admin console.", MUTED,9).pack(anchor="w",pady=(0,10))
        label(win,"Plan and sign-in",MINT,9,True).pack(anchor="w")
        plan=tk.Frame(win,bg=TILE,padx=10,pady=10)
        plan.pack(fill="x",pady=(4,12))
        def combo(col,title,items,value,width):
            label(plan,title,MUTED,9).grid(row=0,column=col,sticky="w",pady=(0,5))
            box=ttk.Combobox(plan,state="readonly",values=items,width=width)
            box.set(value or items[0])
            box.grid(row=1,column=col,sticky="w",padx=(0,8))
            return box
        self.product=combo(0,"Plan",PLANS,row["product"],13)
        self.source=combo(1,"Source",SOURCES,row["source"],14)
        self.event=combo(2,"Event",EVENTS,row["event"],11)
        self.end=row["plan_end"]
        self.renew=row_value(row,"plan_renew")
        self.session=row["session_end"]
        self.plan_label=label(plan,"Plan date",MUTED,9)
        self.plan_label.grid(row=0,column=3,sticky="w",pady=(0,5))
        self.plan_button=button(plan,self.end or "Choose date",lambda:choose_date(
            win,"Expires" if self.event.get()=="Promotion" else "Plan date",self.end,self.set_end),width=13)
        self.plan_button.grid(row=1,column=3)
        self.renew_label=label(plan,"Renews",MUTED,9)
        self.renew_button=button(plan,self.renew or "Choose date",lambda:choose_date(
            win,"Renews",self.renew,self.set_renew),width=13)
        self.event.bind("<<ComboboxSelected>>",lambda _:self.sync_event())
        self.sync_event()
        label(plan,"Session ends",MUTED,9).grid(row=2,column=0,sticky="w",pady=(10,0))
        self.session_button=button(plan,clock(self.session),lambda:choose_date(
            win,"Session ends",self.session,self.set_session,True,True))
        self.session_button.grid(row=2,column=1,columnspan=2,pady=(10,0),sticky="w")
        label(win,"Reported usage (read-only)",MINT,9,True).pack(anchor="w")
        if not row["quota_json"] or row["quota_json"]=="[]":
            explanation="Choose Check usage or connect the agy status line in Settings."
        else:
            explanation="Last reading    "+clock(row["quota_at"])+"    /    "+(row["quota_source"] or "agy")
        label(win,explanation,INK,10).pack(anchor="w",pady=(4,0))
        self.note=label(win,"All dates use local time. Reminders don’t change your quota.",MUTED,9)
        self.note.pack(anchor="w",pady=10)
        actions=tk.Frame(win,bg=BG)
        actions.pack(fill="x")
        button(actions,"Cancel",win.destroy).pack(side="left")
        if self.next_id:
            button(actions,"Save & next",lambda:self.submit(True),True).pack(side="right")
        button(actions,"Save",self.submit,not self.next_id).pack(side="right",padx=6)
        win.bind("<Control-Return>",lambda _:self.submit(bool(self.next_id)))

    def sync_event(self):
        promo=self.event.get()=="Promotion"
        self.plan_label.config(text="Expires" if promo else "Plan date")
        if promo:
            self.renew_label.grid(row=0,column=4,sticky="w",padx=(8,0),pady=(0,5))
            self.renew_button.grid(row=1,column=4,padx=(8,0))
        else:
            self.renew_label.grid_remove()
            self.renew_button.grid_remove()

    def set_end(self,value):
        self.end=value
        self.plan_button.config(text=value or "Choose date")

    def set_renew(self,value):
        self.renew=value
        self.renew_button.config(text=value or "Choose date")

    def set_session(self,value):
        self.session=value
        self.session_button.config(text=clock(value))

    def submit(self,advance=False):
        event=self.event.get()
        plan=self.end,event,self.product.get(),self.source.get(),self.session,self.renew if event=="Promotion" else None
        try:
            commit(self.panel.db,self.row["id"],plan)
        except (sqlite3.Error,ValueError) as exc:
            self.note.config(text=str(exc),fg=GOLD)
            return
        self.win.destroy()
        following=self.next_id if advance else None
        self.panel.refresh(following or self.row["id"])
        self.panel.note.config(text="Saved dates for "+self.row["email"])
        if following and following in self.panel.rows:
            self.panel.check_in()


def preview(panel, report, captured, save):
    """An anonymous usage response never defaults to whichever row is selected."""
    import tkinter as tk
    from tkinter import ttk
    email, rows = report
    win = popup(panel.root, "Orbit / Current Antigravity usage")
    label(win,"ANTIGRAVITY    /    "+clock(captured), MINT, 10, True).pack(anchor="w")
    label(win,"Remaining quota from agy usage", INK, 13, True).pack(anchor="w",pady=(4,8))
    frame = tk.Frame(win, bg=TILE)
    frame.pack(fill="x")
    box = tk.Text(frame, width=86, height=min(11,len(rows)+1), font=("DejaVu Sans Mono",10),
                  relief="flat",bg=TILE,fg=INK,padx=12,pady=10,wrap="word")
    scroll = ttk.Scrollbar(frame, command=box.yview)
    scroll.pack(side="right",fill="y")
    box.configure(yscrollcommand=scroll.set)
    box.pack(side="left",fill="x",expand=True)
    for name,left,reset in rows:
        box.insert("end",quota_line(name,left,reset,captured,captured)+"\n")
    box.config(state="disabled")
    candidates = [row for row in panel.rows.values()
                  if not email or row["email"].lower()==email]
    hint = ("Reported account    "+email) if email else (
        "No email in this report. Verify the signed-in account in Antigravity before saving.")
    message = label(win,hint,INK if email else GOLD,10)
    message.config(wraplength=680)
    message.pack(anchor="w",pady=(14,6))
    choice = ttk.Combobox(win, state="readonly", width=55, values=[
        row["label"]+"  /  "+row["email"] for row in candidates])
    choice.pack(fill="x")
    if email and len(candidates)==1:
        choice.current(0)
    elif candidates:
        choice.set("Choose the account that produced this report")
    note=label(win,"Save replaces only this account's last quota report." if candidates else
               "Add the matching Antigravity account first.", MUTED,9)
    note.pack(anchor="w",pady=8)
    buttons=tk.Frame(win,bg=BG)
    buttons.pack(fill="x")
    def submit():
        i=choice.current()
        if i<0:
            return
        row=candidates[i]
        try:
            save(panel.db,row["id"],report,captured)
        except (sqlite3.Error,ValueError) as exc:
            note.config(text=str(exc),fg=GOLD)
            return
        win.destroy()
        panel.refresh(row["id"])
        panel.note.config(text="Saved reported usage for "+row["email"])
    button(buttons,"Close without saving",win.destroy).pack(side="left")
    confirm=button(buttons,"Save reading",submit,True)
    confirm.config(disabledforeground="#395c54")
    confirm.pack(side="right")
    if choice.current()<0:
        confirm.config(state="disabled")
    choice.bind("<<ComboboxSelected>>",lambda _:confirm.config(state="normal"))
    return win
