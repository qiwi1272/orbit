# Orbit — Agent Engineering Contract

Orbit is a Python 3.9+ Linux panel, local daemon (`orbitd`), coordination CLI (`orbit_ctl.py`), and zero-build web workspace (`web/`) for managing unmodified `agy`, `codex`, and `shell` CLI sessions.

## Module Map

### Root entrypoints and hooks (10 files)

- `orbitd.py` — `asyncio` HTTP/WebSocket daemon binding `127.0.0.1:4780` by default (`--lan` opt-in).
- `orbit_workspace.py` — Standalone loopback-only thin-client Workspace router serving `web/` plus `/d/<host>/api/...` and `/d/<host>/ws/...` with cookie `Path` scoping and `daemon_id` mismatch guards.
- `orbit_hub.py` — Persistent `daemon_id`, `GET /api/capabilities`, multi-daemon fleet aggregator, and standalone read-only HTTP status hub for a dedicated hub host (`python3 -I orbit_hub.py`).
- `orbit.py` — Tk desktop panel (`AccountPanel`, `--overlay`, `--status-config`, **Workspace** launcher).
- `orbit_ctl.py` — Loopback-only coordination CLI (`--profile`, `spawn`, `send`, `status`, `summary`, `board`, `tail`, `wait`, `kill`, `restart`, `snapshot`, `health`, `digest`, `doctor`, `prune`, `search`, `log`, `timeline`, `export`, `import`, `remotes`, `settings`, `shared`, `fleet`, `capabilities`, `worktrees`, `git-remotes`, `files`, `cloud-batch`, `hub-publish`, `forgejo`, `lan`).
- `orbit_runtimes.py` — Formal 4-runtime manifests (`daemon`, `workspace`, `hub`, `accounts`), AST import/`sibling()` boundary verifier, SHA-256 bundle exporter, and hardened `systemd` unit generator.
- `orbit_status.py`, `orbit_title.py`, `orbit_notify.py`, `orbit_gate.sh` — External status-line, title, notification, and gate hook scripts.

### Internal modules (`orbit_lib/`, 26 files + `__init__.py`)

- `orbit_lib/orbit_db.py` — SQLite schema & CRUD (`~/.orbit-agy/accounts.sqlite3`, `0700`/`0600`, `secure_delete`, `foreign_keys`).
- `orbit_lib/orbit_harnesses.py` — Validated `list[str]` argv builders for `agy`, `codex`, and `shell`.
- `orbit_lib/orbit_pty.py` — Pure-Python PTY `SessionBackend`, ring buffer, `_TerminalState` recovery, `SIGWINCH` repaint.
- `orbit_lib/orbit_exec.py` — Headless structured `stream-json` / `--json` execution backend (`ExecSessionBackend`).
- `orbit_lib/orbit_groups.py` — Chat groups, multi-session dispatch, board events, and `WorktreeManager` (`.orbit-worktrees/`).
- `orbit_lib/orbit_worktrees.py` — Registered Git worktrees, bounded diff previews, guarded removal, and clean orphan pruning.
- `orbit_lib/orbit_forgejo.py` — Read-only Forgejo repository, CI, and pull request summaries using a private token file.
- `orbit_lib/orbit_lan_viewer.py` — Read-only host and venue status from `/status.json`, redacted before caching.
- `orbit_lib/orbit_recovery.py` — Stale-session reconciliation, restart directory selection, and Markdown group snapshots.
- `orbit_lib/orbit_batch.py` — Bounded parallel structured worker batches, group health summaries, activity text extraction, and redacted handoff digests.
- `orbit_lib/orbit_cloud_batch.py` — Opt-in Coordinator-host-only cloud-batch runner (OFF by default, dry-run default, hard `$1.00` USD / `100 GB` caps, forbidden-secret rejection, redacted board rollups, and `schema: 1` hub telemetry snapshot builder).
- `orbit_lib/orbit_doctor.py` — Read-only host diagnostics (DB integrity/perms, stale sessions, orphaned worktrees, harnesses, token safety, web asset audit).
- `orbit_lib/orbit_waves.py` — Contract ownership parser, overlap/path validation, clean worktree branch preparation, commit audit, and atomic cherry-pick with rollback.
- `orbit_lib/orbit_dispatch.py` — Harness-aware PTY input planning (split body + delayed Enter for `codex`/`agy`, bracketed paste, UTF-8-safe chunking) and Codex effort argv helper.
- `orbit_lib/orbit_search.py` — Scoped read-only workspace/buffer search, redacted UTF-8 log exports, and chronological group timelines.
- `orbit_lib/orbit_portable.py` — Redacted `schema: 1` portable backup/restore bundles with path remapping, dry-run previews, atomic `merge`/`replace`, and `0600` safe file I/O.
- `orbit_lib/orbit_remotes.py` — Private `0600` remote daemon profiles and validated SSH port-forward command builders (zero stored secrets).
- `orbit_lib/orbit_settings.py` — Private `0600` non-secret daemon settings store with validated environment-variable overrides.
- `orbit_lib/orbit_files.py` — Strictly read-only, scoped project and worktree file browser and redacted file preview.
- `orbit_lib/orbit_shared.py` — Shared Codex/AGY background server probes/starts, safe `$CODEX_HOME/*.config.toml` profile discovery, and RAM-based worker capacity estimation.
- `orbit_lib/orbit_agent_kit.py` — Redacted coordinator `context` builder, `orbit-ctl` launcher installer, canonical `skills/orbit/` installer, `AGENTS.md` marker sync, and drift verifier.
- `orbit_lib/orbit_auth.py` — Loopback/LAN pairing, HMAC constant-time checks, rate limiting, `Origin`/`Host` validation.
- `orbit_lib/orbit_ws.py` — Minimal RFC 6455 WebSocket transport (binary terminal I/O + text JSON control frames).
- `orbit_lib/orbit_checkin.py`, `orbit_lib/orbit_chrome.py`, `orbit_lib/orbit_launch.py` — Account check-in, Chrome profile helper, and detached launcher internals.

