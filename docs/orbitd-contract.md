# Orbit Daemon (`orbitd`) Interface Contract — 0.17.0

This contract defines the HTTP routes, JSON fields, WebSocket framing,
authentication headers and cookies, and `SessionBackend` methods for Orbit 0.17.0.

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

Storage lives in `~/.orbit-agy/accounts.sqlite3` (`0700` dir, `0600` file, `PRAGMA secure_delete=ON`, `PRAGMA foreign_keys=ON`, `PRAGMA busy_timeout=5000`) managed exclusively via `orbit_lib/orbit_db.py`.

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
- `ORBIT_TOKEN` is a loopback bearer credential for `orbit-ctl`. The daemon clears any inherited value. When authentication is required, `standalone` receives no token, `coordinator` receives the controller's `local_token`, and `worker` receives a [per-session token](#worker-tokens). Never log or return these tokens in API responses.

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

### Bind Defaults and Response Headers

The default listener is `127.0.0.1:4780`. Use `--host` and `--port` to
override it. With `--lan`, the default host is `0.0.0.0`. Both `--lan`
and a non-loopback `--host` require `--tls-cert` and `--tls-key` unless
the operator explicitly permits plaintext with `--allow-insecure-lan`.
Authentication remains required with this override.

The daemon opens each parent directory and the key itself with
`O_NOFOLLOW`, rejecting symlinks throughout the path. The key must be a
regular file owned by the daemon's effective UID with no group or other
permissions (`st_mode & 0o077 == 0`, normally `0600`).

Every HTTP response carries the following Content Security Policy (CSP).
Over TLS, the daemon adds HTTP Strict Transport Security (HSTS).

```http
Content-Security-Policy: default-src 'self'; connect-src 'self' ws: wss:; img-src 'self' data:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'
Strict-Transport-Security: max-age=31536000
```

`GET /api/projects/<id>/file-raw` overrides CSP to `Content-Security-Policy: default-src 'none'` (preserved through `orbit_workspace.py`). All `/api/*` responses carry `Cache-Control: no-store`, while static assets carry `Cache-Control: private, no-cache` with a strong SHA-256 `ETag`.

### Authentication Rules

- Use the TCP peer address, ignoring forwarding headers. Normalize IPv4-mapped IPv6 to IPv4 before loopback checks, rate limiting and session matching. Only normalized `127.0.0.1` and `::1` count as loopback.
- Default loopback mode (`auth.required=False`) grants implicit controller access on loopback. `--require-auth`, `--lan`, a non-loopback `--host` or `--observer-token` requires authentication even for local clients.
- When authentication is required, the daemon generates a controller pairing token and, with `--observer-token`, a read-only observer token using `secrets.token_urlsafe(32)`. It displays them once at startup and never writes them to SQLite.
- Before validating a pairing token with `hmac.compare_digest`, check two rolling 60-second limits. After 5 failures per IP or 20 globally, reject further pairing attempts in the affected scope with `429 rate_limited`. Track at most 1,024 IPs, pruning expired entries before evicting the oldest buckets.
- Successful pairing sets an opaque `orbit_session` cookie. The server-side session expires after 24 hours. A non-loopback session is bound to the normalized pairing IP. Another IP, including loopback, receives `401`. Loopback sessions are unbound across `127.0.0.1` and `::1`.
- `Authorization: Bearer <token>` accepts a pairing token or active session token. The same expiry and peer checks apply to session tokens sent as cookies or bearers. The controller's `local_token` and worker tokens are loopback-only.
- For mutations and WebSocket upgrades, check `Origin` when present against the request scheme and `Host`.

### Worker Tokens

Enable `--require-auth` or `--lan` to enforce worker scope. The daemon
checks a worker bearer before the implicit loopback controller fallback,
so a valid worker token always identifies a worker. In default loopback
mode, clients can omit credentials and still act as controllers.

Each worker token is bound to its session, group and project. Non-loopback
use returns `401`. On loopback, the worker may use only these authenticated
routes, where `<sid>` is its own session and `<gid>` is its assigned group.

