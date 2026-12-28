# Orbit Daemon (`orbitd`) Interface Contract — 0.15.1

This contract defines the HTTP routes, JSON fields, WebSocket framing,
authentication headers and cookies, and `SessionBackend` methods for Orbit 0.15.1.

---

## 1. Architectural Invariants

- **Runtime:** Python 3.9+ stdlib only (`asyncio` HTTP + minimal RFC 6455 WebSocket + `pty`). Zero `pip` packages, zero `npm` build step.
- **Isolation:** Every Python entry point must run cleanly under `python3 -I` and load sibling modules via trusted local paths only (matching `orbit.py:sibling()`).
- **Static frontend:** Served from `web/` with vendored `xterm.js` assets in `web/vendor/` (no external CDN requests).
- **Compliance (`docs/terms.md`):** Unmodified documented CLIs only (`agy`, `codex`, `bash`/`sh`). Never read OS keyrings, copy OAuth tokens, open `agy` transcript files, auto-rotate accounts, or proxy raw model endpoints. LAN hosting is strictly a single-user personal remote console across the owner's devices.
- **No shell injection:** All process launches use validated `list[str]` argv from `orbit_harnesses.build_command(...)`; never `shell=True`.

### Components

| Component | Responsibility |
| --- | --- |
| `orbit_lib/orbit_pty.py` | Runs interactive sessions and buffers recent terminal output for replay. |
| `orbitd.py` | Serves the HTTP API and WebSocket connections and enforces access controls. |
| `orbit_ctl.py` | Provides the `orbit-ctl` command line for managing sessions and groups. |
| `web/` | Provides the browser Workspace, terminal panes, shared board and pairing controls. |

---

## 2. Database & Harness Layer

Storage lives in `~/.orbit-agy/accounts.sqlite3` (`0700` dir, `0600` file, `PRAGMA secure_delete=ON`, `PRAGMA foreign_keys=ON`) managed exclusively via `orbit_lib/orbit_db.py`.

### Enums (`orbit_lib/orbit_db.py`)
- `HARNESSES`: `("agy", "codex", "shell")`
- `SESSION_ROLES`: `("standalone", "coordinator", "worker")`
- `SESSION_MODES`: `("pty", "structured")`
- `SESSION_STATES`: `("starting", "running", "idle", "waiting", "exited", "error")`
- `GROUP_STATUSES`: `("active", "paused", "completed", "archived")`
- `EVENT_KINDS`: `("info", "dispatch", "handoff", "summary", "board", "state", "error")`

### Workspace Tables
- `projects(id, name, root_path, default_harness, notes, created_at, archived)` (`archived` returned as JSON `bool`)
- `chat_groups(id, project_id, name, coordinator_session_id, use_worktrees, status, created_at)` (`use_worktrees` returned as JSON `bool`)
- `sessions(id, project_id, group_id, role, harness, mode, external_id, account_id, title, cwd, worktree_path, state, created_at, updated_at)`
- `group_events(id, group_id, session_id, kind, summary, created_at)`

Existing v0.13 tables (`accounts`, `preferences`, `conversations`) are preserved untouched.

### Exception → HTTP Status Mapping
- `ValueError` → `400 Bad Request` (`code: "invalid_request"`)
- `LookupError` → `404 Not Found` (`code: "not_found"`)
- `PermissionError` → `403 Forbidden` (`code: "forbidden"`)

### Session Environment Injection
When `orbitd` spawns a session, it inherits the host environment and injects:
- `ORBIT_DAEMON_URL`: local loopback URL of this daemon (e.g. `http://127.0.0.1:4780`)
- `ORBIT_SESSION_ID`: string integer session ID
- `ORBIT_PROJECT_ID`: string integer project ID
- `ORBIT_GROUP_ID`: string integer group ID (only if attached to a group)
- `ORBIT_CTL`: absolute path to this daemon's `orbit_ctl.py`
- `ORBIT_TOKEN`: optional bearer token for local `orbit-ctl` calls when `--require-auth` is enabled (never logged or returned by API)