### Skills, web workspace, and docs

- `skills/orbit/` — Canonical cross-agent Orbit coordinator skill (`SKILL.md`, `references/cli-reference.md`), bundled in `daemon` and `workspace` exports.
- `web/` — Zero-build ES module frontend (`index.html`, `app.js`, `app.css`) + vendored `web/vendor/` xterm.js assets.
- `web/panels.{js,css}` — Forgejo and worktree panels, including diff inspection and confirmed removal.
- `web/board_tools.{js,css}` — Board filters, dispatch prompt history, and the LAN status panel.
- `web/deck_ux.{js,css}` — Pane activity pulse badges, `Alt` deck shortcuts, and read-only group snapshot dialog.
- `web/workspace_ops.{js,css}` — Group health bar, structured batch runner modal, host diagnostics modal, and worktree prune controls.
- `web/search_ui.{js,css}` — Workspace search modal, session log export/filter/download dialog, and group timeline view.
- `web/portable_ui.{js,css}` — Portable Backup/Restore modal (export, remap, dry-run preview, apply) and remote daemon profiles panel.
- `web/fleet_ui.{js,css}` — Shared-server status/start panel, multi-daemon fleet overview, and Codex `-p` profile selector.
- `web/host_switcher.{js,css}` — Multi-daemon Workspace host switcher, active host/role badge, and explicit mismatch/offline recovery banner.
- `web/settings_ui.{js,css}` — Unified non-secret Settings panel (`GET`/`PATCH /api/settings`) with env-override badges and observer read-only guards.
- `web/files_ui.{js,css}` — Read-only scoped project and worktree file browser with breadcrumbs, Git markers, pure-DOM Markdown (`web/md_viewer.js`) and safe raster image previews.
- `web/term_links.js` — Conservative `Ctrl+Click`/`Cmd+Click` in-project terminal file-path link provider (zero OSC-8, zero external URLs).
- `web/ops_hub.{js,css}` — Accessible lazy-loaded tabbed modal component (`createTabbedPanel`, `createOpsHub`) powering the consolidated **Ops** and **Repo** hubs.
- `scripts/orbit_demo.py` — Disposable fictional `"Atlas"` demo workspace seeder, read-only preview server, and headless screenshot capture kit.
- `docs/terms.md` — Policy boundaries and compliance red lines.
- `docs/orbitd-contract.md` — Locked daemon REST/WS contract.

## Hard Invariants

1. **Stdlib only & isolated mode:** Python 3.9+ stdlib only — zero `pip` packages, zero `npm` build step, zero external CDN URLs. Every Python entry point must run cleanly under `python3 -I` and load siblings via trusted local paths (`sibling()`).
2. **Process & secret safety:** Never use `shell=True`. Never pass tokens in `argv`, environment variables, logs, exceptions, or SQLite. Never print secrets.
3. **Frontend safety:** Zero HTML injection sinks in `web/` (`innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `document.writeln`). Use `createElement` / `textContent` only.
4. **Compliance (`docs/terms.md`):** Unmodified documented CLIs only. Never read OS keyrings, copy OAuth tokens, open `agy` transcript files, auto-rotate accounts, or proxy raw model endpoints. LAN mode is strictly a single-user personal remote console.
5. **Boundaries:** Never push to remotes, never restart or kill the live `orbitd.py` / `orbit.py` processes, and never touch unrelated worktrees or sibling groups.

## Verification Commands

- Targeted Python tests: `python3 -B -m unittest tests/test_<module>.py -v`
- Isolated compile check: `python3 -I -B -m py_compile orbit*.py orbit_lib/*.py`
- JavaScript syntax check: `node --check web/<file>.js`
- Full merge gate: `python3 -B -m unittest discover -s tests -v`

## Multi-Worker Protocol

- Read the active coordination contract before editing.
- Stay strictly within your owned files; leave integration wiring (`orbitd.py`, `orbit.py`, `web/index.html`, `web/app.js`, `web/app.css`) to the coordinator unless explicitly assigned.
- Commit cleanly on your isolated worktree branch (never touch `main` or `v0.14-dev` directly).
- Post a concise handoff when done: `python3 -I orbit_ctl.py board --kind handoff --post "..."`.