| Method | Routes | Condition |
| --- | --- | --- |
| `GET` | `/api/capabilities`, `/api/auth/me`, `/api/sessions/<sid>` | All workers |
| `GET` | `/api/groups/<gid>`, `/api/groups/<gid>/events`, `/api/groups/<gid>/health` | Group assigned |
| `POST` | `/api/groups/<gid>/events` | Group assigned and JSON `session_id` is an integer equal to `<sid>` |

Other authenticated operations, including WebSocket upgrades, return
`403 forbidden`. Reissuing a token invalidates the previous one. Orbit
revokes worker tokens on session exit or discard, batch completion, role
or group change, and daemon shutdown. This provides defense in depth for
sandboxed workers. It provides no OS or container isolation between
unsandboxed processes with the same UID.

### Role Permissions

| Capability | `observer` | `controller` (LAN) | `controller` (Loopback) |
| --- | --- | --- | --- |
| `GET` health/accounts/projects/sessions/groups/events | Allowed | Allowed | Allowed |
| `WS /ws/sessions/<id>` receive snapshot + live output/state/exit | Allowed | Allowed | Allowed |
| `WS /ws/sessions/<id>` send PTY input or `resize` | Rejected (`error` frame `read_only`) | Allowed | Allowed |
| Remote mutations outside `/api/auth/` (`POST`/`PATCH`/`DELETE`) | `403 forbidden` | Allowed | Allowed |
| Host-only operations including `POST /api/auth/revoke-all` | `403` | `403 loopback_only` | Allowed |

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
      "version": "0.17.0",
      "daemon_id": "0123456789abcdef0123456789abcdef",
      "bind_mode": "loopback",
      "auth_required": false,
      "harnesses": {"agy": "/path/to/agy", "codex": "/path/to/codex", "shell": "/bin/bash"},
      "active_sessions": 2,
      "uptime_seconds": 41
    }
    ```
- **`POST /api/auth/pair`** *(public, rate-limited)*
  - Request: `{"token": "..."}`
  - Response `200` sets `Set-Cookie: orbit_session=...; HttpOnly; SameSite=Strict; Path=/` with `; Secure` appended over TLS.
    ```json
    {"authenticated": true, "role": "controller", "expires_at": 1766812800}
    ```
  - Response `401` on invalid token; `429` when rate-limited.
- **`GET /api/auth/me`**
  - Response `200`: `{"authenticated": true, "role": "controller", "loopback": true, "expires_at": null}`
- **`POST /api/auth/logout`**
  - Clears `orbit_session` cookie and invalidates session token. Response `204`.
- **`POST /api/auth/revoke-all`** *(loopback controller only, subject to the Origin check)*
  - Revokes all browser sessions. Closes every non-loopback WebSocket and any loopback WebSocket belonging to a revoked session. Preserves `local_token`, worker tokens and pairing tokens.
  - Response `200` returns integer counts, for example `{"revoked_sessions": 2, "closed_websockets": 3}`.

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
- **`POST /api/groups/<id>/events`** *(controller or [worker in this group](#worker-tokens))*
  - Request: `{"kind": "board", "summary": "Search tests passed.", "session_id": 7}`
  - Controllers may use `null`. Workers must supply their own integer `session_id` or receive `403 forbidden`.
  - Response `201`: `{"event": GroupEvent}`

#### Forgejo, Gitea & Worktrees

The Forgejo routes also serve Gitea. Set `forgejo_provider` in daemon
settings or use `ORBIT_FORGEJO_PROVIDER`. The default `auto` selects
`gitea` for a Gitea version label and falls back to `forgejo` for an
ambiguous or unavailable version. Choose `forgejo` or `gitea` explicitly
to pin the API. Both responses report the resolved `provider`. The `git`
option disables forge HTTP requests and reports `provider: "git"`.
Offline [Git remote inspection](#offline-git-remotes) works with any provider.

- **`GET /api/forgejo/status`** *(read-only; controller & observer)*
  - Response `200`: `{"configured": bool, "reachable": bool, "base_url": str, "provider": str, "repos": [str], "version": str|null, "error": str|null}`
- **`GET /api/forgejo/summary`** *(query: optional `refresh=0|1`; read-only)*
  - Response `200`: `{"configured": bool, "reachable": bool, "base_url": str, "provider": str, "fetched_at": int, "repos": [RepoSummary], "error": str|null}`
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
- Authenticate **before** returning `101 Switching Protocols` using the `orbit_session` cookie, `Authorization: Bearer <token>` or implicit loopback controller access when `auth.required=False`. Only controllers and observers may upgrade.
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

Orbit 0.17.0 offers 33 top-level `orbit-ctl` CLI verbs. `orbit_ctl.py` supports
`python3 -I` and exposes selected REST operations for `agy`, `codex` and
`shell` groups. To run a structured batch, use **Batch** in
Workspace or `POST /api/groups/<id>/batch`. There is no standalone
`orbit-ctl batch` command.

Environment variables (with CLI flags overriding):
- `ORBIT_DAEMON_URL` (default `http://127.0.0.1:4780`)
- `ORBIT_GROUP_ID`
- `ORBIT_SESSION_ID`
- `ORBIT_TOKEN` (sent as `Authorization: Bearer <token>` when set)

