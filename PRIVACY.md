# Privacy and removal

Orbit has no analytics, external notification service or update check.

- The local directory at `~/.orbit-agy/accounts.sqlite3` stores labels,
  email addresses, optional plan names, event dates, source labels
  and session deadlines. These records
  are unencrypted. New Linux directories and files use modes 0700 and 0600.
- The optional CLI helper receives status JSON that can contain workspace
  and conversation metadata. It matches an existing email and saves the latest
  observation time, plan tier and quota names, balances and reset times.
  It discards the raw payload, never follows transcript paths and skips
  ambiguous matches. When **Remember recent conversation headers from the agy
  status line** is enabled in Settings (off by default), Orbit also stores up
  to 8 recent `(conversation_id, title, project_dir, updated_at)` headers per
  account in `~/.orbit-agy/accounts.sqlite3` so you can resume them with
  `agy --resume`. No prompts, responses or transcript files are read or saved.
  On Linux, status.tick contains a parent PID and uptime.
- **Connect agy** writes a local helper command to the standard agy settings
  file after confirmation. Disconnect before moving or removing Orbit.
- **Check usage** runs the official CLI on demand or once after a successful
  panel switch if enabled and temporarily buffers its
  JSON output in a private temporary directory. Saving keeps up to 32 quota
  entries, the reading time, source and whether you linked the account
  manually. It discards raw output. No credential files are opened by Orbit.
  The selected executable path for this button lasts only for this window.
- The live overlay buffers the official CLI report in a temporary file during
  each check. The CLI inherits the launch environment and manages its own
  credentials, networking, logs and telemetry. Orbit does not change routing.
  Protect terminal history, screenshots and backups.

To stop automatic updates, turn off **Check usage after login**, select **Disconnect agy**
or restore your original statusLine setting, then restart the CLI.
In Orbit, **More > Clear selected CLI report** removes the selected snapshot,
and **More > Clear selected conversations** (or **Clear** in the detached
Conversation Selector) removes cached conversation headers for that account.
**Edit account** then **Remove** deletes a local account record along with its
launch choices and cached conversation headers. Neither action signs you out.
Close Orbit before uninstalling.
To uninstall, remove the project folder after disabling the integration.
If you also want to discard all local records, remove your own
`~/.orbit-agy` directory after checking its contents. Backups may retain copies.

When enabled, automatic discovery stores previously unseen agy emails.
Preferences include discovery consent, conversation header caching consent,
tip visibility, the selected model group and any remembered CLI login path.

The optional Chrome picker reads the standard Linux Chrome profile directory
names and parses Local State (`name` and, when matching profiles, `user_name`)
to display profile names and suggest unique email matches. Orbit stores only
the selected directory ID and optionally remembers the CLI and browser paths.
A temporary launcher passes the HTTPS link directly to Chrome and marks
invocation with an empty file. Orbit does not save the link or process the
authorization code. Google and agy handle login. Browser defaults stay unchanged.

Login status output is checked in memory for explicit signed-in email lines.
The optional discovery setting stores new emails as local Google accounts.
During login, the panel displays the target address and profile at bottom left.
This status stays visible when optional tips are disabled.
Orbit does not monitor tabs or read the local browser callback.

**Open agy** and **Resume** launch the official `agy` binary in a separate
terminal session inheriting your environment. **Open agy** passes no account
arguments; **Resume** passes only `--resume <conversation_id>`. For
profile-based sign-in, Orbit can query X11 window IDs, startup identifiers and
window classes during login. It does not read page titles or callback URLs.
The regular window setting disables this behavior.
