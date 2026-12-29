# Changes

## 0.17.0 · 2026-12-28

- **Safe Markdown & raster image viewer + `Ctrl+Click` terminal paths (Wave 17):**
  - Added strictly scoped `GET /api/projects/<id>/file-raw` in `orbit_lib/orbit_files.py`
    and `orbitd.py` (PNG/JPEG/WEBP/GIF only up to `8 MiB`, magic-byte verified,
    `O_NOFOLLOW` pinned, `Content-Security-Policy: default-src 'none'` preserved
    through `orbit_workspace.py`, `X-Content-Type-Options: nosniff`,
    `Cache-Control: no-store`, blocked `403` for worker tokens; SVG/HTML/PDF rejected).
  - Added pure-DOM Markdown renderer (`web/md_viewer.js`, zero `innerHTML`,
    strips HTML comments, renders raw HTML as literal text, blocks external
    URLs/images) and wired `Rendered | Raw` toggle, live raster image zoom &
    safe `rel="noopener noreferrer"` Open link, and optional `#L` line jump
    into `web/files_ui.{js,css}`.
  - Added conservative `Ctrl+Click`/`Cmd+Click`-only in-project file path links
    in xterm.js (`web/term_links.js`), suppressed xterm's built-in OSC-8
    hyperlink opener (`linkHandler: {activate() {}}`), and kept plain clicks
    and text selection untouched.
  - Added SQLite `PRAGMA busy_timeout=5000` in `orbit_lib/orbit_db.py` and a
    bounded in-memory `O_NOFOLLOW`-verified static asset `ETag` cache in
    `orbitd.py`.
- Consolidated five top-bar ops pills (`LAN`, `Forgejo`, `Doctor`, `Backup`,
  `Fleet`) into one accessible tabbed **Ops** hub (`web/ops_hub.{js,css}`)
  with lazy per-tab mounting, keyboard navigation, and remembered active tab;
  consolidated project **Worktrees** and **Git remotes** into a unified
  **Repo** tabbed modal alongside **Files**, **Manage**, and **+ Worker**.
- Added controller-only **Revoke all browser sessions** (`POST /api/auth/revoke-all`)
  inside the **Orbit** host dialog when loopback auth is enabled.
- Lazy-loaded modal JS modules and stylesheets on demand (cutting initial
  page-load requests) and throttled background `/api/accounts` polling to
  every 5th tick (still refreshing on demand and on manual Refresh).
- Added strong SHA-256 `ETag` + `If-None-Match` → `304 Not Modified` with
  `Cache-Control: private, no-cache` on static web assets in both `orbitd.py`
  and `orbit_workspace.py` while keeping `Cache-Control: no-store` strictly
  on `/api/*` responses and retaining all CSP/HSTS/XFO security headers.
- Shortened full 40-char base SHAs in Worktrees diff headings to 8-char
  short SHAs with full-SHA tooltips and tightened card/action wrapping in
  `web/panels.{js,css}`.
- Added disposable fictional `"Atlas"` demo workspace seeder and headless
  screenshot capture helper (`scripts/orbit_demo.py`).

## 0.16.1 · 2026-12-28

**Waves 15 & 15.1** add opt-in Coordinator-host cloud-batch execution (dry-run
by default, hard budget/scan ceilings, zero credentials in Orbit), merge live
LAN viewer status with atomic local snapshots on the Fleet Hub, and harden LAN
transport, pairing, session revocation, worker token scoping, and module
shadowing diagnostics.

- **LAN-distrust & worker-scope hardening (Wave 15.1):**
  - Refused plaintext `--lan` / non-loopback binds by default in `orbitd.py`
    unless `--tls-cert` and `--tls-key` (validated as a regular owner-only
    `0600` file pinned via `O_NOFOLLOW`) are supplied, or `--allow-insecure-lan`
    is explicitly opted in. Added strict `Content-Security-Policy` headers on
    all responses and `Strict-Transport-Security` when TLS is active.
  - Added a global pairing failure window (`20/60s`) alongside the bounded
    per-IP `5/60s` window, IPv4-mapped IPv6 peer normalization, IP-bound
    non-loopback browser cookies (keeping loopback sessions unbound across
    `127.0.0.1`/`::1`), and loopback-only `POST /api/auth/revoke-all` to
    revoke all browser sessions and close non-loopback WebSockets without
    restarting `orbitd`.
  - Cryptographically scoped child `ORBIT_TOKEN` by role when `--require-auth`
    or `--lan` is active: `standalone` receives no token, `coordinator`
    receives loopback `local_token`, and `worker` receives a per-session
    loopback token limited to own session/group reads and own `session_id`
    board posts (revoked on exit, discard, spawn failure, batch completion,
    role/group `PATCH`, and daemon shutdown).
  - Added read-only `module_shadowing` check in `orbit_lib/orbit_doctor.py` to
    detect stale top-level `orbit_*.py` files shadowing `orbit_lib/` modules.