Codex shared `app-server` tool subshells do not inherit PTY environment
variables. Workers must pass `--group` and `--session` explicitly on board
posts. These IDs do not replace authentication.

### Common subcommands

See the [CLI reference](../skills/orbit/references/cli-reference.md) for the full command list.

- `spawn --harness agy|codex|shell [--role worker|coordinator|standalone] [--mode pty|structured] [--group ID] [--project ID] [--title TEXT] [--cwd PATH] [--prompt TEXT] [--model NAME] [--effort LEVEL]` → `POST /api/sessions`
- `send (--session ID | --target all_workers|coordinator) --prompt TEXT [--no-submit]` → `POST /api/sessions/<id>/input` or `POST /api/groups/<id>/dispatch`
- `status [--group ID] [--project ID]` → `GET /api/groups/<id>` or `GET /api/sessions`
- `summary --session ID [--lines N]` / `summary --group ID` → fetches session runtime/events (`GET /api/sessions/<id>` / `GET /api/groups/<id>/events`)
- `board [--group ID] [--session ID] [--post TEXT] [--kind board|handoff|summary|info] [--after-id ID]` → `GET` / `POST /api/groups/<id>/events`
- `settings [show]` and `settings set [options]` → `GET /api/settings` and `PATCH /api/settings`
- `git-remotes --project ID [--remote NAME] [--branch NAME]` → `GET /api/projects/<id>/git-remotes`
- `files list --project ID [--path REL] [--worktree NAME]` → `GET /api/projects/<id>/files`
- `files preview REL --project ID [--worktree NAME]` → `GET /api/projects/<id>/file-preview`

All subcommands support `--json` for machine-readable stdout.

---

## 8. Static Web UI Contract

- `GET /` → serves `web/index.html`
- `GET /static/<path>` → serves files from `web/` (strict `Path.resolve()` containment check; reject `..`, symlinks escaping `web/`, and dotfiles)
- `GET /vendor/<path>` → serves files from `web/vendor/` (same containment checks; vendored `xterm.js` + `@xterm/addon-fit` CSS/JS, zero external CDN URLs)
- Static assets include strong SHA-256 `ETag` headers and `Cache-Control: private, no-cache`; matching `If-None-Match` requests return `304 Not Modified` with CSP, HSTS (when TLS), `X-Frame-Options`, and `X-Content-Type-Options` preserved. `orbitd.py` maintains a bounded, `O_NOFOLLOW`-verified in-memory static cache.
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

---

## 10. Settings, Git Remotes & Scoped File Browsing

The `settings`, `git_remotes` and `files` features in `GET /api/capabilities`
identify these routes. Controllers and observers can use all four reads.
Only controllers can save settings. Unknown projects return `404`.

### Daemon settings

