# Orbit 0.17.0 for Linux

Start with [a local shell](../README.md#try-workspace) on Linux with
Python 3.9 or later. All four [runtimes](runtimes.md) use the Python
standard library. The browser assets ship with the daemon and Workspace.

| Goal | Where to start | What you need |
| --- | --- | --- |
| Run a shell or an agent in the browser | [Workspace](#workspace) | A browser and the shell or CLI you want to run |
| Change defaults on one host | [Settings & Remotes](#daemon-settings) | Controller access to that daemon |
| Review a worker's diff | [Worktrees](#review-a-worker-change) | Git and a repository with a commit |
| Preview a file | [Files](#browse-files) | A project directory or registered worktree |
| Check unpushed commits offline | [Git Remotes](#compare-git-remotes) | A Git project with a local tracking ref |
| Check worker capacity | [Shared servers](#shared-servers) | Codex or AGY installed on the project host |
| Check a group's activity from a terminal | [Coordination CLI](#coordination-cli) | A running Orbit daemon |
| Work on a second machine | [Standalone Workspace](#switch-between-daemons) | A daemon on that machine and an SSH forward |
| Monitor several machines | [Fleet Hub](#monitor-the-fleet) | A private list of daemon profiles |
| Move Orbit records | [Portable backup and restore](#portable-backup-and-restore) | Controller access and a private location for the export |
| Track plan dates and quotas | [Desktop panel](#desktop-panel) | Tk and an X11 or XWayland display |
| Upgrade an existing installation | [Storage and verification](#storage-and-verification) | A private backup of your Orbit directory |

## Workspace

From a full checkout or the `daemon` bundle, start the local daemon.

```sh
python3 -I orbitd.py
```

Open [Workspace](http://127.0.0.1:4780/) in a browser. One daemon serves
the browser client and runs sessions on that host. Keep `web/vendor/`
with the project for the bundled terminal renderer. In a full checkout
you can also choose **Workspace** in the desktop panel to start or open
the daemon. Opening the panel alone does not start it.

To try it without an agent CLI, choose **New project**. Give it a name
and the absolute path to an existing folder. Select **shell** as the
default harness and choose **Create project**. Click **+ shell** in the
project sidebar and run `pwd`. Check the directory before making edits.

The shell runs as the daemon user. The default loopback listener allows
local control without pairing. Use a trusted single-user host. Never run
Orbit as root or expose the console through a public proxy. Closing a
tab leaves sessions running. When running the daemon in the foreground,
save your work and press **Ctrl+C** in the launching terminal to shut it
down. Read the [security notes](../SECURITY.md) and
[pairing instructions](#personal-lan-access) before using another device.

![Coordinator Split with the Atlas project, two worker shells and their handoffs](workspace.png)

The screenshots use a fictional trail guide called Atlas. Its distance
filter omitted trails exactly 10 km away. The three shell sessions in
this example were created through the daemon. In the browser, use
**+ shell** for standalone terminals and the group dialog for agent CLIs.

### Daemon settings

Click the host badge and choose **Settings & Remotes**. Check the selected
host first. A controller can save changes and an observer can review them.

- Under **Session defaults**, choose the **Default harness** for new projects.
  For interactive Codex sessions, enter a **Default Codex profile** available
  on this host. Workspace preselects it when it appears in the profile list.
  You can change the selection before launch. Existing sessions keep running
  with their original options.
- Under **Forgejo** and **Network**, configure [Forgejo or Gitea and the LAN
  viewer](#read-only-panels). After **Save**, refresh the relevant panel to
  read the new host settings.
- Use **Add Profile** to [save a connection to another daemon](#switch-between-daemons).
  These connections live in `remotes.json`, separate from daemon defaults.

Orbit saves non-secret values in `~/.orbit-agy/settings.json` (mode `0600`).
**Save** sends only fields you changed. An **Env override** badge shows
the value the daemon uses in place of the saved one. Editing the saved
value leaves the override in effect. Run `orbit-ctl settings` to check
both values from a terminal.

### Coordinate a group

Use the official, unmodified CLIs and their sign-in flows. Keep credentials
on the project host. Orbit leaves authentication to each CLI. Never copy
OAuth state, share seats, automate account rotation or proxy model requests.
Check the [service boundaries](terms.md) before connecting an agent.

1. Install and sign in to `agy` or `codex` on the host. Choose **+ Group**
   in the project sidebar, give the group a name and select a coordinator.
   For a Git repository, choose **Isolate workers in Git worktrees** here
   if you want separate checkouts.
2. Choose **Create group**, then **+ Worker**. Give each worker a clear
   job. In Atlas, one worker reviews the comparison in `trails.py` and
   another adds a test for a trail at the exact limit.
3. In **Coordinator Split**, check the **Dispatch** target before sending.
   For tasks that touch different files, send each assignment to the
   corresponding worker. Filter the **Shared board** by text or event
   type and use **Collect handoffs → Coordinator** to pass results back.

### Shared servers

Open **Ops → Fleet** on the project host to see the Codex and AGY background
servers, active sessions, warnings and estimated worker capacity. A
controller can start a stopped server here. From a terminal, inspect
first with `python3 -I orbit_ctl.py shared`. Add `--start codex` or
`--start agy` to request a start. Check available memory again between
batches. The estimate cannot predict a build's peak memory use.

For interactive Codex workers, leave **Effort** at **Default** to use the
shared `app-server`. Orbit discovers named profiles from
`$CODEX_HOME/*.config.toml` (normally `~/.codex/`). Select **Codex profile**
in the group or worker dialog, or pass `--codex-profile NAME` to
`orbit-ctl spawn`. This passes `-p NAME` to Codex. An explicit `--effort`
adds a `-c` override and takes that worker off the shared server.
The separate `orbit-ctl --profile` option selects a daemon.

### Review a worker change

Each isolated interactive worker gets a checkout under
`.orbit-worktrees/` starting from the project's current commit. A worker
will not see uncommitted edits in another checkout. Save and commit any
shared starting changes before adding workers. A worktree separates edits.
Each worker still has the filesystem permissions of the daemon user.

![Worktrees showing the one-line distance filter change and its patch preview](worktrees.png)

In **Repo → Worktrees**, find the worker's session and select **Inspect**. Expand
**Patch preview**. Here, `orbit/2` is **0 ahead** and **Dirty**. The
worker changed `km < limit` to `km <= limit` without committing yet.
The commit count alone would miss this change.

Review the full change in Git if the preview is truncated. Bring the
reviewed commits together in your chosen checkout and rerun the tests
there. A passing test in a worker's checkout only describes that checkout.
After the worker exits, **Remove** deletes a clean checkout and keeps its
branch. Use **Preview prune** to see which unused checkouts qualify for
cleanup before removing them.

### Browse files

Choose **Files** beside the project name to browse its root. To read a
worker's copy of `trails.py`, choose **Repo → Worktrees**, then **Files** on that
worker's card. Check the scope badge before opening the file. Use the
breadcrumbs to go back up and **Show hidden** to include dotfiles.

The browser is read-only. Git markers appear when available. Text previews
apply redaction and stop at 64 KiB or 400 lines by default. A **Truncated**
badge means there is more to read. Binary content and sensitive filenames
such as `.env` have no preview. Orbit never follows symlinks in the browser.
Review text before sharing it, since redaction can miss sensitive values.

Markdown files open in a pure-DOM `Rendered | Raw` viewer (`web/md_viewer.js`)
that strips HTML comments, renders raw HTML as literal text, and blocks
external URLs and sensitive paths. Supported raster images (`PNG`, `JPEG`,
`WEBP`, `GIF`, up to `8 MiB`, no `SVG`) preview inline with zoom controls and
an `Open` link backed by `GET /api/projects/<id>/file-raw` with
`Content-Security-Policy: default-src 'none'`. In terminals, `Ctrl+Click`
(`Cmd+Click` on macOS) opens safe in-project file paths in **Files**; plain
clicks, text selection, and OSC-8 hyperlinks stay untouched.

For the same review from a terminal, substitute your project ID and the
worktree name from `orbit-ctl worktrees --project 1`.

```sh
orbit-ctl files list --project 1 --worktree worker-1
orbit-ctl files preview trails.py --project 1 --worktree worker-1
```

### Compare Git remotes

Choose **Repo → Git remotes** beside the project name. **Git Remotes** displays the
project's current branch, redacted fetch and push URLs and a comparison
with its upstream. Select a **Remote**, enter a **Branch** and choose
**Inspect** to compare `HEAD` with a different tracking branch. **Reset**
returns to the configured upstream.

For example, `orbit-ctl git-remotes --project 1 --remote origin --branch main`
shows how many commits are ahead of and behind the local copy of `origin/main`,
plus up to ten unpushed commits. This works offline, without a Forgejo or
Gitea account. Orbit never fetches or pushes here. The comparison is only
as current as the local refs. A missing tracking ref means there is no
comparison, even if both counts are zero.

### Follow the work

For one-shot tasks choose **Batch** on the group board. Queue up to 64 tasks
with dynamic RAM-aware concurrency up to 32 (with live host headroom guidance).
The browser batch uses the project root
even when interactive workers use separate worktrees. Use independent
tasks or reduce concurrency to one if they edit the same files. Clear
**Post to board** to keep result summaries off the shared board. An optional
**Cloud batch** provider is also available for dry-run planning by default;
live execution requires Coordinator-host opt-in and enforces hard `$1.00` and
`100 GB` caps (see
[orbitd-contract.md](orbitd-contract.md#opt-in-cloud-batch-provider-wave-15--0161)).

Check the group's health bar for pending handoffs. Use **Alt+1** through
**Alt+9** to select a session, **Alt+D** to focus dispatch and **Alt+S**
to open the group snapshot. **Timeline** combines
session starts and board events. Workspace search covers projects, groups,
session metadata and board posts. Open a session's **Log** to filter,
copy or download recent buffered output.

### Coordination CLI

From a full checkout or a `daemon` bundle, run `python3 -I orbit_ctl.py context`
to check the daemon ID, role, group, session and available capacity.
The client connects over loopback. Check that the host is reachable
and that you have the controller role before sending work.

To set up the [Orbit skill](../skills/orbit/SKILL.md) for Codex and AGY,
preview the local changes with `python3 -I orbit_ctl.py install-kit --dry-run`.
Review the destinations and any files it would remove, then install.

```sh
python3 -I orbit_ctl.py install-kit
```

By default the kit installs `~/.local/bin/orbit-ctl`, syncs `skills/orbit/`
to `~/.agents/skills/orbit/` and `~/.codex/skills/orbit/`, and updates
the Orbit block in `~/.codex/AGENTS.md`. Keep the source directory in
place and add `~/.local/bin` to your `PATH`. Use `orbit-ctl install-kit --status`
to check the installation and `orbit-ctl install-kit` to refresh it.
Install separately on each host that runs a coordinator.

Start a coordination session with `orbit-ctl context`. In these examples,
replace group `1` and session `7` with the IDs on the selected host.
Without the launcher, substitute `python3 -I orbit_ctl.py` for `orbit-ctl`.

```sh
orbit-ctl status --group 1 --runtime
orbit-ctl health --group 1
orbit-ctl digest --group 1
orbit-ctl search "tests" --group 1 --kinds events
orbit-ctl timeline --group 1
orbit-ctl log 7 --lines 100
orbit-ctl snapshot --group 1
```

To start an isolated worker, run the following on the machine that holds
the Git repository. The CLI creates the worktree locally. Use the returned
session ID for `send` and `tail`. Give the worker both IDs and the files
it owns. Use [`wait` with an event cursor](../skills/orbit/references/cli-reference.md#board-and-progress)
to distinguish new replies from earlier handoffs.

```sh
orbit-ctl spawn --harness codex --role worker --group 1 --worktree
```

To enforce [worker permissions](orbitd-contract.md#worker-tokens), start
the daemon with `--require-auth` or `--lan`. Default loopback mode lets
local clients act as controllers without a token. When authentication is
required, Orbit sets `ORBIT_TOKEN` according to the session role.

| Session role | Local CLI access |
| --- | --- |
| `standalone` | No token supplied |
| `coordinator` | Controller access over loopback using `local_token` |
| `worker` | Per-session loopback token for reading its own session and group and posting to its group's board with its own `session_id` |

Orbit revokes worker tokens on exit, discard, batch completion, role or
group change, and daemon shutdown. This adds protection for sandboxed
workers. Unsandboxed processes running as the daemon user still share
that user's permissions.

Workers should post only when instructed. Codex shared `app-server` tool
subshells do not inherit the PTY environment. Always pass `--group` and
`--session` explicitly. These IDs identify the group and author but grant
no access on their own.

```sh
orbit-ctl board --group 1 --session 7 --kind handoff --post "trails.py includes the 10 km boundary. Five tests passed."
```

The Markdown snapshot lists sessions and recent handoffs and summaries.
Logs are capped at 256 KiB and 2,000 lines. Older output may have rolled
out of the buffer. Review logs, diagnostics and snapshots before sharing,
even when redaction is enabled.

Use `python3 -I orbit_ctl.py doctor` for local diagnostics. Add `--network`
to check the configured services. To preview removal of clean orphaned
worktrees, run `python3 -I orbit_ctl.py prune --project 1` with your project
ID. Review the paths before adding `--apply`.

### Recover sessions and manage projects

On startup, Orbit marks stale sessions as exited and posts a state note to
each affected active group. Choose **Restart session** or run
`python3 -I orbit_ctl.py restart 7` to launch a replacement with a new ID.
Orbit prefers the saved worktree, then the saved working directory, then the
project root. Check the directory before continuing, especially if you
removed a worktree.

Open **Manage** to archive a project or group. Use **Show archived** to find
it again and **Restore** to bring it back. Archiving enables a separate
delete action with confirmation. Deleting a group removes its board and
detaches its sessions. Deleting a project removes its sessions, groups and
board events. Save any handoffs you need first.

## Switch between daemons

Use the standalone `workspace` runtime to work on several hosts in one
browser. Each `daemon` owns its own projects, sessions and board. Keep
repositories, processes and official CLI sign-ins on the execution host.

1. On the second host, start a loopback daemon with pairing enabled
   (`python3 -I orbitd.py --require-auth`). Use the
   [desktop SSH instructions](remote-dev.md) to forward its port 4780
   to `127.0.0.1:4781` on the desktop. Verify the SSH destination and
   compare the full `daemon_id` from `/api/health` at both ends.
2. In the **local** desktop daemon's Workspace, click the host badge,
   choose **Settings & Remotes** and save a profile named `dev` with URL
   `http://127.0.0.1:4781`. Profiles live on the selected daemon's host.
   On a desktop without a daemon, follow the [runtime guide](runtimes.md#use-a-desktop-as-a-multi-daemon-thin-client)
   to create the desktop profile file directly.
3. On the desktop, run `python3 -I orbit_workspace.py` and open
   [standalone Workspace](http://127.0.0.1:4790/). Choose **dev** in
   the **Host Switcher**. Pair privately when prompted. Check the host
   badge, role and working directory before typing. Session IDs are
   local to each daemon.

The router accepts only loopback targets and scopes pairing cookies to
each host. It has no separate login. **Tunnel required** means the profile
needs a loopback URL. If you see **Host offline** or **Daemon mismatch**,
stop sending input. Check the forward and the full daemon ID before
choosing **Reconnect**. The daemon's own page on port 4780 has no switcher.

Keep `~/.orbit-agy/remotes.json` private (mode `0600`). Observers can
read profile fields, including notes. Never store credentials there.
Saving a profile never starts SSH. To generate a command for review,
save the SSH destination and local port too, then use **Copy**.
From a fresh desktop terminal outside Orbit, `orbit-ctl --profile dev context`
uses the desktop profile. It changes the target URL only. Browser pairing
does not grant CLI access. For a paired host, run `orbit-ctl context`
in an authorized Orbit session on that host.

### Monitor the fleet

Open **Ops → Fleet** or run `orbit-ctl fleet` to compare daemon availability and
active session counts. Use `orbit-ctl capabilities` for the selected
daemon's ID, version, role and supported features.

For a separate read-only dashboard, run `python3 -I orbit_hub.py` on a
monitoring host with its own remote profiles. The [Fleet Hub](fleet-hub.md)
defaults to `http://127.0.0.1:8080/` and can also show a LAN status feed
or [local snapshots with telemetry and action queues](fleet-hub.md#publish-status-snapshots).
It has no login and cannot dispatch work. Keep it
on loopback and use SSH to view it from another machine.

## Portable backup and restore

Use **Ops → Backup** as a controller to transfer records between daemons.
The redacted `schema: 1` JSON covers the entire selected daemon, even
when a group is open. It can contain account emails, project paths,
preferences, session metadata and board history. Keep it private and
outside Git. Conversation headers are optional. The CLI can also include
host-specific preferences with `--include-host-paths`. Transfer repositories
separately. Running processes, terminal buffers and CLI credentials stay
on the original host.

1. Choose **Export JSON** on the source. Make a separate backup of the
   destination before changing it.
2. Select the destination host, open **Ops → Backup** and choose the source file.
   Leave **Import mode** at **merge**. Use **Add remap** for any directory
   prefixes that changed. The longest complete directory match wins.
3. Choose **Preview import**. Review record counts, warnings and missing
   project directories. Preview again after changing any settings.
4. Choose **Apply import** only after confirming the destination and preview.
   Verify project paths and groups. Newly imported sessions are marked
   **exited**. Restart only the ones you need.

**Replace clears existing accounts, preferences, projects, groups,
sessions, board events and conversation headers**, including records
omitted from the export. Reserve it for a deliberate full restore.

For the CLI equivalent, choose an unused private filename on the client.
Run the first command against the source, then the second against the
destination with the file available locally. The CLI writes the file
with mode `0600`. Substitute your own directory prefixes.

```sh
orbit-ctl export --out "$HOME/orbit-source.json"
orbit-ctl import "$HOME/orbit-source.json" --mode merge --remap "$HOME/Projects=/srv/projects"
```

The import previews changes by default. Repeat the reviewed import
command with `--apply` to save the changes. See
[moving metadata between hosts](remote-dev.md) for a walkthrough.

## Read-only panels and personal LAN access

The daemon can read Forgejo, Gitea and LAN status while listening on loopback.
Connecting your own device directly to the daemon is a separate choice.

### Read-only panels

The optional **Forgejo** panel reads commits, CI checks and open pull
requests from Forgejo or Gitea. [Local Git comparisons](#compare-git-remotes)
work independently. To enable remote monitoring, open **Settings & Remotes**.

1. Enter the server base URL under **Forgejo URL** and up to 32 `owner/repo`
   names under **Repositories**, separated by commas or new lines. Use a
   trusted HTTPS server or a local tunnel.
2. Leave **Provider** on `auto` for detection. Choose `gitea` explicitly if
   the server returns only a version number. The fallback is `forgejo`.
   Choose `git` for local inspection only.
3. Store a read-only token on the daemon host in `~/.orbit-agy/forgejo.token`
   with mode `0600`. For a different private file, enter its absolute path in
   **Token file path**. Never paste the token into the form.
4. Choose **Save**, then open **Ops → Forge** or run `orbit-ctl forgejo --refresh`.
   Check the default branch and head commit before relying on the CI results.

To override saved values at launch, set the daemon's environment. For a
tunnel on port 3000, replace the example repository names.

```sh
export ORBIT_FORGEJO_URL=http://127.0.0.1:3000
export ORBIT_FORGEJO_REPOS=owner/app,owner/contracts
python3 -I orbitd.py
```

`ORBIT_FORGEJO_PROVIDER` and `ORBIT_FORGEJO_TOKEN_FILE` override the
provider and file path. The **Ops → LAN** panel reads hosts and venues from
`/status.json` under **LAN viewer URL** (default `http://127.0.0.1:8080`,
overridden by `ORBIT_LAN_VIEWER_URL`). Both panels accept loopback or private
IPv4 addresses. Prefer loopback or a local tunnel. Enable **Use mullvad-exclude**
or set `ORBIT_MULLVAD_EXCLUDE=1` only if you intend the installed helper
to bypass the VPN for private, non-loopback requests.

### Personal LAN access

Prefer a [loopback SSH forward](remote-dev.md) with pairing enabled.
For pairing on loopback alone, run `python3 -I orbitd.py --require-auth`.
For direct access from your own devices, `--lan` or a non-loopback
`--host` requires TLS by default. Use a certificate valid for the host
and trusted by your device. The `--tls-key` must be a regular file owned
by the daemon user with owner-only permissions (use `0600`). Neither the
key nor any parent directory may be a symlink. Start the daemon in a
private terminal with no output logging.

```sh
python3 -I orbitd.py --lan --observer-token --tls-cert cert.pem --tls-key key.pem
```

The explicit `--allow-insecure-lan` flag permits HTTP while still requiring
authentication. Plaintext exposes pairing tokens and terminal traffic
to interception. Orbit sends a Content Security Policy (CSP) on HTTP
responses and adds HTTP Strict Transport Security (HSTS) for one year
over TLS.

Open the host's HTTPS address on your device. In the browser's pairing
dialog, enter the token shown in the private terminal for the intended role.
A controller can run commands as the daemon user and change projects.
An observer can read terminal output, account metadata, project paths,
diffs and board posts. Use this console only for your own access.

Keep pairing tokens out of commands, environment variables, logs and
screenshots. Keep session environments private. Within a 60-second window,
5 failures from one IP pause pairing for that IP and 20 failures globally
pause pairing for everyone. If you receive HTTP `429`, wait for failures
to expire before retrying. Orbit treats IPv4-mapped IPv6 addresses as
IPv4 and binds each non-loopback browser cookie to the pairing IP. Pair
again if your device's IP changes.

To sign out all browsers, choose **Orbit → Revoke all browser sessions**
(shown when loopback auth is enabled) or send `POST /api/auth/revoke-all` as a
controller over loopback. Orbit closes all non-loopback WebSockets and any
WebSockets owned by revoked sessions. The coordinator's `local_token`, worker tokens
and pairing tokens remain valid. Login and CLI settings remain local to
the host.

## Desktop panel

Run `python3 -I orbit.py` from the unpacked project. The normal, minimizable
panel uses Tk (python3-tk on Debian or Ubuntu), Python 3.9+ and X11 or
XWayland. For a desktop shortcut, use absolute paths for Python and orbit.py.
Keep the supplied files together. Opening the panel does not run agy.
The `accounts` bundle runs independently. To use its **Workspace**
shortcut, start a separate local daemon first.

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
highlights recent activity for three minutes unless a warning takes priority.
A manually linked report does not change that indicator.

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

![The Set dates dialog for a fictional account with a renewal date and no session deadline](dates.png)

## Optional account observations from the CLI

Only enable this in a trusted, user-owned installation directory outside
shared projects. Use the full checkout for the Linux status line because
it needs `orbit_gate.sh`. Keep that installation in place while connected.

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

Enable **Check usage after login** in Settings to run one usage request
with the same executable after a successful **Login**. This setting cannot
detect switches made outside Orbit. If the report has no unique match,
the panel displays unlinked CLI usage above the table. Verify the signed-in
CLI email before selecting its row and choosing **Link to**. **Review usage**
shows all limits. Orbit holds the reading in memory until you open it,
start another read or switch, or close the panel. Orbit never uses the
intended switch target as proof.

For optional discovery, enable **Settings > Save new Google accounts
reported by the agy status line**. New agy emails create local rows.
Disable discovery before deleting an entry you want to keep out.

The CLI pipes a JSON object to a short-lived local command. If you enable
[recent conversations](#recent-conversations), Orbit keeps up to eight
conversation headers per account. For a quota update it uses the email to
match an existing entry and records the observation time, plan tier and up to 32 quota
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
- For direct overlay launch without terminal confirmation, pass absolute
  paths after verifying both executables.

  ```sh
  /usr/bin/python3 -I /absolute/path/Orbit/orbit.py --overlay --agy /absolute/path/agy
  ```

The official client can make network requests using the environment and OS
routing it inherits. The optional routing helper for the
[read-only panels](#read-only-panels) does not apply to the CLI.
The live quota command buffers output temporarily during each check.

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
title, workspace folder and timestamp) per account as you use `agy`. The
status line helper ignores transcript files, prompts and responses.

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

Orbit reads explicit signed-in email lines from successful `agy login --status`
checks. It warns on a different signed-in email. **Settings > Save new
Google accounts after a confirmed CLI login** is optional and off by
default. Import enterprise identities first.

When reading usage, Orbit checks CLI status before and after. Matching emails
can identify a report with no email. Conflicts discard the report. Missing
identity still requires review. Orbit accepts explicit plan_tier fields in a
matched usage response or the connected status line. A manually configured
plan takes display priority. Billing dates still come from your records.

## Storage and verification

By default the daemon and accounts panel on the same host share
`~/.orbit-agy/accounts.sqlite3`. This directory is local and unencrypted.
Orbit creates the directory with mode `0700` and the database with
mode `0600`. Keep secrets out of labels, titles, prompts and board posts.

Before upgrading, save your work, pause status updates and close the panel
and daemon. Back up `~/.orbit-agy/` privately while nothing is writing to it.
Disconnect the optional status line before moving the installation, then
reconnect from the new panel. Keep each machine's `daemon-id` on that
machine. Use a [portable export](#portable-backup-and-restore) to move
records between hosts.

For a downloaded release archive, place its matching `SHA256SUMS` file
beside it. On Linux, run `sha256sum --check --ignore-missing SHA256SUMS`
from that folder. Confirm the **exact filename** you downloaded reports
`OK` before extracting it. For individual runtime bundles,
[verify the SHA-256 manifest](runtimes.md#verify-and-package-a-release).

From a full checkout, run `python3 -B -m unittest discover -s tests -v`.
GUI tests require a display. See [test requirements](../CONTRIBUTING.md#tests).
The suite uses fictional data and temporary directories. It does not test
real accounts, live CLI authentication, enterprise policies or live Google
usage reports.
