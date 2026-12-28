# Orbit CLI reference

Use `orbit-ctl` or, from the Orbit checkout or daemon bundle, `python3 -I orbit_ctl.py`.
In the tables, prepend `orbit-ctl` to each verb. Brackets mark optional arguments.
Use the installed verb's `--help` to check version-specific options.

## Target and identity

Global options work before or after the verb. Use full flag names.

| Option | Meaning |
| --- | --- |
| `--profile NAME` | Resolve a daemon URL from the client's `~/.orbit-agy/remotes.json`. |
| `--url URL`, alias `--daemon-url URL` | Override the profile. Use a loopback HTTP(S) origin on `127.0.0.1`, `localhost` or `[::1]`. |
| `--group G` | Select a group on that daemon. Overrides `ORBIT_GROUP_ID` on group commands. |
| `--session SID` | Select a session or board author. Supply a positional session ID or this flag once. |
| `--json` | Print the response as JSON. Use this for IDs, role, counts and warnings. |

Target precedence is explicit URL, profile, `ORBIT_DAEMON_URL`, then
`http://127.0.0.1:4780`. Use one selector. A profile changes the URL only.
When changing hosts use a clean client shell and explicitly select destination
IDs. Never carry authentication or IDs across hosts. Keep credentials off the
command line. A paired browser has its own authorization.

Project, group and session IDs are positive integers. An event cursor may
start at zero. In examples, set `G` to the group ID, `SID` to the relevant
session ID, `E` to the last event ID **before** dispatch and `N` to the
number of expected authors.

## Onboarding and host checks

- `orbit-ctl context` reports target identity, group, session, shared capacity,
  remotes and next commands. Offline context provides recovery hints. Check
  `reachable` before relying on live state.
- `orbit-ctl install-kit` installs on the machine running the command. The
  default kit provides `~/.local/bin/orbit-ctl`, the skill under both
  `~/.agents/skills/orbit/` and `~/.codex/skills/orbit/`, and a managed
  block in `~/.codex/AGENTS.md`. Install only when requested.
  From an integrated checkout, preview with
  `python3 -I orbit_lib/orbit_agent_kit.py install --dry-run` and check drift with
  `python3 -I orbit_lib/orbit_agent_kit.py status --json`.

| Command | Behavior |
| --- | --- |
| `capabilities` | Check full `daemon_id`, version, bind mode, role, features and bundle schema. |
| `shared [--start HARNESS]` | Inspect Codex and AGY servers, defaults, profiles, warnings and capacity. Only `--start codex` or `--start agy` requests a start. |
| `fleet [--refresh]` | Show daemon reachability, active counts and LAN status. Refresh bypasses the LAN viewer cache. |
| `forgejo [--refresh]` | Read cached repository, CI and pull request summaries or request fresh data. |
| `lan [--refresh]` | Read cached host and venue status or request fresh data. |
| `doctor [--network]` | Run read-only diagnostics. Opt in to Forgejo and LAN viewer reachability checks. |

### Daemon settings

`settings [show]` displays effective values and marks environment overrides.
`settings set` requires controller access and updates only the supplied fields.
Use `--forgejo-url URL`, `--forgejo-provider` (`auto`, `forgejo`, `gitea`, `git`),
`--forgejo-repos owner/app,owner/lib` (pass `""` to clear), `--mullvad-exclude`
or `--no-mullvad-exclude`, `--lan-viewer-url URL`, `--default-harness` (`agy`,
`codex`, `shell`) and `--default-codex-profile NAME`. See `settings set --help`
for the Forgejo credential file option. Supply only its absolute path on the
daemon host. Use `settings --json` to compare saved and effective values.

### Remote profiles

- `remotes [list]` lists profiles on the selected daemon.
- `remotes add --name NAME --remote-url URL` adds or updates a profile there.
  Optional fields are `--ssh-host USER@HOST`, `--local-port PORT`,
  `--remote-port PORT` (default 4780), `--notes TEXT` and `--mullvad-exclude`
  (requests the VPN bypass helper if available). Observers can read these fields.
- `remotes remove --name NAME` deletes that saved profile.
- `remotes tunnel --name NAME` resolves the **client's** profile and prints an
  SSH command using its SSH host and local port. Saving or printing never
  starts SSH. Start the printed SSH forward in your own terminal before
  targeting that profile.

## Spawn and dispatch

`spawn --harness HARNESS` accepts `agy`, `codex` or `shell`.

