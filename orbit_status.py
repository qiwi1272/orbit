"""Optional Antigravity CLI status line. No network or credential access."""
import datetime
import json
import math
import os
import re
import sqlite3
import sys
import time
import tempfile

MAX_INPUT = 262144
HEARTBEAT = 60
MAX_CONVERSATIONS = 8
CONVERSATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def plain(value, max_chars):
    if isinstance(value, str) and len(value) <= max_chars and value.isprintable():
        return value.strip()
    return ""


def number(value, limit):
    return type(value) in (float, int) and 0 <= value <= limit and math.isfinite(value)


def reset_at(data, now):
    raw = plain(data.get("reset_time"), 48)
    if raw:
        try:
            dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo and 2000 <= dt.year <= 2100:
                return int(dt.timestamp())
        except (OverflowError, ValueError, OSError):
            pass
    seconds = data.get("reset_in_seconds")
    if number(seconds, 366 * 86400):
        return now + int(seconds)
    return None


def limits(quotas, now):
    rows = []
    if not isinstance(quotas, dict):
        return rows
    for name, data in quotas.items():
        name = plain(name, 80)
        if not name or not isinstance(data, dict) or data.get("disabled"):
            continue
        frac, amount = data.get("remaining_fraction"), data.get("remaining_amount")
        if number(frac, 1):
            left = f"{frac:.1%}"
        elif number(amount, 10**15):
            left = f"{amount:,}"
        else:
            left = ""
        reset = reset_at(data, now)
        if left or reset:
            rows.append([name, left, reset])
        if len(rows) >= 32:
            break
    return rows


def usage_report(data, now):
    """Parse the command report, never response prose, context usage or token costs."""
    if not isinstance(data, dict) or data.get("status") != "SUCCESS":
        raise ValueError("Usage unavailable.")
    command = data.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        raise ValueError("Expected a usage report.")
    details = command.get("data")
    if not isinstance(details, dict) or not isinstance(details.get("groups"), list):
        raise ValueError("Missing usage groups.")
    emails = set()
    for obj in (data, details):
        if obj.get("email") is not None:
            email = plain(obj["email"], 254).lower()
            if not re.fullmatch(r"[^@\s]+@[^@\s.]+(?:\.[^@\s.]+)+", email):
                raise ValueError("Invalid account in usage report.")
            emails.add(email)
    if len(emails) > 1:
        raise ValueError("Conflicting accounts in usage report.")
    quota = {}
    for group in details["groups"]:
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            continue
        if group.get("disabled"):
            continue
        for item in group["buckets"]:
            if not isinstance(item, dict) or item.get("disabled"):
                continue
            name = plain(item.get("id"), 80)
            window = plain(item.get("window"), 16).lower()
            if not name:
                continue
            # A new bucket ID may omit the period. Use only an explicit window.
            if window in ("weekly", "5h") and not name.lower().endswith(("-5h", "-weekly")):
                name += "-" + window
            if name in quota:
                raise ValueError("Ambiguous quota bucket.")
            quota[name] = item
    rows = limits(quota, now)
    if not rows:
        raise ValueError("No usable limits in this report.")
    return next(iter(emails), None), rows


def save_usage(db, account, report, captured, tier=None):
    """Use one exact provider match, or an explicitly chosen compatible row."""
    email, rows = report
    with db:
        db.execute("BEGIN IMMEDIATE")
        if account is None:
            hits = matching_accounts(db, email) if email else []
            if len(hits) != 1:
                return None
            account = hits[0][0]
        row = db.execute("SELECT email, quota_at FROM accounts WHERE id=?", (account,)).fetchone()
        if not row or (email and email.lower() != row[0].lower()):
            raise ValueError("Choose the matching Antigravity account.")
        if row[1] is not None and row[1] >= captured:
            raise ValueError("This account already has a reading from the same time or later.")
        source = "agy usage" if email else "agy usage (linked by you)"
        db.execute("UPDATE accounts SET quota_json=?, quota_at=?, quota_source=?, tier=coalesce(?,tier) WHERE id=?",
                   (json.dumps(rows), captured, source, tier if email else None, account))
        return account


def matching_accounts(db, email):
    return db.execute("SELECT id,last_seen,quota_at FROM accounts "
                      "WHERE email=? LIMIT 2", (email,)).fetchall()


def conversation_header(data):
    """Extract only safe header metadata. Never read transcript_path or message content."""
    cid = plain(data.get("conversation_id") or data.get("session_id"), 128)
    if not cid or not CONVERSATION_ID.fullmatch(cid):
        return None
    title = plain(data.get("conversation_title"), 140)
    workspace = data.get("workspace")
    folder = ""
    if isinstance(workspace, dict):
        folder = plain(workspace.get("project_dir") or workspace.get("current_dir"), 512)
    if not folder:
        folder = plain(data.get("cwd"), 512)
    if folder and not os.path.isabs(folder):
        folder = ""
    return cid, title, folder or None