`orbit_harnesses.build_command(harness, mode, **kwargs)` validates executables, IDs, paths, models, and prompts before spawn:
- `agy` `pty`: `[exe, ...]` (supports `resume_id`, `model`, `effort`, `agent_mode`, `project`, `add_dirs`)
- `agy` `structured`: `[exe, "--output-format", "stream-json", ..., "-p=<prompt>"]` (or `--input-format stream-json --output-format stream-json` when `stream_input=True`)
- `codex` `pty`: `[exe, ...]` or `[exe, "resume", ..., <id>|--last]`
- `codex` `structured`: `[exe, "exec", "--json", ..., "--", <prompt>]` or `[exe, "exec", "resume", "--json", ..., "--", <id>, <prompt>]` (never pass `cwd`, `sandbox`, or `add_dirs` flags on `exec resume`; set process `cwd` instead)
- `shell` `pty`: `[exe]` or `[exe, "-l"]`

---

## 3. `SessionBackend` Python Interface

Default implementation: `PtySessionBackend` in `orbit_lib/orbit_pty.py` (pure Python `pty.openpty()` + non-blocking `asyncio` reader). A future `TmuxSessionBackend` must satisfy this exact contract.

```python
from typing import Any, AsyncIterator, Protocol
import signal

DEFAULT_COLS = 120
DEFAULT_ROWS = 36
MIN_COLS, MAX_COLS = 20, 500
MIN_ROWS, MAX_ROWS = 5, 200
DEFAULT_RING_BYTES = 262144  # 256 KiB per session


class SessionBackend(Protocol):
    async def spawn(
        self,
        session_id: int,
        argv: list[str],
        cwd: str,
        env: dict[str, str] | None = None,
        cols: int = DEFAULT_COLS,
        rows: int = DEFAULT_ROWS,
    ) -> dict[str, Any]:
        """Start a session process bound to a PTY.

        Returns:
            {"pid": int, "state": "running", "cols": int, "rows": int}

        Raises:
            ValueError: Invalid argv, cwd, or dimensions, or session_id already running.
            OSError: Failed to allocate PTY or exec process.
        """
        ...

    async def write(self, session_id: int, data: bytes) -> None:
        """Write raw UTF-8 bytes to the session PTY master fd.

        Raises:
            LookupError: Session not managed by backend.
            RuntimeError: Session is no longer running.
        """
        ...

    async def resize(self, session_id: int, cols: int, rows: int) -> None:
        """Resize the session PTY via TIOCSWINSZ.

        Dimensions MUST be clamped/validated to cols in [20, 500], rows in [5, 200].

        Raises:
            LookupError: Session not managed by backend.
            RuntimeError: Session is no longer running.
        """
        ...

    async def kill(
        self,
        session_id: int,
        sig: int = signal.SIGTERM,
        grace_seconds: float = 3.0,
    ) -> None:
        """Send sig to the session process group, wait up to grace_seconds, then SIGKILL.

        Idempotent if the process has already exited.
        Raises:
            LookupError: Session not managed by backend.
        """
        ...

    def snapshot(self, session_id: int) -> dict[str, Any]:
        """Return bounded scrollback snapshot and runtime status.

        Returns:
            {
                "session_id": int,
                "state": str,          # "running" | "exited" | "error"
                "pid": int | None,
                "exit_code": int | None,
                "cols": int,
                "rows": int,
                "buffer": bytes,       # up to 256 KiB tail of PTY output
                "seq": int,            # monotonically increasing chunk counter
            }

        Raises:
            LookupError: Session not managed by backend.
        """
        ...

    def subscribe(self, session_id: int) -> AsyncIterator[dict[str, Any]]:
        """Yield live events until the session exits or the subscriber closes.

        Event dicts:
            {"type": "output", "seq": int, "data": bytes}
            {"type": "state", "state": str}
            {"type": "exit", "exit_code": int | None, "signal": int | None}

        Slow subscribers must not block PTY reads; drop oldest queued output
        chunks for that subscriber or flag resync if its queue overflows.

        Raises:
            LookupError: Session not managed by backend.
        """
        ...
```