| Option | Selection |
| --- | --- |
| `--group G`, `--project P` | A group implies its project. Both must agree if supplied. An inherited group still applies with `--project`. Without either, the CLI looks up the explicit or inherited session. |
| `--role ROLE` | `worker` by default in a group, otherwise `standalone`. For `coordinator`, verify the group's `coordinator_session_id` is null first. |
| `--mode MODE` | Default `pty`. For `structured` supply `--prompt TEXT` and use AGY or Codex. Shell supports PTY only. |
| `--title TEXT`, `--prompt TEXT` | Label the session and optionally submit initial PTY input. Shell input runs as commands. |
| `--model NAME`, `--codex-profile NAME` | Select a model or a Codex PTY config profile (`-p`). Choose the latter from `shared` on the execution host. The global `--profile` selects the daemon. |
| `--effort LEVEL` | Omit for shared Codex. A Codex PTY override adds `-c` and leaves the shared server. Use defaults or a named Codex profile. |
| `--cwd PATH` or `--worktree` | Use an existing absolute directory on the execution host or create an isolated checkout from project HEAD. These options are mutually exclusive. |

For workers in a group with `use_worktrees` enabled the CLI forces isolation.
Isolated spawns run Git **on the CLI machine**. Invoke them on the
repository host, including when targeting a remote daemon through a profile.
The CLI creates an `orbit/spawn-*` branch at project HEAD. The title has
no effect on its name. Check the base and branch before making changes.
If a spawn response is lost, check session and worktree state before retrying.

```sh
orbit-ctl status --group "$G" --runtime --json
orbit-ctl summary --group "$G" --json
orbit-ctl spawn --group "$G" --role worker --harness codex --worktree --title "Parser review" --json
```

Capture `session.id` from the spawn response. Verify the session's working
directory and send the assignment with exact IDs after it is ready.

| Command | Behavior |
| --- | --- |
| `send SID TEXT` or `send --session SID --prompt TEXT` | Direct input to one session. This does not create a group dispatch event. |
| `send --group G --target TARGET --prompt TEXT [--sender-session SID]` | Send to `all_workers` or `coordinator` in an active group. Sender defaults to `ORBIT_SESSION_ID`. Check each delivery result. |

Use exactly one destination. Add `--no-submit` to omit the PTY Enter.

## Cloud batches

Check the selected daemon's runner, limits and snapshot configuration first.
Preview a batch without posting to the group board with these commands.

```sh
orbit-ctl cloud-batch status --json
orbit-ctl cloud-batch run --group "$G" --manifest tasks.json --no-board
```

Pass `--group` explicitly. The CLI reads up to 256 KiB of UTF-8 JSON from
`--manifest FILE`. Supply an array of 1–32 tasks or an object such as
`{"tasks":[{"title":"Review","prompt":"Summarize the release notes."}]}`.
Each task needs a nonempty `prompt`. Optional fields are `id`, `title`, `model`
and `kind`. Keep credentials out of all inputs. Only tasks come from the file.

| Run option | Behavior |
| --- | --- |
| `--bucket NAME` | Choose `free` (default), `enterprise` or `radar`. |
| `--budget-usd USD`, `--max-gb GB` | Positive caps for the whole batch. Defaults are $0.05 and 25 GB. Maximums are $1.00 and 100 GB. |
| `--workers N` | Run up to N tasks in parallel. Default 3, range 1–8. |
| `--live` | Request billable execution on a host with an enabled runner. Omit for a dry run. |
| `--no-board` | Skip the redacted group summary. The daemon posts it by default even for dry runs. |
| `--publish-snapshot` | Publish telemetry in the daemon's configured snapshot directory. |
| `--snapshot-name NAME` | Set the telemetry stem (default `cloud_batch_telemetry`). This alone does not publish. |
| `--json` | Print the redacted response including per-task results, usage and publication status. |

## Local hub snapshots

`hub-publish --snapshot-dir DIR --name NAME [--input FILE] [--json]` runs on
the CLI machine without contacting a daemon. Supply one UTF-8 JSON object
(up to 256 KiB) from a file or standard input. Omit `schema` or set it to 1.

```sh
orbit-ctl hub-publish --snapshot-dir snapshots --name capacity --input capacity.json --json
```

Use an owner-only directory without symlinks. A name starts with an ASCII
letter or digit and may contain letters, digits, dots, underscores and hyphens
up to 64 characters. Publishing redacts the object and atomically replaces
`DIR/NAME.json` with a 0600 file. The command reports the path and byte count.

## Board and progress