- Added `orbit_lib/orbit_cloud_batch.py`, `GET /api/cloud-batch/status`,
  `POST /api/groups/<id>/cloud-batch`, and `provider: "cloud"` support on
  `POST /api/groups/<id>/batch` (plus `cloud_batch` in `GET /api/capabilities`
  and extended Workspace proxy timeout on `/api/groups/<id>/cloud-batch`).
  Live execution is OFF by default and requires an explicitly configured
  Coordinator-host runner; dry-run offline planning works with zero network
  access. Hard ceilings enforce `<= $1.00` USD (`$0.05` default) and
  `<= 100 GB` (`25 GB` default), reject forbidden credential patterns, and
  emit redacted `<= 1200`-char board summaries plus `schema: 1` hub telemetry
  snapshots.
- Extended the Workspace Batch modal (`web/workspace_ops.{js,css}`) with a
  **Provider** selector (`Local CLI` default vs `Cloud batch`) exposing
  bucket, budget, scan, worker, dry-run, and hub-telemetry controls with
  live-disabled host guards.
- Added `orbit-ctl cloud-batch [status|run]` and `orbit-ctl hub-publish`
  plus updated `skills/orbit/` documentation.
- Updated `orbit_hub.py` so `--lan-viewer-url` and `--snapshot-dir` can be
  used together (merging live viewer hosts/venues with atomic `0600`
  `os.replace` local snapshots, keeping local sources visible even when the
  viewer is unreachable), added `--publish-snapshot DIR NAME [--input FILE]`
  CLI publishing, enriched Telemetry cards with optional metric notes and
  source timestamps/summaries, and hardened `api_key` / token-prefix
  redaction in `orbit_lib/orbit_lan_viewer.py`.

## 0.16.0 · 2026-12-28