### Additional Lifecycle Expectations
- Recommended helper on concrete backends: `async def kill_all(self) -> None` for graceful daemon shutdown.
- Set `TERM=xterm-256color` if unset in `env`.
- Run each child in a new session (`start_new_session=True` / `os.setsid()`) so `kill()` can signal the process group cleanly (`os.killpg`).
- State transitions: `starting` → `running` → `exited` (exit code `>= 0`) or `error` (spawn failure / signal termination if applicable). Wait/reap children so no zombies accumulate.
- `snapshot()` returns `buffer` truncated to at most `DEFAULT_RING_BYTES` (256 KiB).

---

## 4. LAN Auth & Security Contract

### Bind Defaults
- Default bind: `127.0.0.1`, port `4780` (`--host`, `--port`).
- Opt-in LAN mode: `--lan` binds `0.0.0.0` (or explicit `--host <lan-ip>`).
- Optional TLS: `--tls-cert <path> --tls-key <path>` (strongly recommended on shared Wi-Fi).

### Authentication Rules
1. **Loopback default (`127.0.0.1` / `::1` without `--require-auth`):**
   - Requests from loopback peers receive implicit role `"controller"`.
   - Requests from non-loopback peers are rejected with `401` unless paired.
2. **LAN mode (`--lan`, non-loopback `--host`, or `--require-auth`):**
   - On startup, `orbitd` generates high-entropy pairing secrets (`secrets.token_urlsafe(32)`):
     - One `controller` token (required).
     - One optional `observer` token (read-only monitoring across LAN devices).
   - Tokens are printed once to host stdout/stderr and **never** written to SQLite.
   - `POST /api/auth/pair` validates `token` via `hmac.compare_digest` (rate-limited, e.g. 5 failures / 60s per IP → `429`), creates an opaque server-side session token, and sets:
     ```
     Set-Cookie: orbit_session=<opaque>; HttpOnly; SameSite=Strict; Path=/
     ```
     Append `; Secure` whenever TLS is enabled.
   - Non-browser clients (`orbit-ctl`) may send `Authorization: Bearer <token>` (accepting either a pairing token or an active session token) instead of cookies.
   - Validate `Origin` header on cookie-authenticated mutating HTTP requests and WebSocket upgrades (must match `Host` when present).

### Role Permissions

| Capability | `observer` | `controller` (LAN) | `controller` (Loopback) |
| --- | --- | --- | --- |
| `GET` health/accounts/projects/sessions/groups/events | Allowed | Allowed | Allowed |
| `WS /ws/sessions/<id>` receive snapshot + live output/state/exit | Allowed | Allowed | Allowed |
| `WS /ws/sessions/<id>` send PTY input or `resize` | Rejected (`error` frame `read_only`) | Allowed | Allowed |
| Mutating HTTP routes (`POST`/`PATCH`/`DELETE`) | `403 forbidden` | Allowed | Allowed |
| Host-sensitive routes (Chrome login, `~/.gemini` settings/hooks, token rotation) | `403 forbidden` | `403 forbidden` | Allowed |

---

## 5. HTTP REST API Contract

All JSON bodies use `Content-Type: application/json; charset=utf-8`. The request body limit is `1 MiB` (`9 MiB` for `POST /api/import`). Larger requests receive HTTP `413`.

### Standard Error Envelope
```json
{
  "error": {
    "code": "invalid_request",
    "message": "Human-readable description"
  }
}
```

### Status Codes
- `200 OK`, `201 Created`, `204 No Content`
- `400 Bad Request` (`invalid_request`), `401 Unauthorized` (`auth_required`), `403 Forbidden` (`forbidden` / `loopback_only`), `404 Not Found` (`not_found`), `409 Conflict` (`conflict`), `429 Too Many Requests` (`rate_limited`), `500 Internal Server Error` (`internal_error`)

