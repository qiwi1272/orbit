# Service terms, ethics and boundaries

This Orbit 0.14 review covers the account panel and Workspace as of
27 December 2026. It describes the project's technical boundaries. Check
the terms for your plan and organization before connecting a CLI.

## Summary of Orbit operations

Orbit runs the installed CLI. Google's [Antigravity FAQ](https://antigravity.google/docs/faq/)
describes headless use of the unmodified CLI and the restrictions on
sharing access and proxying model requests. Review the
[Antigravity Additional Terms](https://antigravity.google/terms/) and your
organization's rules before giving an agent access to a project.

| Orbit operation | Documented interface and limits |
| --- | --- |
| Directory and reminders | Local SQLite records (`~/.orbit-agy/accounts.sqlite3`). No service requests. |
| Sign-in and manual switch | [Official `agy login`, `login --status` and `logout`](https://antigravity.google/docs/cli/reference). Skips logout/login if `login --status` already matches the chosen email. The user always controls the browser sign-in. |
| Chrome profile routing and matching | Optional native Google Chrome routing sets `BROWSER` and a temporary `xdg-open` shim during `agy login`, plus optional X11 `xprop`/`wmctrl` sizing/closing of only the uniquely tagged sign-in window. Optional profile matching reads `name` and `user_name` from local Chrome `Local State` and stores only the profile directory ID. |
| Usage preview and overlay | [`agy usage --json`](https://antigravity.google/docs/cli/commands/usage/) on demand or once after a confirmed switch if enabled. The optional overlay refreshes manually or every 5 or 15 minutes while mapped, with backoff on failure. |
| Status line helper and conversation headers | [Documented `statusLine`](https://antigravity.google/docs/cli/statusline). Consumes CLI-provided stdin metadata only; no direct Google API calls. Opt-in **Connect agy** / **Disconnect agy** edits only `statusLine` in `~/.gemini/antigravity-cli/settings.json` after confirmation. Opt-in conversation header caching (off by default) stores up to 8 `(conversation_id, title, project_dir, updated_at)` headers per account and never reads `transcript_path`. |
| Optional email discovery | Off by default. Stores newly observed emails from confirmed `agy login --status` or `statusLine` reports in the local SQLite directory. |
| Independent launching and session resume | **Open agy** starts `agy` in a separate terminal session with no credentials. **Resume** runs official `agy --resume <conversation_id>` in the conversation's workspace folder using `agy`'s current sign-in and warns if a different account is active. |
| Workspace terminals and batches | Orbit launches installed CLIs interactively or uses `agy -p` and [`codex exec`](https://developers.openai.com/codex/noninteractive/) for structured tasks. Each CLI manages its own sign-in and permissions. Check the applicable [OpenAI terms](https://openai.com/policies/terms-of-use/) or organizational agreement for Codex. |
| Personal LAN console | Connect only your own devices. Controller and observer roles are for one user's remote access. Never use them to share an account or pool seats. |
| Git and Forgejo | Local Git handles worktrees and diffs. The optional Forgejo panel reads the repositories you configure with a separate read-only token. [Setup and limits](guide.md#read-only-panels). |

## Project boundaries

- Use documented CLI commands and customization interfaces. Never patch
  executables, inject libraries into them, intercept TLS traffic or change
  private authentication state.
- Leave authentication to the CLI. Never read OS keyrings, open agent
  transcript files, or extract, copy or swap login credentials.
- Never proxy raw model requests, rotate accounts to avoid quotas, pool
  individual seats, resell access or create accounts to bypass rate limits.
- Use the LAN console only on your own devices. Keep project paths,
  terminal logs and account details private. See [Workspace access](../SECURITY.md#workspace).

For a managed account, check your administrator's rules on third-party
tools and local metadata storage. A CLI or network connection working
successfully does not establish permission to use it.

The MIT license covers Orbit only. Recheck service terms before releases.

## Primary references

- [Google Antigravity Additional Terms](https://antigravity.google/terms)
- [Google Antigravity FAQ](https://antigravity.google/docs/faq)
- [Antigravity CLI Reference](https://antigravity.google/docs/cli/reference)
- [Antigravity CLI Status Line](https://antigravity.google/docs/cli/statusline)
- [Antigravity Lifecycle Hooks](https://antigravity.google/docs/hooks)
- [Gemini API Additional Terms of Service](https://ai.google.dev/gemini-api/terms)
- [Google Terms of Service](https://policies.google.com/terms)
