"""Optional Antigravity lifecycle hook for Linux desktop notifications."""
import json
import os
import shutil
import sqlite3
import subprocess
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


def summary(payload):
    if not isinstance(payload, dict):
        return "Antigravity", "Agent update"
    email = plain(payload.get("email"), 254)
    label = account_label(email)
    title = f"Antigravity · {label}" if label else "Antigravity"
    event = plain(payload.get("hook_event_name") or payload.get("event"), 48)
    workspace = payload.get("workspace")
    folder = ""
    if isinstance(workspace, dict):
        folder = plain(workspace.get("project_dir") or workspace.get("current_dir"), 512)
    if not folder:
        folder = plain(payload.get("cwd"), 512)
    place = os.path.basename(folder.rstrip("/")) if folder else ""
    body = "Turn finished" if event in ("", "Stop", "AfterAgent", "Notification") else event
    if place:
        body = f"{body} in {place}"
    return title, body


def notify(payload):
    binary = shutil.which("notify-send")
    if not binary or not os.path.isabs(binary):
        return False
    title, body = summary(payload)
    try:
        subprocess.run(
            [binary, "-a", "Orbit", title, body],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=3, check=False,
        )
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def main():
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        payload = json.loads(raw) if len(raw) <= MAX_INPUT and raw.strip() else {}
        notify(payload)
    except (OSError, ValueError, OverflowError, RecursionError):
        pass


if __name__ == "__main__":
    main()