### Endpoints

#### Health & Auth
- **`GET /api/health`** *(public metadata; no secrets)*
  - Response `200`:
    ```json
    {
      "version": "0.15.1",
      "daemon_id": "0123456789abcdef0123456789abcdef",
      "bind_mode": "loopback",
      "auth_required": false,
      "harnesses": {"agy": "/path/to/agy", "codex": "/path/to/codex", "shell": "/bin/bash"},
      "active_sessions": 2,
      "uptime_seconds": 41
    }
    ```
- **`POST /api/auth/pair`** *(exempt from auth requirement; rate-limited)*
  - Request: `{"token": "..."}`
  - Response `200` (+ `Set-Cookie: orbit_session=...; HttpOnly; SameSite=Strict; Path=/`):
    ```json
    {"authenticated": true, "role": "controller", "expires_at": 1766812800}
    ```
  - Response `401` on invalid token; `429` when rate-limited.
- **`GET /api/auth/me`**
  - Response `200`: `{"authenticated": true, "role": "controller", "loopback": true, "expires_at": null}`
- **`POST /api/auth/logout`**
  - Clears `orbit_session` cookie and invalidates session token. Response `204`.

#### Accounts (read-only)
- **`GET /api/accounts`**
  - Response `200`: `{"accounts": [ /* dicts from orbit_db.list_accounts() */ ]}`
  - Fields: `id`, `label`, `email`, `kind`, `tier`, `plan_end`, `plan_renew`, `event`, `product`, `source`, `session_end`, `last_seen`, `quota_at`, `quota_source`, `quota_json`, `chrome_profile`.

#### Projects
- **`GET /api/projects`** (query: `?include_archived=0|1`)
  - Response `200`: `{"projects": [Project, ...]}`
- **`POST /api/projects`** *(controller)*
  - Request: `{"name": "orbit", "root_path": "/abs/path", "default_harness": "agy", "notes": ""}`
  - Response `201`: `{"project": Project}`
- **`GET /api/projects/<id>`**
  - Response `200`: `{"project": Project}`
- **`PATCH /api/projects/<id>`** *(controller)*
  - Request (any subset): `{"name": "...", "root_path": "/abs", "default_harness": "codex", "notes": "...", "archived": true}`
  - Response `200`: `{"project": Project}`
- **`DELETE /api/projects/<id>`** *(controller)*
  - Kills any running PTY sessions belonging to the project, then deletes the project (cascades groups, sessions, events).
  - Response `204`.

#### Sessions
- **`GET /api/sessions`** (query: optional `project_id`, `group_id`, `state`, `harness`, `role`)
  - Response `200`: `{"sessions": [Session, ...]}`
- **`POST /api/sessions`** *(controller)*
  - Request:
    ```json
    {
      "project_id": 1,
      "group_id": null,
      "role": "standalone",
      "harness": "agy",
      "mode": "pty",
      "title": "Main chat",
      "cwd": null,
      "worktree_path": null,
      "account_id": null,
      "external_id": null,
      "prompt": null,
      "model": null,
      "effort": null,
      "sandbox": null,
      "cols": 120,
      "rows": 36
    }
    ```
    (`cwd` defaults to project `root_path`; `argv` built via `orbit_harnesses.build_command(...)`; backend spawns PTY; updates session state to `"running"` and returns `201`.)
  - Response `201`: `{"session": Session, "runtime": {"pid": 12345, "state": "running", "cols": 120, "rows": 36}}`
- **`GET /api/sessions/<id>`**
  - Response `200`: `{"session": Session, "runtime": {"pid": int|null, "state": str, "exit_code": int|null, "cols": int, "rows": int, "seq": int} | null}`
- **`PATCH /api/sessions/<id>`** *(controller)*
  - Request (any subset): `{"group_id": int|null, "role": "...", "title": "...", "external_id": "...", "account_id": int|null, "cwd": "...", "worktree_path": "...|null", "state": "..."}`
  - Response `200`: `{"session": Session}`
