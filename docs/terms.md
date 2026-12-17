# Service terms, ethics and boundaries

The Orbit 0.12 review was recorded on 17 December 2026. It is a technical
policy review covering the supplied source and public consumer terms for the
Antigravity CLI (`agy`) workflow. It is not legal advice, cannot guarantee
account standing, and cannot interpret a particular enterprise contract.

## Summary of Orbit operations

The [Antigravity Additional Terms](https://antigravity.google/terms) and
[FAQ](https://antigravity.google/docs/faq) permit running the unmodified
harness through supported interfaces, including third-party UIs (e.g. via
ACP), headless CLI invocations, and supported customization surfaces.

| Orbit operation | Documented interface and limits |
| --- | --- |
| Directory and reminders | Local SQLite records (`~/.orbit-agy/accounts.sqlite3`). No service requests. |
| Sign-in and manual switch | [Official `agy login`, `login --status` and `logout`](https://antigravity.google/docs/cli/reference). Skips logout/login if `login --status` already matches the chosen email. The user always controls the browser sign-in. |
| Chrome profile routing and matching | Optional native Google Chrome routing sets `BROWSER` and a temporary `xdg-open` shim during `agy login`, plus optional X11 `xprop`/`wmctrl` sizing/closing of only the uniquely tagged sign-in window. Optional profile matching reads `name` and `user_name` from local Chrome `Local State` and stores only the profile directory ID. |
| Usage preview and overlay | [`agy usage --json`](https://antigravity.google/docs/cli/commands/usage/) on demand or once after a confirmed switch if enabled. The optional overlay refreshes manually or every 5 or 15 minutes while mapped, with backoff on failure. |
| Status line helper and conversation headers | [Documented `statusLine`](https://antigravity.google/docs/cli/statusline). Consumes CLI-provided stdin metadata only; no direct Google API calls. Opt-in **Connect agy** / **Disconnect agy** edits only `statusLine` in `~/.gemini/antigravity-cli/settings.json` after confirmation. Opt-in conversation header caching (off by default) stores up to 8 `(conversation_id, title, project_dir, updated_at)` headers per account and never reads `transcript_path`. |
| Optional email discovery | Off by default. Stores newly observed emails from confirmed `agy login --status` or `statusLine` reports in the local SQLite directory. |
| Independent launching and session resume | **Open agy** starts `agy` in a separate terminal session with no credentials. **Resume** runs official `agy --resume <conversation_id>` in the conversation's workspace folder using `agy`'s current sign-in and warns if a different account is active. |

## Permitted surfaces vs. red lines

To keep users and contributors in clear waters, Orbit follows strict
architectural boundaries:

### Documented surfaces (permitted)
- Unmodified `agy` CLI subcommands (`login`, `logout`, `usage`, `conversations`, `--resume`, `--continue`, `-p` print/headless mode, `acp` stdio server).
- Official customization surfaces: `statusLine`, [`hooks.json`](https://antigravity.google/docs/hooks), Skills (`SKILL.md`), Rules, Plugins, and MCP servers.
- Programmatic Gemini API / Vertex AI automation via the official [Antigravity Python SDK](https://antigravity.google/docs/sdk/overview) with paid/documented credentials.

### Red lines Orbit intentionally refuses to implement
- **No binary hooking or runtime tampering:** Never patch `agy`, inject `LD_PRELOAD` shims, intercept TLS traffic, or mutate internal auth/state files.
- **No credential extraction or session copying:** Never read OS keyrings or copy/swap OAuth tokens on disk to keep multiple logged-in sessions hot-swappable outside `agy login`/`logout`.
- **No raw model proxying:** Never repurpose the Antigravity harness as a raw inference proxy for external agent loops.
- **No quota evasion or seat pooling:** Never auto-rotate accounts on quota exhaustion, pool individual entitlements across users, resell access, or create multiple Gemini API free-tier accounts to bypass rate limits.

## Enforcement and blast radius

- **Antigravity (`agy`):** Under Google's updated [Antigravity Additional Terms](https://antigravity.google/terms) and [FAQ](https://antigravity.google/docs/faq), policy violations result in suspension of **Antigravity access** (and shared-quota surfaces such as Gemini CLI), with an official appeal path (typically subject to a one-time reinstatement policy) and **no impact on your broader Google Account** (Gmail, Drive, Photos, etc.).
- **Gemini API and Google Cloud:** That product-only isolation is specific to Antigravity's consumer terms. Under the [Gemini API Additional Terms](https://ai.google.dev/gemini-api/terms) and [Google General Terms](https://policies.google.com/terms), rate-limit circumvention, multi-accounting free tiers, prohibited caching of grounded Search results, or model-extraction/repackaging can suspend API keys, projects, or associated billing accounts.
- **Enterprise and Workspace:** For Google Cloud, Workspace, or Gemini Enterprise accounts, verify your administrator's agreement and local metadata/third-party tool policies before enabling integrations. Orbit cannot verify VPN routing, organizational permissions, or entitlement rules.

The MIT license covers Orbit only. Recheck service terms before releases.

## Primary references

- [Google Antigravity Additional Terms](https://antigravity.google/terms)
- [Google Antigravity FAQ](https://antigravity.google/docs/faq)
- [Antigravity CLI Reference](https://antigravity.google/docs/cli/reference)
- [Antigravity CLI Status Line](https://antigravity.google/docs/cli/statusline)
- [Antigravity Lifecycle Hooks](https://antigravity.google/docs/hooks)
- [Gemini API Additional Terms of Service](https://ai.google.dev/gemini-api/terms)
- [Google Terms of Service](https://policies.google.com/terms)