**`GET /api/settings`** takes no query parameters. **`PATCH /api/settings`**
accepts a flat JSON object of changed fields, for example
`{"default_harness":"codex","forgejo_provider":"gitea"}`. The usual 1 MiB
request limit applies. Both methods return `200` with the same shape.

```text
{"schema": 1, "settings": Settings, "effective": Settings, "overrides": [str], "path": str}
```

`settings` contains saved values with defaults filled in. `effective` applies
the daemon's environment on top. `overrides` lists the overridden field names
in sorted order. `path` identifies the daemon's `~/.orbit-agy/settings.json`.
Reading a missing file returns defaults without creating it.

| Settings field | Default and validation | Environment override |
| --- | --- | --- |
| `forgejo_url` | Empty string or a local HTTP(S) base URL | `ORBIT_FORGEJO_URL` |
| `forgejo_repos` | `[]`, up to 32 `owner/repo` strings, duplicates removed | `ORBIT_FORGEJO_REPOS` (comma-separated) |
| `forgejo_provider` | `auto`, `forgejo`, `gitea` or offline `git` | `ORBIT_FORGEJO_PROVIDER` |
| `forgejo_token_path` | Empty string or an absolute file path of at most 1024 printable characters without `..` | `ORBIT_FORGEJO_TOKEN_FILE` |
| `use_mullvad_exclude` | Boolean, default `false` | `ORBIT_MULLVAD_EXCLUDE` |
| `lan_viewer_url` | Empty string or a local HTTP(S) base URL | `ORBIT_LAN_VIEWER_URL` |
| `default_harness` | `shell` by default, also `agy` or `codex` | — |
| `default_codex_profile` | Empty string or a name matching `[A-Za-z0-9][A-Za-z0-9._-]{0,63}` | — |

Base URLs accept loopback or private IPv4 hosts and exclude credentials,
queries and fragments. Only the path to the private read-only token file
belongs in settings. Unknown keys, credential material, invalid types and
out-of-range values return `400`. A valid patch merges into the saved
settings and atomically replaces the `0600` file in its `0700` directory.
Omitted fields retain their saved values. Environment overrides stay in
effect without being copied into the file. Workspace sends only changed
fields and skips the request when nothing changed.

### Offline Git remotes

**`GET /api/projects/<id>/git-remotes`** accepts optional `?remote=NAME&branch=NAME`.
The project root must be the top-level Git working directory. The route
reads local configuration and refs only, with no fetch, push or forge API
call. The comparison uses the local tracking ref, which can be stale.
`provider` belongs to the forge responses. This route takes only `remote`
and `branch` as selectors.

A request without selectors compares `HEAD` with the configured upstream
and returns `200` with these fields.

```text
{
  "project_id": int, "root": str, "branch": str|null,
  "head_sha": str|null, "short_sha": str|null, "upstream": str|null,
  "ahead": int, "behind": int,
  "remotes": [{"name": str, "fetch_url": str, "push_url": str, "is_local_or_lan": bool}],
  "unpushed_commits": [{"sha": str, "short_sha": str, "subject": str}]
}
```

URLs are sanitized. `unpushed_commits` contains at most 10 commits, with
eight-character short SHAs. `ahead` and `behind` count the full difference.
If there is no local upstream ref, `upstream` is `null`, both counts are
zero and the preview is empty.

With either selector, `branch` names the destination. The response adds
`current_branch`, `remote`, `remote_ref` and `remote_sha` (each `str|null`).
An omitted remote defaults to the tracked remote, then `origin`, then the
first configured remote. An omitted branch defaults to the branch tracked
on that remote or the current branch. An unknown remote or invalid branch
returns `400`. A valid destination with no local tracking ref returns
`remote_sha: null`.

### Scoped file browsing

The two read-only routes below default to the project root (`worktree: null`).
An optional `worktree=NAME` selects a registered Orbit checkout in that
project. Paths are relative to the selected root. Absolute paths, `..`,
`.git` components, backslashes and symlink traversal are rejected. Invalid
limits or path syntax return `400`.