- **`DELETE /api/sessions/<id>`** *(controller)*
  - Kills session if running in backend, then deletes DB row. Response `204`.
- **`POST /api/sessions/<id>/input`** *(controller)*
  - Request: `{"text": "hello", "submit": true}`. Set `submit` to `true` to send Enter (`\r`) after the text.
    With `submit` omitted or `false`, the daemon writes the text as-is.
  - Codex PTYs use bracketed paste by default for multiline submissions.
    The daemon normalizes CRLF to LF and wraps the text in `\x1b[200~` and `\x1b[201~`.
    Set `"bracketed_paste": false` on the input request to omit the markers.
  - The daemon sends submitted Codex prompts in UTF-8 chunks of at most 16 KiB, 20 ms apart.
    It waits 0.5–1.5 seconds before Enter, depending on the prompt size and line count.
  - A per-PTY write lock covers all chunks, delays and Enter. Concurrent input to that PTY
    waits for the sequence to finish. If cancellation interrupts an open paste, the daemon
    makes a best-effort attempt to send the closing `\x1b[201~` without submitting.
  - Response `200`: `{"session_id": 1, "bytes_written": 6}`
- **`POST /api/sessions/<id>/resize`** *(controller)*
  - Request: `{"cols": 120, "rows": 36}`
  - Response `200`: `{"session_id": 1, "cols": 120, "rows": 36}`
- **`POST /api/sessions/<id>/kill`** *(controller)*
  - Request (optional): `{"signal": "SIGTERM"}` (allowed: `"SIGTERM"`, `"SIGINT"`, `"SIGKILL"`)
  - Response `200`: `{"session_id": 1, "state": "exited"}`
- **`GET /api/sessions/<id>/tail`** (query: optional `lines=80` in `1..500`, `raw=0|1`)
  - Response `200`: `{"session_id": 1, "state": "running", "seq": 42, "lines": 80, "text": "..."}` (ANSI stripped by default unless `raw=1`; bounded to 64 KiB UTF-8 tail; readable by both `controller` and `observer`).

#### Chat Groups & Multi-Exec Dispatch
- **`GET /api/groups`** (query: optional `project_id`, `status`)
  - Response `200`: `{"groups": [Group, ...]}`
- **`POST /api/groups`** *(controller)*
  - Request: `{"project_id": 1, "name": "Search feature", "coordinator_session_id": null, "use_worktrees": false, "status": "active"}`
  - Response `201`: `{"group": Group}`
- **`GET /api/groups/<id>`**
  - Response `200`: `{"group": Group, "sessions": [Session, ...], "events": [GroupEvent, ...]}`
- **`PATCH /api/groups/<id>`** *(controller)*
  - Request (any subset): `{"name": "...", "coordinator_session_id": int|null, "use_worktrees": bool, "status": "..."}`
  - Response `200`: `{"group": Group}`
- **`DELETE /api/groups/<id>`** *(controller)*
  - Cascades `group_events`, sets `sessions.group_id = NULL`. Response `204`.
- **`POST /api/groups/<id>/dispatch`** *(controller)*
  - Request:
    ```json
    {
      "target": "all_workers",
      "prompt": "Run unit tests.\nSummarize failures.",
      "submit": true,
      "kind": "dispatch",
      "sender_session_id": null
    }
    ```
    Where `target` is one of:
    - `"all_workers"`: all sessions in group with `role == "worker"`
    - `"coordinator"`: `group.coordinator_session_id`
    - `[int, ...]`: explicit list of session IDs belonging to this group
  - Records one group event and delivers the prompt to each target. With `submit` enabled
    (the default), Codex PTYs use the same multiline bracketed paste, chunk delays,
    per-PTY lock and cancellation cleanup as direct input.
  - Each successful result reports the exact `bytes_written` for that target, including
    any paste markers and Enter. For the Codex PTY below, 35 bytes of text plus
    12 bytes of markers and one carriage return total 48 bytes.
  - Response `200`:
    ```json
    {
      "group_id": 1,
      "event": {
        "id": 12, "group_id": 1, "session_id": null, "kind": "dispatch",
        "summary": "Run unit tests.\nSummarize failures.", "created_at": 1798502400
      },
      "results": [
        {"session_id": 3, "status": "delivered", "bytes_written": 48},
        {"session_id": 4, "status": "error", "error": "Session delivery failed."}
      ]
    }
    ```
