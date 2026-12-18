# Orbit 0.12 for Linux

Run `python3 -I orbit.py` from the unpacked project. The normal, minimizable
panel uses Tk (python3-tk on Debian or Ubuntu), Python 3.9+ and X11 or
XWayland. For a desktop shortcut, use absolute paths for Python and orbit.py.
Keep the supplied files together. Opening the panel does not run agy.

Point to a control or use Tab to focus it for a short explanation in the
bottom bar. To hide these hints, turn off **Settings > Show tips in the
bottom bar**. Login instructions, results and errors stay visible.
**More** contains reload, live quota, clear report, minimize and close.

## Compare five accounts

1. Choose **Import list**. Paste 1–10 addresses separated by lines, commas, spaces
   or semicolons. Reimporting keeps existing labels and dates. Use **Edit account**
   to rename a row, choose its Chrome profile, or remove it.
2. Install the official [Antigravity CLI](https://antigravity.google/docs/install/)
   1.5.22+ and verify it uses the account and plan you want before reading
   usage into Orbit.
3. Choose **Check usage**. Verify the executable on first use in this window.
   The button runs [`agy usage --json`](https://antigravity.google/docs/cli/commands/usage/)
   once in the background. It can contact Google. Row selection never determines
   which account it queries. Use `--agy /absolute/path/to/agy` if necessary.
4. A report with one matching Antigravity email saves automatically without
   moving your selection. Otherwise, review the possible matches. Verify
   the actual sign-in before saving. If unsure, close without saving.
5. Choose the **Model group**. A cell such as `35.8% / 1h 15m` means 35.8%
   left when measured, with 1 hour 15 minutes until the reported reset.
   Compare the two limits independently. Details show exact local reset
   times and model group names. A dash means there is no reading for
   that window. Extra groups stay separate. Unrecognized windows appear
   only in details.

![Reviewing a fictional CLI reading that omitted its email](reading.png)

Orbit checks the local database for changes every 1.5 seconds while mapped.
Countdowns update once per minute. **More > Reload saved data** rereads local data. No remote
polling occurs in the main window. Choose **More > Open live CLI quota**
for a floating window with separate refresh controls. It does not save text reports.

A snapshot becomes **Stale** after an hour or when its timestamp is in the
future. A past reset shows **Check again**. Orbit never assumes a refill,
spends quota to measure it, or queries all idle accounts. Each saved reading
is the most recent usable report for that account, so a missing bucket may
disappear on a subsequent report. An empty status update leaves quota intact.
**Last CLI activity** shows when the CLI last reported activity. Orbit
highlights recent activity for three minutes unless a warning takes priority. A manually linked report does not change that indicator.

### If usage is missing

Check the official command in a terminal. A signed-out CLI, an API-key
configuration, an older build or an unsupported output format may prevent
a reading. Orbit accepts successful usage command JSON with
`command.data.groups[].buckets[]`, up to 256 KiB. It reads reported fractions
or counts and explicit reset times or durations. It does not parse prose,
estimate balances from tokens or assume that all models share a limit.
A failed read leaves saved values alone. Try the optional status line below
if your client supports it. Avoid posting unredacted CLI output.

## Fill in dates without typing

Select **Set dates**, double-click the account, or press **Ctrl+K**.
Choose a plan, a source and one event (**Expires**, **Renews**, **Trial
ends** or **Promotion**). **Promotion** takes both an **Expires** date and a
**Renews** date and displays the nearer one in the table. Click **Choose date**
to open the calendar. Track the next relevant
event for each account. These fields are reminders you supply. The CLI's
tier label alone cannot establish a billing date.

- **Session ends** records a known sign-in deadline. A policy change can end
  access earlier.
- Use the day, hour and minute menus for a countdown, or select a date and
  exact local time. For a skipped or repeated local time, use a countdown.
  Choose **Clear** in a picker to remove that date.
- **Save & next** or **Ctrl+Enter** saves this account and opens the next.
  **Cancel** discards only the open form. Plan reminders are highlighted
  within seven days. Session deadlines use a 24-hour warning.

## Optional account observations from the CLI

Only enable this in a trusted installation directory. Keep the runtime
files together in a stable, user-owned location outside shared projects.

1. Import your Antigravity accounts. Each email should match just one row.
2. Choose **Settings > Connect agy**. Review the helper command and path,
   confirm and restart agy. Orbit adds the statusLine property to
   `~/.gemini/antigravity-cli/settings.json`. **Disconnect agy** removes
   only the exact configuration generated by this installation. Disconnect
   before moving the project. Other settings survive, formatting may change.
   Orbit leaves existing status commands and unsupported files untouched.
3. Use the interactive CLI normally. Its [status line](https://antigravity.google/docs/cli/statusline/)
   updates Orbit while the panel is closed, too. If you prefer manual setup,
   **Copy status line JSON** or `python3 -I orbit.py --status-config` gives
   the snippet to merge yourself. Never overwrite a custom command blindly.

For fewer clicks when you use **Login**, enable **Check usage after login** in Settings. This runs one usage request with
the same executable after successful sign-in. It cannot detect switches
made outside Orbit. If the report has no unique match, the panel displays unlinked CLI usage above the table. Verify the signed-in CLI email before selecting its row and choosing **Link to**. **Review usage** shows all limits. Orbit holds
the reading in memory until opened, another read or switch starts, or the
panel closes. Orbit never uses the intended switch target as proof.

For optional discovery, enable **Settings > Save new Google accounts reported by the agy status line**. New agy
emails create local rows. Disable discovery before deleting an entry
you want to keep out.

The CLI pipes a JSON object to a short-lived local command. That object can
include conversation metadata. Orbit uses the email to match an existing
entry and records only the observation time, plan tier and up to 32 quota
buckets with names, balances and reset times. It never opens transcript paths,
copies chats, saves raw input or reads authentication storage. The last valid
quota has its own timestamp. An activity update without quota cannot make
that reading appear fresh. No report history is retained by Orbit.

On Linux, a shell check consumes and drops rapid repeats from the same parent
for up to 60 seconds following a usable quota update. A single status.tick file
contains the last parent PID and system uptime in seconds. If the client
starts a different parent each time, activity updates and quota updates are
each throttled. A first usable quota report can follow an activity update
immediately. Identity changes within a minute can be
delayed until the next eligible event. The terminal helper runs independently
of window visibility. Disable it as described above to stop those invocations.

## Live quota overlay

Use an official [Antigravity CLI](https://antigravity.google/docs/install/)
with `login`, `login --status`, `logout` and `usage` (v1.5.22+ for usage).
Open the floating current CLI quota window from **More > Open live CLI quota**
or directly from a terminal with `python3 -I orbit.py --overlay`.

- **Ctrl+R** refreshes. **Auto** cycles between five minutes, fifteen minutes
  and off. Minimize to stop scheduling checks when the window is unmapped.
  An in-flight check can finish. Close or press Esc to return. A timeout
  occurs after 30 seconds.
- For direct overlay launch without terminal confirmation, pass absolute,
  verified paths:

    /usr/bin/python3 -I /absolute/path/Orbit/orbit.py --overlay --agy /absolute/path/agy

The official client can make network requests using the environment and OS
routing it inherits. Orbit does not set proxies, modify VPN rules, configure
exceptions or enforce a network allowlist. Keep your existing controls in place.
The live quota command buffers output temporarily during each check.

## Storage and verification

Orbit reuses ~/.orbit-agy/accounts.sqlite3. Opening the directory adds nullable
columns to existing databases, including v0.5. Close older Orbit windows
first. If the optional status line points to a different folder, update it
to this release after opening the new panel. The directory is local and unencrypted.
New databases on Linux use mode 0600 in a directory created with mode 0700.
Keep the directory private. Never put secrets into labels. No password, key,
session token, updater, injected code or background service is required.

Run `python3 -B -m unittest` here. GUI tests require a display. All tests use
fictional data and temporary directories. Real accounts, live CLI authentication,
enterprise policy enforcement and live Google usage reports are untested.

## Sign-in in the panel

**Login** checks the Antigravity CLI sign-in first. If `agy login --status`
already reports the selected email, Orbit skips logout and browser sign-in.
Otherwise it logs out if necessary and opens Google in your browser. Save your
work first. Active CLI sign-in state can change. Select the correct email in
Google and verify it in agy. The active CLI account is marked with `●` in the
account table and **Active in agy** in the details header.
Checking **Don’t ask again for these paths** makes later button clicks immediately start
the switch for the same resolved path. Reset under **Settings > Ask before
every login**. Path matching does not authenticate a replacement binary.
Protect that installation.

## Open agy

Click **Open agy** to launch the official Antigravity CLI in a separate Linux
terminal session in your home directory. Orbit verifies the executable path
once per window and passes no account data or sign-in flags. Orbit and `agy`
can close independently.

Terminal mode uses the first available Linux terminal emulator
(`x-terminal-emulator`, `gnome-terminal`, `kgx`, `ptyxis`, `konsole`,
`xfce4-terminal`, `alacritty`, `kitty`, `wezterm`, `foot`, `ghostty` or
`xterm`).

## Recent conversations

Turn on **Settings > Remember recent conversation headers from the agy status
line** (off by default) to keep up to 8 recent headers (`conversation_id`,
title, workspace folder and timestamp) per account as you use `agy`. Orbit
never opens transcript files or stores prompts or responses.

- Use the **Conversations** dropdown in the main panel to pick a recent thread
  for the selected account and click **Resume** to launch `agy --resume <id>`
  in a terminal in that thread's workspace folder (falling back to your home
  directory if the folder moved). **Resume** uses `agy`'s current sign-in and
  never switches accounts automatically. If a different account is currently
  active in `agy`, Orbit asks for confirmation before resuming.
- Click **Detach ↗** to open a floating **Orbit — Conversations** selector
  window with live search, a **Selected account / All accounts** toggle,
  **Resume in agy**, **Copy ID** and **Clear**.
- Use **More > Clear selected conversations** or **Clear** in the detached
  window to delete cached headers for an account.

## Chrome profiles on Linux

Choose **Edit account > Chrome profile**, or click **Match** (or **Settings >
Match Chrome profiles**) to match unassigned accounts automatically against
unique signed-in emails in Chrome's local `Local State` file. Chrome's display
name appears alongside the directory ID and in the **Browser** row under
Account details. Existing assignments follow the directory when the display
name changes. If names are unavailable, compare the directory with Profile Path
in `chrome://version`. Choose **System browser** to turn profile routing off.

Choose **Login**. Verify the executable paths and optionally check
**Don’t ask again for these paths**. Save work first. The official
CLI may log out a shared account before launching Google sign-in. Cancellation
can leave you signed out. Check the email on Google's screen before confirming.

For normal `agy login` only, Orbit supplies a temporary Linux browser launcher
via BROWSER and PATH-based xdg-open. This asks Google Chrome to open the
link in the selected profile. Some builds use an independent system portal.
If the wrong profile opens, cancel. Orbit can detect an unused launcher
after a successful login but cannot verify the browser's identity.
Verify the signed-in account in agy. No terminal is required.

### Sign-in window

Orbit requests a small Chrome app window for profile-based switches. On an
X11 display with `xprop` and `wmctrl`, it looks for a newly created Chrome
app window carrying a unique startup ID for up to 20 seconds. It requests
a normal window size and, after agy confirms sign-in, asks the window manager
to close that same window. It checks the ID again before closing.

Some Chrome builds or window managers drop the startup ID or ignore size
requests. Native Wayland windows cannot be managed by this X11 feature.
If the match fails, close the completed window yourself. Orbit never closes
a window based on focus, a shared browser process or page title. Choose
**Settings > Use a regular Chrome window and leave it open** to opt out,
including if Google requires a standard browser window.

## Identity and plan reporting

During login, the bottom left shows the intended email, label and browser
profile. Selecting another row does not change the login in progress.
The result replaces these instructions when sign-in ends.

![Orbit showing a fictional login target at the bottom left](login.png)

Orbit reads explicit signed-in email lines from successful agy login --status
checks. It warns on a different signed-in email. **Settings > Save new Google accounts after a confirmed CLI login** is optional
and off by default. Import enterprise identities first.

When reading usage, Orbit checks CLI status before and after. Matching emails
can identify a report with no email. Conflicts discard the report. Missing
identity still requires review. Orbit accepts explicit plan_tier fields in a
matched usage response or the connected status line. A manually configured
plan takes display priority. Billing dates still come from your records.