def save_conversation(db, account, header, now):
    cid, title, folder = header
    with db:
        db.execute(
            """INSERT INTO conversations(account, conversation_id, title, project_dir, updated_at)
               VALUES(?,?,?,?,?)
               ON CONFLICT(account, conversation_id) DO UPDATE SET
                 title = CASE WHEN excluded.title != '' THEN excluded.title ELSE conversations.title END,
                 project_dir = coalesce(excluded.project_dir, conversations.project_dir),
                 updated_at = max(conversations.updated_at, excluded.updated_at)""",
            (account, cid, title, folder, now),
        )
        db.execute(
            """DELETE FROM conversations WHERE account=? AND conversation_id NOT IN (
                 SELECT conversation_id FROM conversations WHERE account=?
                 ORDER BY updated_at DESC, conversation_id ASC LIMIT ?)""",
            (account, account, MAX_CONVERSATIONS),
        )


def record(db, data, now):
    if not isinstance(data, dict) or data.get("product") != "antigravity":
        return "No identity"
    email = plain(data.get("email"), 254)
    if not email or data.get("agent_state") in ("authenticating", "error"):
        return "No identity"
    # Refuse ambiguous emails across Google, Enterprise and SSO rows.
    hits = matching_accounts(db,email)
    if not hits and email.count("@")==1 and not any(c.isspace() for c in email):
        auto=db.execute("SELECT value FROM preferences WHERE name='auto'").fetchone()
        if auto and auto[0]=="yes" and email.split("@")[0] and "." in email.split("@")[1]:
            with db:
                db.execute("INSERT OR IGNORE INTO accounts(label,email,kind) VALUES(?,?,'g')",
                           (email.split("@")[0][:48],email))
            hits=matching_accounts(db,email)
    if len(hits) != 1:
        return "Ambiguous email" if hits else "Not listed"
    key, seen, captured = hits[0]
    keep = db.execute("SELECT value FROM preferences WHERE name='save_conversations'").fetchone()
    if keep and keep[0] == "yes":
        header = conversation_header(data)
        if header:
            try:
                save_conversation(db, key, header, now)
            except sqlite3.OperationalError:
                pass
    rows = limits(data.get("quota"), now)
    fresh = seen is not None and 0 <= now - seen < HEARTBEAT
    ready = captured is not None and 0 <= now - captured < HEARTBEAT
    if not fresh or (rows and not ready):
        tier = plain(data.get("plan_tier"), 48)
        with db:
            db.execute("""UPDATE accounts SET last_seen=?, tier=coalesce(?,tier),
                            quota_json=coalesce(?,quota_json), quota_at=coalesce(?,quota_at),
                            quota_source=coalesce(?,quota_source)
                          WHERE id=? AND email=? AND last_seen IS ?
                          AND quota_at IS ? AND (SELECT count(*) FROM accounts WHERE email=?)=1""",
                       (now, tier or None, json.dumps(rows) if rows else None,
                        now if rows else None, "agy status line" if rows else None,
                        key, email, seen, captured, email))
    return "Linked"


def stamp(folder):
    # One rotating, owner-only file. Contains a Linux parent PID and uptime.
    tmp = None
    try:
        with open("/proc/uptime", encoding="ascii") as clock:
            now = int(float(clock.read().split()[0]))
        with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as handle:
            tmp = handle.name
            print(os.getppid(), now, file=handle)
        os.replace(tmp, os.path.join(folder,"status.tick"))
    except (OSError, ValueError, IndexError):
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def main():
    # The client supplies other metadata too. Never log stdin or open paths from it.
    result = "No update"
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        file = os.path.expanduser("~/.orbit-agy/accounts.sqlite3")
        if len(raw) <= MAX_INPUT and os.path.isfile(file):
            db = sqlite3.connect(file, timeout=0.08)
            try:
                payload = json.loads(raw)
                now = int(time.time())
                result = record(db, payload, now)
                if result == "Linked" and "--gate" in sys.argv and db.total_changes and limits(payload.get("quota"), now):
                    stamp(os.path.dirname(file))
            finally:
                db.close()
    except (OSError, sqlite3.Error, ValueError, OverflowError, RecursionError):
        pass
    print("Orbit | " + result)


if __name__ == "__main__":
    main()


def status_email(raw):
    """Only accept the explicit identity line from a successful login --status."""
    if len(raw)>16384:
        return None
    text = re.sub(r"\x1b\[[0-9;]*m","",raw.decode("utf-8","replace"))
    found = set()
    for line in text.splitlines():
        match = re.fullmatch(r"Signed in as\s+([\w.+%-]+@[\w.-]+\.[\w-]+)(?:\s+\([^()]*\))?\.?",line.strip(),re.I)
        if match and len(match[1])<=254:
            found.add(match[1].lower())
    return next(iter(found)) if len(found)==1 else None


def attributed(report, before, after):
    email, rows = report
    if len({x for x in (email,before,after) if x})>1:
        raise ValueError("CLI identity changed or conflicted during the read.")
    return email or (before if before and before==after else None), rows


def usage_tier(payload):
    # Only explicit plan labels. Authentication method and quota are unrelated.
    values = {plain(obj.get("plan_tier"),48) for obj in
              (payload,payload["command"]["data"])}
    values.discard("")
    return next(iter(values)) if len(values)==1 else None