- **`GET /api/groups/<id>/events`** (query: optional `after_id=<int>&limit=<int>`)
  - Response `200`: `{"events": [GroupEvent, ...]}`
- **`POST /api/groups/<id>/events`** *(controller)*
  - Request: `{"kind": "board", "summary": "Search tests passed.", "session_id": null}`
  - Response `201`: `{"event": GroupEvent}`

#### Forgejo & Worktrees
- **`GET /api/forgejo/status`** *(read-only; controller & observer)*
  - Response `200`: `{"configured": bool, "reachable": bool, "base_url": str, "repos": [str], "version": str|null, "error": str|null}`
- **`GET /api/forgejo/summary`** *(query: optional `refresh=0|1`; read-only)*
  - Response `200`: `{"configured": bool, "reachable": bool, "base_url": str, "fetched_at": int, "repos": [RepoSummary], "error": str|null}`
- **`GET /api/projects/<id>/worktrees`** *(read-only)*
  - Response `200`: `{"project_id": int, "worktrees": [WorktreeSummary]}`
- **`GET /api/projects/<id>/worktrees/<name>/diff`** *(read-only)*
  - Response `200`: `{"project_id": int, "worktree": WorktreeInspection}`
- **`DELETE /api/projects/<id>/worktrees/<name>`** *(controller; optional `force=0|1`)*
  - Response `204 No Content`

#### LAN Viewer, Recovery & Snapshots
- **`GET /api/lan-viewer/summary`** *(query: optional `refresh=0|1`; read-only)*
  - Response `200`: `{"configured": bool, "reachable": bool, "base_url": str, "fetched_at": int, "hosts": [HostSummary], "venues": [VenueSummary], "error": str|null}`
- **`POST /api/sessions/<id>/restart`** *(controller; optional `{"resume": bool}`)*
  - Response `201`: `{"session": Session, "runtime": Runtime, "replaced_session_id": int, "cwd_fallback": bool}`
- **`GET /api/groups/<id>/snapshot`** *(query: optional `max_events=50` in `1..200`; read-only)*
  - Response `200`: `{"group": Group, "sessions": [Session], "handoffs": [GroupEvent], "markdown": str}`

#### Structured Batches & Group Health
- **`GET /api/sessions/<id>/result`** *(read-only; observer-safe)*
  - Response `200`: `{"session_id": int, "state": str, "exit_code": int|null, "summary": str}` (for `mode == "structured"` sessions; `400` for PTY sessions, `404` if missing)
- **`GET /api/groups/<id>/health`** *(read-only; observer-safe)*
  - Response `200`: `{"group_id": int, "group_name": str, "status": str, "counts": {...}, "last_dispatch_id": int, "handoffs_since_dispatch": int, "pending_workers": [int], "sessions": [...]}`
- **`POST /api/groups/<id>/batch`** *(controller)*
  - Request: `{"tasks": [{"harness": "codex", "prompt": "Review the search tests."}], "post_board": true}`
  - `tasks` must contain `1..64` structured tasks, each with a `harness` (`"codex"` or `"agy"`)
    and a `prompt`. The optional boolean `post_board` defaults to `true`.
  - `max_concurrency` accepts an integer in `1..32`. Omit it or pass `null` for automatic sizing.
    The daemon estimates capacity from available RAM, the live Codex shared-server mode
    and the active worker count. It falls back to `8` when available RAM is unknown.
    The automatic limit never exceeds 32 or the task count. Workspace **Auto** omits
    the field for compatibility with 0.15.0 daemons.
  - The request waits for all results. The daemon runs the batch without holding its
    mutation lock, so concurrent board posts and session kills remain responsive.
    The standalone Workspace proxy uses an extended reply timeout for this route.
  - Response `200`: `{"group_id": int, "results": [{"session_id": int|null, "state": str, "exit_code": int|null, "summary": str}, ...]}`