**Waves 13, 14 and 14.1** bring daemon settings, Git comparisons and file
previews into Workspace. If upgrading from 0.15.0 or earlier, extract into
a [fresh directory](README.md#upgrading).

- Open [Settings & Remotes](docs/guide.md#daemon-settings) to set defaults
  on the selected daemon. Forgejo, Gitea and the LAN viewer use the effective
  settings live. New projects pick up the default harness and interactive
  Codex sessions preselect the saved profile when available.
- The daemon saves non-secret values in `settings.json` (mode `0600`).
  Environment overrides take precedence. Workspace sends only changed
  fields in `PATCH /api/settings` so saving one tab preserves unrelated
  edits in another. An unchanged form sends no request.
- Added Gitea detection alongside Forgejo. The [offline Git remotes panel](docs/guide.md#compare-git-remotes)
  shows redacted URLs, ahead and behind counts and up to ten unpushed
  commits using local refs. Inspection never fetches or pushes.
- The read-only [Files browser](docs/guide.md#browse-files) opens a project
  or registered worktree with Git markers and bounded, redacted text previews.
- Added `orbit-ctl settings`, `git-remotes` and `files`. The daemon advertises
  `settings`, `git_remotes` and `files` in `GET /api/capabilities`.
- [Fleet Hub](docs/fleet-hub.md#publish-status-snapshots) displays read-only
  **Action queue** and **Telemetry** cards. `write_snapshot_atomic` publishes
  `schema: 1` snapshots with `os.replace`.
- Tightened import checks for the Workspace, Hub and accounts bundles.
  Git URL redaction now calls `re.split` with `maxsplit=1` to avoid a
  Python 3.14 deprecation warning.

## 0.15.1 · 2026-12-28

**Upgrading from 0.15.0 or earlier** — Extract 0.15.1 into a
[fresh directory](README.md#upgrading). Leftover `orbit_*.py` files at the
top level can shadow modules in `orbit_lib/`.

- Reorganized internal Python modules into `orbit_lib/` (23 modules plus an
  empty `__init__.py`) while keeping all 6 public entrypoints (`orbitd.py`,
  `orbit_workspace.py`, `orbit_hub.py`, `orbit.py`, `orbit_ctl.py`,
  `orbit_runtimes.py`) and 4 external hook scripts (`orbit_status.py`,
  `orbit_title.py`, `orbit_notify.py`, `orbit_gate.sh`) at the repo root so
  existing launchers and hooks keep working unchanged.
- Extended `orbit_runtimes.py` with nested `O_NOFOLLOW` verification,
  subpackage `forbidden_imports` checking, `"orbit_lib"` overlap protection,
  and nested `orbit_lib/` SHA-256 bundle export.
- Run 1–64 structured tasks per batch with 1–32 concurrent workers.
  **Auto** uses available RAM, live Codex shared-server mode and the active
  worker count to choose concurrency. Workspace shows host capacity and omits
  `max_concurrency` in Auto mode so 0.15.0 daemons can use their own default.
- Board posts and session kills stay responsive while a batch runs. The
  Workspace proxy waits longer for batch replies. The Batch dialog displays
  concise errors as plain text, including HTTP 413 for oversized requests.
- Expanded Workspace Grid view from 2×2 (4 panes) to a dynamic up-to-16-pane
  grid with multi-column Coordinator Split scaling for 8–16+ worker groups.
- Inline `agy` and `codex` sessions preserve scrollback and text selection
  at every replay size. Workspace no longer forces the alternate screen or
  mouse capture. It enables `autoRepaint` only when the replay contains an
  alternate-screen entry sequence.
- Codex uses bracketed paste by default for multiline submissions, including
  initial prompts, group dispatches and direct input. A per-PTY lock keeps
  keystrokes from interrupting a paste between chunks or during the pause
  before Enter, which scales with prompt size and line count. On cancellation, Orbit tries
  to close an open paste with `\x1b[201~`. Group dispatch reports the exact
  `bytes_written` for each successful delivery.
- The LAN panel now shows a generic `LAN -> 8080/tcp` hint. The
  [daemon contract](docs/orbitd-contract.md) covers the new input and batch
  behavior, and the [Orbit skill](skills/orbit/SKILL.md) now uses the same
  per-worker RAM estimates as the daemon.

## 0.15.0 · 2026-12-27

One [local daemon](README.md#try-workspace) still gives you a complete
Workspace. You can now switch between project hosts from one browser,
monitor them from a separate dashboard and move Orbit records between them.

- Choose from four [runtime bundles](docs/runtimes.md) — `daemon`,
  `workspace`, `hub` and `accounts`. `orbit_runtimes.py` verifies module
  boundaries, exports SHA-256 manifests and generates systemd units for
  the three web services.
- Run the standalone [Workspace](docs/guide.md#switch-between-daemons)
  with `orbit_workspace.py`. The **Host Switcher** shows the active host
  and role. The router scopes pairing cookies to each host and warns
  when the daemon ID changes or the connection drops.
- Save [remote daemon profiles](docs/remote-dev.md) in a private file.
  Review the generated SSH command, start the tunnel yourself and select
  the forwarded endpoint with `orbit-ctl --profile`.
- Check or start [shared Codex and AGY servers](docs/guide.md#shared-servers)
  from **Fleet** or `orbit-ctl shared`. Review estimated worker capacity
  and use named Codex profiles (`-p`) for interactive sessions.
- Inspect daemon identity, role and features with `orbit-ctl capabilities`.
  Compare active sessions with `orbit-ctl fleet` or run the read-only
  [Fleet Hub](docs/fleet-hub.md) with `orbit_hub.py`.
- Use [Backup & Restore](docs/guide.md#portable-backup-and-restore) to
  export redacted `schema: 1` JSON, remap directory prefixes and preview
  a merge or replacement. Restored sessions start in the exited state.
- Set up coordinators with `orbit-ctl install-kit` and check the target,
  group and capacity with `orbit-ctl context`. The daemon and Workspace
  bundles include the [Orbit skill](skills/orbit/SKILL.md) and its CLI
  reference.
- Follow [group activity](docs/guide.md#follow-the-work) on the selected
  daemon with batch progress, health checks, search, timelines, redacted
  log downloads and handoff digests. **Doctor** now checks shared servers.
- Orbit now waits half a second between pasting a Codex prompt and sending Enter.
  Audited wave cherry-picks preserve SSH and GPG signing settings and
  support an explicit `no_gpg_sign` option.
- Keep [Forgejo monitoring](docs/guide.md#read-only-panels) opt-in with
  empty server and repository defaults. Set `ORBIT_FORGEJO_URL` and
  `ORBIT_FORGEJO_REPOS` to enable it. Forgejo VPN exclusion requires
  `ORBIT_MULLVAD_EXCLUDE=1`. Public examples use generic hosts, paths and
  repository names. Release checks cover private identifiers and bundle hashes.

**Upgrading from 0.14.1** — Back up [local data](docs/guide.md#storage-and-verification)
first. The 0.15.0 CLI lacks the older `--token-file` option. For a paired
daemon, use [browser pairing](docs/guide.md#personal-lan-access) and keep
the startup terminal private. Check the [LAN viewer's routing](docs/guide.md#read-only-panels)
separately from Forgejo before using a non-loopback address.

## 0.14.1 · 2026-12-27

- Start with a [local shell](README.md#try-workspace) and follow a sample
  bug fix through Coordinator Split, the shared board and a
  [Git patch preview](docs/guide.md#review-a-worker-change).
- Refresh the desktop screenshots for plan dates, quota readings and
  sign-in. The examples use fictional accounts.
- Separate the [v1 plans](docs/roadmap.md) for Git and file management
  from the features available today.

This documentation release updates the reported version. The runtime
behavior and database schema are unchanged from 0.14.0.

## 0.14.0 · 2026-12-27

**Orbit Workspace** brings local terminals, worker groups and Git worktrees
to the browser. Start with [a local shell](README.md#try-workspace).

- Launch Workspace from the desktop panel or run `python3 -I orbitd.py`.
  Switch between interactive `agy`, `codex` and shell sessions. The terminal
  restores Codex screen and mouse modes after scrollback rolls over.
- Dispatch prompts to a coordinator or workers, recall prompts, filter the
  shared board and collect handoffs. Orbit sends Enter separately for `agy`
  and `codex` and adds effort controls to group and worker dialogs.
- Run up to 12 structured tasks in a batch with up to four running at once.
  Track activity, group health and pending handoffs from the browser or
  `orbit_ctl.py`.
- Give interactive workers separate Git checkouts. Inspect changes and
  preview removal of clean orphaned worktrees while keeping branches.
  `orbit_waves.py` checks file ownership and supports audited cherry-picks.
- Search projects, groups, sessions and board events. Review group timelines,
  download redacted terminal logs and save Markdown handoff snapshots.
- Reconcile stale sessions at startup and relaunch exited sessions in a
  surviving directory. Archive and restore groups and projects in **Manage**.
- Check the host with **Doctor**. The read-only status panels show Forgejo
  CI, pull requests and LAN host data. The LAN viewer defaults to a local
  tunnel at `http://127.0.0.1:8080`.
- Pair your own devices as controllers or read-only observers with optional
  LAN access. The daemon reports the location of private credential files.

**Upgrading from 0.13** — Back up your local database first. Orbit adds
Workspace tables to the existing account database on first open. Keep the
bundled `web/` directory alongside the Python files.

**Moving from a 0.14 development build** — Set `ORBIT_FORGEJO_URL` and
`ORBIT_FORGEJO_REPOS` to enable Forgejo. VPN exclusion now requires explicit
opt-in. For authenticated CLI access, replace `--token` or `ORBIT_TOKEN`
with `--token-file` or `ORBIT_TOKEN_FILE` and the path to `local.token`.
See [Workspace setup](docs/guide.md#workspace).

## 0.13 · 2026-12-18

- Keep the last stale quota amount visible in the account list (e.g. `0.0% (Stale)`) instead of hiding the number, and deduplicate cached conversation headers by `conversation_id` while requiring a confirmed signed-in account match before resuming shared IDs.
- Cap bulk account import (`Import list`) at 10 email addresses instead of 500.
- Add a **Promotion** plan event combining **Renews** and **Expires** dates (`plan_renew` + `plan_end`), displaying the nearer date in the account table and both dates in Account details.
- Highlight plan/promotion dates within 7 days with an explicit `(Nd left)` countdown while keeping farther dates clean.
- Upgrade `agy` integrations: render live account label, active model group quota, reset countdown, and 7-day plan warnings directly in `agy`'s `statusLine` (cached in `status.line` during the 60s gate without flickering), plus opt-in Settings controls for `agy`'s built-in `usageIndicators`, a terminal window `title` helper (`orbit_title.py`), and Linux desktop notification hooks (`orbit_notify.py`).
- Polish the Tk UI: fold Conversations into a tabbed **Quota | Conversations** details pane, add inline color-coded quota progress bars in Account details and `--overlay` (now using `agy usage --json` with text fallback), clickable column sorting, and a right-click row context menu.

## 0.12 · 2026-12-17

- Focus Orbit strictly on the Antigravity CLI (`agy`): remove Antigravity Desktop/IDE guidance, non-`agy` app discovery (`Open with`), Gemini CLI JSON importer (`--gemini-stats`), Enterprise SSO help stubs, legacy `--terminal`/`--accounts` stdin menus, duplicated date inputs in Edit account, and the manual Quota reminder field.
- Add a direct **Open agy** button, opt-in recent conversation header caching from the `agy` status line (up to 8 headers per account, off by default), an inline **Conversations** bar with `agy --resume` (plus an active-account mismatch warning), and a detachable searchable Conversation Selector window.
- Skip `agy logout`/`login` when `agy login --status` already matches the selected account.
- Add an Active CLI (`●`) indicator on the signed-in account row, a Browser badge in Account details, and local Chrome profile auto-matching from Chrome `Local State`.
- Broaden Linux terminal emulator support for launching CLIs and make modal dialog grabs resilient on live X11/XWayland displays.
- Move the login target into the bottom bar and remove the floating sign-in card.
- Separate account dates from reported quota and move occasional actions into More.
- Add optional tips for mouse and keyboard users. Remember the setting across restarts.
- Expand the service terms, ethics and boundaries review for 0.12.

## 0.11 · Unreleased

- Discover local apps on startup and on demand.
- Remember launch choices per account and model group while preserving existing defaults.

## 0.10 · Unreleased

- Launch a chosen desktop or terminal program independently for each account.
- Request compact Chrome sign-in windows and close uniquely matched X11 windows after successful login.
- Updated the account list, quota labels, actions and Linux guide.

## 0.9 · Unreleased

- Show the target label, email and Chrome profile during sign-in.
- Check CLI identity around usage reads and use explicit plan tiers when present.
- Add optional account discovery from successful CLI sign-ins.

## 0.8 · Unreleased

- Show Chrome profile names and route normal CLI login through a temporary browser launcher.
- Remove the terminal handoff. Warn if a successful login bypassed the launcher.

## 0.7 · Unreleased

- Added one-time agy status line setup and removal in Settings.
- Save unique Antigravity email matches automatically. Ambiguous reports require review.
- Added an optional usage check after successful CLI switches and Copy pipe for Gemini CLI seats.

## 0.6 · Unreleased

- Added a read-only usage preview from `agy usage --json` and a model group selector.
- Separated quota timestamps from status activity and retained readings on empty updates.
- Added plan event and source menus, calendar and countdown pickers, and Save & next.
- Preserved existing reminders and added labels for stale and passed resets.

## 0.5 · Unreleased

- Made the normal account window the default, with bulk import and CLI switching.
- Added optional agy discovery, remembered confirmation and Gemini CLI usage imports.
- Kept the legacy menu under `--terminal`.

## 0.4 · Unreleased

- Added a local account panel, plan and session reminders, and model resets.
- Added an opt-in CLI status adapter and a Linux event throttle.
- Preserved existing account directories with an additive schema update.
- Prepared an independent MIT repository with offline tests and documentation.

## Earlier local prototypes

0.1 introduced confirmed CLI sign-in changes. 0.2 added the SQLite directory.
0.3 added a floating Linux quota window with pause and retry controls.
