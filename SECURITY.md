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

Use `--require-auth` for pairing on loopback. Treat the LAN as untrusted.
With `--lan` or a non-loopback `--host`, [TLS](docs/guide.md#personal-lan-access)
is required by default. Supply `--tls-cert` and `--tls-key`. The key must
be a regular file owned by the daemon user with owner-only permissions
(`0600`) and no symlinks in its path. The explicit `--allow-insecure-lan`
override permits plaintext and can expose credentials and terminal traffic.
HTTP responses include a Content Security Policy (CSP). TLS responses
also include HSTS for one year.

Keep the terminal displaying pairing tokens private. Orbit limits pairing
failures to 5 per IP and 20 globally in any 60 seconds. It treats IPv4-mapped
IPv6 addresses as IPv4 and binds non-loopback browser sessions to the
pairing IP.

To sign out all browsers, a loopback controller can send
`POST /api/auth/revoke-all`. This closes all non-loopback WebSockets and
any belonging to revoked sessions. Pairing tokens, the controller's
`local_token` and worker tokens remain valid.

## Worker access

Enable `--require-auth` or `--lan` to enforce worker permissions. With
default loopback access, a process can omit its token and get controller
access. When authentication is required, `standalone` receives no
`ORBIT_TOKEN`, `coordinator` receives the loopback `local_token`, and
`worker` receives a [per-session loopback token](docs/orbitd-contract.md#worker-tokens).
Workers can read their own session and group and post to that group's
board with their own `session_id`. Orbit revokes the token on session exit
or discard, batch completion, role or group change, or daemon shutdown.
For [board posts](docs/guide.md#coordination-cli), always pass `--group`
and `--session` explicitly. Codex shared `app-server` tool subshells do
not inherit the PTY environment.

These limits provide defense in depth for sandboxed workers. Neither
token scopes nor Git worktrees provide OS or container isolation for
unsandboxed processes running under the same UID. Use trusted projects,
CLIs and shell commands. Keep secrets out of prompts, board posts and
session titles. Review logs, snapshots and diagnostics before sharing.

## Reporting

Use the repository's private vulnerability reporting option if available.
Otherwise ask the maintainer for a private channel without posting sensitive
details. Include the version, operating system and steps with fictional
data. Do not attach real status payloads, databases or credentials.
Only the latest development branch is currently maintained.
