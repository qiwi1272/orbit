# Orbit

A Linux panel for checking Antigravity CLI (`agy`) accounts side by side.
See the last reported quota, the five-hour and weekly reset times, and your
next plan date together.

![Orbit showing fictional account deadlines and quota snapshots](docs/panel.png)

## Try the local panel

From the unpacked project directory, run the following with Python 3.9+
and Tk on X11 or XWayland. On Debian or Ubuntu the Tk package is
`python3-tk`. No pip packages or sign-in are required.

```sh
python3 -I orbit.py
```

1. Choose **Import list** and paste your email addresses (or **+ Add account**
   for one row at a time).
2. Choose **Settings > Connect agy** and restart agy once. The interactive
   CLI can then update matching accounts even with the panel closed.
   To check once after sign-in, turn on **Settings > Check usage after login**.
   For a manual check, **Check usage** runs Google's [`agy usage --json`](https://antigravity.google/docs/cli/commands/usage/)
   for the signed-in Antigravity CLI account. Unique email matches save automatically.
   If the report omits the email, choose the matching account yourself.
3. Choose **Model group** to compare the same limits across accounts.
   Remaining amounts and resets come from the CLI and are read-only.
4. Double-click a row or press **Ctrl+K** for **Set dates**. Pick the event
   and date from your billing or admin record. **Save & next** steps
   through the list. Leave unknown dates blank.

![Calendar-based plan and session reminders for a fictional account](docs/dates.png)

Choose **Open agy** to launch `agy` in a terminal independently using its
current sign-in.

To track and resume recent `agy` threads per account, enable **Settings >
Remember recent conversation headers from the agy status line** (off by default).
Use the **Conversations** bar to **Resume** a thread in `agy` (`agy --resume`)
or choose **Detach ↗** for a floating, searchable Conversation Selector window.
If a different account is currently active in `agy`, Orbit warns you before
resuming.

Choose **Login** to sign in through the Antigravity CLI. Save your work first.
If `agy login --status` confirms you are already signed into that account,
Orbit skips logout and browser sign-in. Otherwise the CLI signs out before
Google opens. The active CLI account is marked with `●` in the table. The
bottom left shows the email to choose, the account label and the browser profile.

Hover over a control or focus it with the keyboard for a short explanation.
Turn off **Settings > Show tips in the bottom bar** to hide those hints.
Login instructions and status messages stay visible.

For Chrome profiles, Orbit requests a compact sign-in window. Automatic
resizing and closing require a matching X11 startup ID, `xprop` and `wmctrl`.
See the [sign-in window guide](docs/guide.md#sign-in-window).

The panel can be minimized. Opening it never runs a quota check. **More > Reload saved data**
rereads local data. For automatic updates from interactive agy sessions,
see the [optional status line setup](docs/guide.md#optional-account-observations-from-the-cli).
The local directory is unencrypted. Use a separate Linux user on shared machines.

## Optional CLI features

| Command | What happens |
| --- | --- |
| `python3 -I orbit.py --overlay` | Display the current CLI quota and open Accounts ▾ |
| `python3 -I orbit.py --status-config` | Print an opt-in configuration snippet for CLI snapshots |

Install the [official CLI](https://antigravity.google/docs/install/) separately
for live features. Quota reporting needs agy 1.5.22 or later. The overlay
can contact Google through the CLI. Recent means an agy status line report arrived in
the last three minutes. Selecting a saved row displays details only.

Choose a named native Google Chrome profile under **Edit account** (or click
**Settings > Match Chrome profiles** to match unassigned accounts by Chrome
profile email) for direct browser launch on compatible Linux systems. You can
skip the confirmation for trusted paths and restore it under **Settings > Ask
before every login**. Google handles sign-in. Orbit never rotates accounts on
quota exhaustion.

Read the [setup and usage guide](docs/guide.md), [privacy notes](PRIVACY.md)
and [service terms review](docs/terms.md) before enabling integrations.

## Project

[Contributing and tests](CONTRIBUTING.md) · [Security](SECURITY.md) ·
[Changes](CHANGELOG.md) · [MIT license](LICENSE)

Inspired by [elviscjn-cjn and the Antigravity Context Viewer contributors](ACKNOWLEDGMENTS.md).
Orbit is an independent project. Google does not sponsor or endorse it.