#### Doctor & Worktree Prune
- **`GET /api/doctor`** *(query: optional `network=0|1`; read-only; observer-safe)*
  - Response `200`: `{"ok": bool, "checked_at": int, "summary": {"ok": int, "warn": int, "fail": int, "total": int}, "checks": [{"id": str, "category": str, "status": "ok"|"warn"|"fail", "message": str, "remediation": str|null}]}`
- **`POST /api/projects/<id>/worktrees/prune`** *(controller; body `{"dry_run": bool}`, default `true`)*
  - Response `200`: `{"project_id": int, "dry_run": bool, "candidates": [str], "removed": [str], "skipped_dirty": [str]}`

#### Search, Logs & Timelines
- **`GET /api/search`** *(query: required `q`, optional `project_id`, `group_id`, `kinds`, `limit` 1..200; read-only; observer-safe)*
  - Response `200`: `{"query": str, "total": int, "projects": [...], "groups": [...], "sessions": [...], "events": [...]}`
- **`GET /api/sessions/<id>/log`** *(query: optional `lines` 1..2000 default 300; read-only; observer-safe)*
  - Response `200`: `{"session_id": int, "lines": int, "truncated": bool, "text": str}`
- **`GET /api/groups/<id>/timeline`** *(query: optional `limit` 1..500 default 100; read-only; observer-safe)*
  - Response `200`: `{"group": Group, "active_count": int, "event_counts_by_kind": dict, "handoffs_by_session": dict, "entries": [...]}`

#### Portable Export/Import & Remote Profiles
- **`GET /api/export`** *(query: optional `include_events`, `include_sessions`, `include_conversations`, `include_host_paths` as `0|1`; **controller-only**)*
  - Response `200`: portable `schema: 1` JSON bundle
- **`POST /api/import`** *(**controller-only**; body limit 9 MiB; `{"bundle": dict, "mode": "merge"|"replace", "remaps": [[old, new], ...], "dry_run": bool}`)*
  - Response `200`: `{"ok": bool, "dry_run": bool, "mode": str, "counts": dict, "warnings": list[str]}`
- **`GET /api/remotes`** *(read-only; observer-safe)*
  - Response `200`: `{"profiles": list[dict], "current_host": str}`
- **`POST /api/remotes`** *(**controller-only**)*
  - Response `200`: `{"profile": dict, "profiles": list[dict]}`
- **`DELETE /api/remotes/<name>`** *(**controller-only**)*
  - Response `204 No Content`

---

## 6. WebSocket Protocol (`/ws/sessions/<id>`)

Standard RFC 6455 WebSocket upgrade over the same HTTP/HTTPS port.

### Upgrade & Auth
- Authenticate **before** returning `101 Switching Protocols`, using `orbit_session` cookie or `Authorization: Bearer <token>` (or implicit loopback controller when not `--require-auth`).
- Reject unauthenticated requests with HTTP `401`, invalid `Origin` with HTTP `403`, unknown session ID with HTTP `404`.

### Frame Convention
Terminal output and control messages are strictly separated by WebSocket opcode so PTY bytes containing `{` never collide with JSON control frames:

- **Binary frame (`opcode 0x2`) = raw UTF-8 terminal I/O**
  - Server → Client: initial bounded ring-buffer replay on connect, then live PTY output chunks.
  - Client → Server: raw UTF-8 keystrokes written directly to `backend.write(session_id, payload)`.
- **Text frame (`opcode 0x1`) = JSON control frame** (always an object with `"type"`).

### Control Frame Schemas

#### Client → Server (Text JSON)
- Resize PTY:
  ```json
  {"type": "resize", "cols": 120, "rows": 36}
  ```