| Command | Behavior |
| --- | --- |
| `status [--group G] [--project P] [--runtime]` | Show group details or list sessions. Project alone ignores the inherited group. Include live runtime details with `--runtime`. |
| `summary SID` or `summary --group G` | Inspect one session or page through all group events. `--lines N` limits human output only. |
| `board --group G [--after-id E]` | Read up to 100 events in ascending ID order after the cursor. Continue from the last returned ID. |
| `board --group G --session SID --kind KIND --post TEXT` | Post as a group member. Kinds are `board` (default), `handoff`, `summary`, `info`. A positional message can replace `--post TEXT`. |
| `health --group G` | Check states and pending workers relative to the last group dispatch. |
| `digest --group G [--since-id E] [--limit N]` | Recent redacted handoffs, summaries and errors after E (default 0). Default 20 items, range 1–200. |
| `snapshot --group G [--max-events N]` | Markdown snapshot. Default 50 events, range 1–200. |
| `timeline --group G [--limit N]` | Group chronology and handoff counts. Default 100, range 1–500. |
| `tail SID [--lines N] [--raw]` | Recent terminal output. Default 80 lines, range 1–500. Raw preserves ANSI escapes. |
| `log SID [--lines N]` | Cleaned, redacted buffer text. Default 300 lines, range 1–2000. |
| `search QUERY [--project P] [--group G] [--kinds LIST] [--limit N]` | Comma-separated subset of `projects,groups,sessions,events`. Default 50 results, range 1–200. |

Board `--kind` sets the post type. Use `wait` for filtering reads. Only the
assigned worker posts its handoff, with both IDs even inside an Orbit session.

```sh
orbit-ctl board --group "$G" --session "$SID" --kind handoff --post "Branch, SHA, paths, decisions, checks and blockers"
```

The coordinator waits from the last `events[].id` in the pre-dispatch group
summary, or zero for a new board.

```sh
orbit-ctl wait --group "$G" --kind handoff --distinct-sessions --after-id "$E" --count "$N" --timeout 120 --interval 2 --json
```

- `--kind` defaults to `handoff`. Other choices are `summary`, `board`, `info`,
  `dispatch`, `state`, `error` and `any`.
- `--after-id` defaults to 0 and is exclusive. `--count` defaults to 1.
  `--distinct-sessions` skips missing and duplicate authors. Verify
  `matched[].session_id` against the expected IDs.
- `--timeout` defaults to 120 seconds (positive, at most 3600). `--interval`
  defaults to 2 seconds (0.2–30). Timeout exits 1. Retain partial matches
  and `last_id`. A new wait starts with an empty set of authors.

## Session and worktree operations

| Command | Behavior |
| --- | --- |
| `worktrees --project P` | List registered checkouts and their state. |
| `git-remotes [--project P] [--remote NAME] [--branch NAME]` | Compare HEAD to the upstream or selected tracking ref using local Git data. Show remotes, ahead/behind counts and up to ten unpushed commits. |
| `files [list] [--project P] [--worktree NAME] [--path REL] [--hidden] [--limit N]` | List a directory under the project or a registered checkout. Default 200 entries, range 1–500. |
| `files preview REL [--project P] [--worktree NAME] [--max-bytes N] [--max-lines N]` | Preview redacted text. Defaults are 65536 bytes and 400 lines. Limits are 262144 bytes and 2000 lines. |
| `prune --project P [--apply]` | Preview clean orphaned checkouts. Apply only an authorized, reviewed removal. |
| `kill SID [--signal SIGNAL]` | Signal the selected session only. Default `SIGTERM`, also accepts `SIGINT` and `SIGKILL`. |
| `restart SID [--no-resume]` | Relaunch an exited session. Verify the new ID and directory fallback. Omit harness resume with `--no-resume`. |

For worktrees, pruning, Git remotes and files, the project fallback is
`ORBIT_PROJECT_ID`, then a session lookup. Session operations can inherit
`ORBIT_SESSION_ID`. Always specify the intended ID for changes. Never signal
live Orbit services.

## Portable metadata

- `export [--out FILE]` covers the entire daemon, even with `--group`. Use
  `--out` for a private 0600 file on the CLI host. Use `--json` without
  `--out` only for a private JSON stream. Flags are `--no-events`,
  `--no-sessions`, `--include-conversations` and `--include-host-paths`.
  The last flag includes host-specific preferences. Project roots are
  already present. Omitting sessions clears exported author and coordinator IDs.
- `import FILE` or `import --file FILE` reads a local schema-1 bundle.
  `--mode merge` is the default. `--mode replace` clears destination records
  when applied. Repeat `--remap OLD=NEW` for directory prefixes. The longest
  whole-directory match wins. Preview is automatic. Review counts, warnings
  and target directories before repeating the same command with `--apply`.

The import parser rejects `--remap-root` and `--dry-run`. Use `--remap`
and omit `--apply` for a dry run. Back up the destination daemon with
`export` before applying a merge or replacement.
