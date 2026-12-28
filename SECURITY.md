# Security

Use a trusted, user-owned installation directory. The optional status line
runs local code on CLI events. Inspect the printed command before enabling
it and restore the old setting before moving or removing the scripts.
Check the resolved agy path. Standalone overlay mode with an explicit
path skips the terminal confirmation. Never run Orbit as root.

Orbit does not inspect keyrings, copy sessions, intercept traffic or
patch application files. The official logout command can clear saved
sign-in used by other clients. There is no automatic rollback.

## Workspace

The default daemon listens on `127.0.0.1:4780` and gives local clients
controller access without pairing. Use a trusted single-user host. A
controller can run shell commands as the daemon user. An observer can
read terminal output, account metadata, project paths, diffs and board
posts. Keep the listener private and never expose it through a public proxy.

For pairing on the host, start `orbitd.py` with `--require-auth`. For your
own devices on a private LAN, use the [TLS setup](docs/guide.md#personal-lan-access).
The daemon reports a directory path. Keep all three credential files private.
Their contents grant access while that daemon runs. A normal shutdown removes
the directory. A crash can leave files behind. A new daemon generates fresh
credentials.

Workers run as your Linux user. A Git worktree separates edits but gives
no additional process or filesystem isolation. Use trusted projects, CLIs
and shell commands. Keep secrets out of prompts, board posts and session
titles. Review logs, snapshots and diagnostics before sharing.

## Reporting

Use the repository's private vulnerability reporting option if available.
Otherwise ask the maintainer for a private channel without posting sensitive
details. Include the version, operating system and steps with fictional
data. Do not attach real status payloads, databases or credentials.
Only the latest development branch is currently maintained.