- Optional keepalive:
  ```json
  {"type": "ping"}
  ```

#### Server → Client (Text JSON)
- Session state (sent on connect right after snapshot binary replay, and on state transitions):
  ```json
  {"type": "state", "session_id": 1, "state": "running", "role": "controller", "cols": 120, "rows": 36, "seq": 42}
  ```
- Process exit:
  ```json
  {"type": "exit", "session_id": 1, "exit_code": 0, "signal": null}
  ```
- Error / read-only rejection:
  ```json
  {"type": "error", "code": "read_only", "message": "Observer connections cannot send input or resize."}
  ```
- Keepalive reply:
  ```json
  {"type": "pong"}
  ```

### Observer Behavior
If the connection role is `"observer"`, incoming binary input frames and `resize` control frames are **dropped** and answered with `{"type": "error", "code": "read_only", ...}` without touching the PTY.

---

## 7. `orbit-ctl` CLI Contract

`orbit_ctl.py` supports `python3 -I` and exposes selected REST operations for
`agy`, `codex` and `shell` groups. To run a structured batch, use **Batch** in
Workspace or `POST /api/groups/<id>/batch`. There is no standalone
`orbit-ctl batch` command.

Environment variables (with CLI flags overriding):
- `ORBIT_DAEMON_URL` (default `http://127.0.0.1:4780`)
- `ORBIT_GROUP_ID`
- `ORBIT_SESSION_ID`
- `ORBIT_TOKEN` (sent as `Authorization: Bearer <token>` when set)

### Common subcommands

See the [CLI reference](../skills/orbit/references/cli-reference.md) for the full command list.

- `spawn --harness agy|codex|shell [--role worker|coordinator|standalone] [--mode pty|structured] [--group ID] [--project ID] [--title TEXT] [--cwd PATH] [--prompt TEXT] [--model NAME] [--effort LEVEL]` → `POST /api/sessions`
- `send (--session ID | --target all_workers|coordinator) --prompt TEXT [--no-submit]` → `POST /api/sessions/<id>/input` or `POST /api/groups/<id>/dispatch`
- `status [--group ID] [--project ID]` → `GET /api/groups/<id>` or `GET /api/sessions`
- `summary --session ID [--lines N]` / `summary --group ID` → fetches session runtime/events (`GET /api/sessions/<id>` / `GET /api/groups/<id>/events`)
- `board [--group ID] [--post TEXT] [--kind board|handoff|summary|info] [--after-id ID]` → `GET` / `POST /api/groups/<id>/events`

All subcommands support `--json` for machine-readable stdout.

---

## 8. Static Web UI Contract

- `GET /` → serves `web/index.html`
- `GET /static/<path>` → serves files from `web/` (strict `Path.resolve()` containment check; reject `..`, symlinks escaping `web/`, and dotfiles)
- `GET /vendor/<path>` → serves files from `web/vendor/` (same containment checks; vendored `xterm.js` + `@xterm/addon-fit` CSS/JS, zero external CDN URLs)
- Browser clients use `ws://` on HTTP and `wss://` on HTTPS (`location.protocol === "https:"`), connecting to `/ws/sessions/<id>`.
- Handle `401` by showing the LAN pairing token prompt (`POST /api/auth/pair`).
- Respect `role === "observer"` from `/api/auth/me` and WS `state` frames by disabling input/mutation controls in the UI.

---

## 9. Fleet, Shared Servers & Capabilities

- `GET /api/capabilities` — read-only versioned capability map (`daemon_id`, `features`, `shared_servers`).
- `GET /api/shared-servers` — read-only Codex/AGY shared background server status, `-p` profile summaries, and worker RAM capacity estimate.
- `POST /api/shared-servers/start` — controller-only start for `codex` or `agy` shared server.
- `GET /api/fleet` — read-only multi-daemon health aggregator and LAN status summary (`?refresh=0|1`).
- `POST /api/sessions` — accepts optional validated `"profile"` for Codex PTY `-p <profile>`.