**`GET /api/projects/<id>/files`** accepts `?path=REL&worktree=NAME&include_hidden=0|1&limit=N`.
The default `path` is the empty string for the root. Hidden entries are
omitted unless `include_hidden=1`. `limit` accepts `1..500` and defaults to
`200`. The `200` response lists directories first and sets `truncated` when
more entries exist. `kind` is `dir`, `file` or `symlink`. `git_status` is a
best-effort Git marker or `null`.

```text
{
  "project_id": int, "worktree": str|null, "root": str, "path": str,
  "entries": [{"name": str, "path": str, "kind": str, "size": int,
               "mtime": number, "git_status": str|null}],
  "truncated": bool
}
```

**`GET /api/projects/<id>/file-preview`** accepts `?path=REL&worktree=NAME&max_bytes=N&max_lines=N`.
`path` is required and must name a regular file. `max_bytes` accepts
`1..262144` (default `65536`) and `max_lines` accepts `1..2000` (default
`400`). Sensitive filenames such as `.env` and `*.key` return `403`.
The `200` response includes the original size in bytes and the line count
of the redacted preview. A NUL byte in the sampled data sets `binary` to
`true`, `content` to `null` and `lines` to `0`.

```text
{"project_id": int, "worktree": str|null, "path": str, "size": int,
 "binary": bool, "image": bool, "truncated": bool, "lines": int, "content": str|null}
```

**`GET /api/projects/<id>/file-raw`** accepts `?path=REL&worktree=NAME`.
Strictly allowlisted for raster images (`.png`, `.jpg`, `.jpeg`, `.webp`,
`.gif` up to `8 MiB`; `.svg`, `.html`, `.pdf`, and sensitive files are
rejected). Verifies magic bytes match the file extension on an `O_NOFOLLOW`
pinned descriptor. Blocked (`403`) for worker tokens. Returns raw image bytes
with `Content-Type: image/...`, `Content-Disposition: inline`,
`Content-Security-Policy: default-src 'none'`, `X-Content-Type-Options: nosniff`,
and `Cache-Control: no-store`.

### Opt-in cloud-batch provider (Wave 15 / 0.16.1)

Cloud-batch execution is Coordinator-host only, OFF by default for live
runs, and dry-run by default. Orbit never stores, forwards, or prints
cloud credentials.

- **`GET /api/cloud-batch/status`** *(controller or observer)*
  - Returns `200` with `schema: 1`, `enabled` (bool), `runner_configured` (bool),
    `snapshot_dir_configured` (bool), redacted `runner_name` (`str|null`), and
    `limits` (`default_budget_usd: 0.05`, `max_budget_usd: 1.0`,
    `default_max_gb: 25.0`, `max_gb: 100.0`, `max_tasks: 32`,
    `default_workers: 3`, `max_workers: 8`, `max_board_summary_chars: 1200`).
- **`POST /api/groups/<id>/cloud-batch`** *(controller)*
  - Also reachable via `POST /api/groups/<id>/batch` when `"provider": "cloud"`.
  - Request fields: `schema` (`1`), `provider` (`"cloud"`), `bucket`
    (`"free" | "enterprise" | "radar"`), `tasks` (1..32 mappings with `prompt`
    and optional `id`, `title`, `model`, `kind`), `dry_run` (default `true`),
    `total_budget_usd` (`0 < x <= 1.0`, default `0.05`), `max_gb`
    (`0 < x <= 100.0`, default `25.0`), `workers` (`1..8`, default `3`),
    `post_board` (default `true`), `publish_snapshot` (default `false`),
    `snapshot_name` (default `"cloud_batch_telemetry"`).
  - Returns `400` if caps are exceeded or forbidden credential patterns/filenames
    appear in the request; returns `403` for observers or when `dry_run: false`
    while live execution is disabled on the host.
  - Returns `200` with `state` (`"dry_run" | "done" | "error"`), `usage`,
    `results`, redacted `board_summary` (`<= 1200` chars), `board_event_id`,
    `telemetry` (`schema: 1`, `kind: "telemetry"`), and `snapshot_published`.
