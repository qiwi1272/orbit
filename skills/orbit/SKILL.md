---
name: orbit
description: Use orbit-ctl to coordinate AGY, Codex, and shell sessions in Orbit groups, check shared-server capacity, and manage isolated worktrees or remote daemon profiles.
---

# Orbit coordination

## Step 0 — Run `orbit-ctl context` first

Run `orbit-ctl context` before dispatching work to inspect reachability, full
`daemon_id`, controller or observer role, project, group and session IDs,
shared-server capacity, and configured remote profiles. When targeting a
remote daemon over an SSH forward, run from a fresh shell outside Orbit,
pass `--profile NAME` consistently on every command, and never infer remote
IDs from local ones. If a daemon is offline, check the recovery hints and
re-verify identity before writing.

Read the [CLI reference](references/cli-reference.md) for flags and limits.

## Where work runs

- **daemon** — `orbitd.py` on each project host, loopback `:4780`. Owns
  sessions, PTYs, groups, SQLite, and its built-in web UI.
- **workspace** — `orbit_workspace.py` on loopback `:4790`. Routes browser
  requests to the selected loopback daemon or SSH-forwarded remote profile.
- **hub** — `orbit_hub.py` on loopback `:8080`. Read-only fleet and status
  dashboard on a dedicated hub host. Never dispatch work here.
- **accounts** — `orbit.py` local Tk panel for account and launch controls.

## Coordinator workflow

1. Run `orbit-ctl shared --json` on the target host. Check server state,
   warnings, `capacity.mode`, and `capacity.headroom_workers`, and recheck
   between small batches. For Codex, **never pass `--effort`** unless
   intentionally leaving the shared `app-server`. The capacity estimate uses
   ~150 MiB per shared worker and ~380 MiB per embedded worker.
   Use `~/.codex/config.toml` defaults or `--codex-profile NAME` for Codex PTYs.
2. Agree on the base commit, branch, disjoint file ownership, and checks for
   each writer before spawning. Use `--worktree` on the repository host for
   parallel writers. The CLI creates an `orbit/spawn-*` checkout from project
   HEAD; verify the base and switch to the assigned branch before editing.
3. Record the latest event ID from the group's JSON summary before dispatch
   (zero on an empty board) and record each returned session ID. Send each
   worker its group and session IDs, assignment, owned files, and checks.
4. Wait for distinct authors after that event ID and verify author IDs against
   the assigned workers. On timeout, inspect health, board, and tail before
   retrying. Review commits, owned paths, and test output before integrating.

## Worker handoff

Leaf workers never spawn, kill, or restart peers. Stay inside the assigned
worktree and file set, commit on the assigned branch, and post only when
instructed. Always pass `--group "$G" --session "$SID"` explicitly because
Codex shared-server tool subshells do not inherit `ORBIT_SESSION_ID`. If
target identity or write access cannot be verified, return the handoff marked
**unposted**. Otherwise set `G` and `SID` from the dispatch and replace the
summary text.

```sh
orbit-ctl board --group "$G" --session "$SID" --kind handoff --post "Branch and SHA, changed paths, decisions, checks and remaining blockers"
```

Never kill or restart live `orbitd.py` or `orbit.py`, touch unrelated groups
or worktrees, or push to remotes. Keep credentials out of arguments,
environment variables, prompts, board posts, profiles, exports, logs, and
databases. Use official CLI sign-in only. Never read keyrings or AGY
transcripts, copy OAuth state, auto-rotate accounts, or proxy raw model
requests.

## Command map

| Command | Use |
| --- | --- |
| `orbit-ctl context` | Identify the target, session, group and capacity. |
| `orbit-ctl install-kit` | Install the launcher and agent guidance on this machine. |
| `orbit-ctl capabilities` | Check daemon identity, version, role and features. |
| `orbit-ctl settings` | Inspect effective settings or update selected daemon defaults. |
| `orbit-ctl shared` | Inspect background servers and worker headroom. |
| `orbit-ctl fleet` | Compare daemon availability and session counts. |
| `orbit-ctl remotes` | Manage profiles or print an SSH forward. |
| `orbit-ctl status` | Inspect sessions and group membership. |
| `orbit-ctl summary` | Read one session or the group's full event history. |
| `orbit-ctl cloud-batch` | Check runner status or submit a group manifest. Runs are dry unless you pass `--live`. |
| `orbit-ctl spawn` | Start a harness in a project or group. |
| `orbit-ctl send` | Deliver input to a session or group target. |
| `orbit-ctl board` | Read events or post a message. |
| `orbit-ctl wait` | Wait for matching board events. |
| `orbit-ctl health` | Check pending workers and session states. |
| `orbit-ctl tail` | Inspect recent terminal output privately. |
| `orbit-ctl digest` | Collect recent handoffs, summaries and errors. |
| `orbit-ctl snapshot` | Produce a Markdown group handoff. |
| `orbit-ctl hub-publish` | Write one redacted JSON source atomically to a local hub snapshot directory. |
| `orbit-ctl search` | Find projects, groups, sessions and events. |
| `orbit-ctl log` | Read a cleaned, redacted buffer excerpt. |
| `orbit-ctl timeline` | Trace group activity and handoff counts. |
| `orbit-ctl export` | Save portable metadata for the entire daemon. |
| `orbit-ctl import` | Preview a restore before applying it. |
| `orbit-ctl worktrees` | Inspect project checkouts and branch state. |
| `orbit-ctl git-remotes` | Compare HEAD with a locally tracked branch and list unpushed commits. |
| `orbit-ctl files` | List a project directory or preview a file in a selected checkout. |
| `orbit-ctl prune` | Preview clean orphaned worktrees. |
| `orbit-ctl kill` | Signal an explicitly authorized session. |
| `orbit-ctl restart` | Relaunch an exited session with a new ID. |
| `orbit-ctl forgejo` | Check repository, CI and pull request summaries. |
| `orbit-ctl lan` | Read host and venue status. |
| `orbit-ctl doctor` | Run read-only host diagnostics. |
