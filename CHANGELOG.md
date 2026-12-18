# Changes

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
