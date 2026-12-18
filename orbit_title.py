"""Optional Antigravity CLI terminal title helper. No network or credential access."""
import json
import os
import sqlite3
import sys

MAX_INPUT = 262144


def plain(value, max_chars):
    if isinstance(value, str) and len(value) <= max_chars and value.isprintable():
        return value.strip()
    return ""


def account_label(email):
    if not email:
        return ""
    file = os.path.expanduser("~/.orbit-agy/accounts.sqlite3")
    if os.path.isfile(file):
        try:
            db = sqlite3.connect(file, timeout=0.05)
            try:
                rows = db.execute("SELECT label FROM accounts WHERE email=? LIMIT 2", (email,)).fetchall()
                if len(rows) == 1:
                    label = plain(rows[0][0], 32)
                    if label:
                        return label
            finally:
                db.close()
        except (OSError, sqlite3.Error):
            pass
    return email.split("@")[0][:24]


def format_title(payload):
    if not isinstance(payload, dict):
        return "agy"
    email = plain(payload.get("email"), 254)
    label = account_label(email)
    state = plain(payload.get("agent_state"), 24)
    workspace = payload.get("workspace")
    folder = ""
    if isinstance(workspace, dict):
        folder = plain(workspace.get("project_dir") or workspace.get("current_dir"), 512)
    if not folder:
        folder = plain(payload.get("cwd"), 512)
    place = os.path.basename(folder.rstrip("/")) if folder else ""
    parts = []
    if label:
        parts.append(f"[{label}]")
    if state:
        parts.append(state)
    if place:
        parts.append(place)
    return " · ".join(parts) if parts else "agy"


def main():
    title = "agy"
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(raw) <= MAX_INPUT and raw.strip():
            title = format_title(json.loads(raw))
    except (OSError, ValueError, OverflowError, RecursionError):
        pass
    print(title)


if __name__ == "__main__":
    main()
