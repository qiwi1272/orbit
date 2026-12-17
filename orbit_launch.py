"""Launch agy independently of the Tk process."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

CONVERSATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")

TERMINALS = (
    ("x-terminal-emulator", "-e"),
    ("gnome-terminal", "--"),
    ("kgx", "--"),
    ("ptyxis", "--"),
    ("konsole", "-e"),
    ("xfce4-terminal", "-x"),
    ("alacritty", "-e"),
    ("kitty", "--"),
    ("wezterm", "start", "--"),
    ("foot", "--"),
    ("ghostty", "-e"),
    ("xterm", "-e"),
)


def command(executable, terminal=True, extra=()):
    if not os.path.isabs(executable) or not os.path.isfile(executable) or not os.access(executable, os.X_OK):
        raise ValueError("Choose an executable file.")
    if terminal:
        for name, *flag in TERMINALS:
            emulator = shutil.which(name)
            if emulator and os.path.isabs(emulator):
                return [emulator, *flag, executable, *extra]
        raise ValueError("Install a terminal emulator to open this CLI.")
    return [executable, *extra]


def resume_command(executable, conversation_id):
    if not isinstance(conversation_id, str) or not CONVERSATION_ID.fullmatch(conversation_id):
        raise ValueError("Invalid conversation ID.")
    return command(executable, True, ("--resume", conversation_id))


def launch(args, cwd=None):
    # An intermediate interpreter exits immediately. No live child of Orbit
    # remains and the new session has no controlling terminal or inherited pipes.
    workdir = Path(cwd) if cwd and os.path.isabs(cwd) and os.path.isdir(cwd) else Path.home()
    subprocess.run([sys.executable, "-I", str(Path(__file__).resolve()), *args],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   cwd=workdir, timeout=5, check=True)


if __name__ == "__main__":
    subprocess.Popen(sys.argv[1:], start_new_session=True, close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
