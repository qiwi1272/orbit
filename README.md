# Orbit 0.17.0

Run local terminals, Codex and Antigravity CLI sessions side by side in
your browser. Give workers separate Git checkouts, review their changes
and collect handoffs on a shared board. An optional Linux desktop panel
tracks Antigravity account dates and reported quotas.

[Quick start](#try-workspace) · [User guide](docs/guide.md) · [What's new](CHANGELOG.md) · [Road to v1](docs/roadmap.md)

## Try Workspace

**One-minute quick start.** On Linux with Python 3.9 or later, you can
try a local shell without an account, an agent CLI or a Git remote.
The browser client and terminal renderer ship with Orbit. There's no
package install or build step.

From the extracted Orbit folder, start the daemon.

```sh
python3 -I orbitd.py
```

1. Open [Workspace on this host](http://127.0.0.1:4780/) and choose **New project**.
2. Give the project a name. Enter the absolute path of an existing folder
   under **Root directory**. Choose **shell** as the default, then **Create project**.
3. Choose **+ shell** and run `pwd`. The result should be the folder you entered.
4. Open another shell and select **Grid** to see both side by side. Press **Ctrl+K**
   to switch chats.

**Local access matters.** The default listener accepts connections on
loopback without pairing. Anyone who can control the console can run
programs as your Linux user. Use a trusted single-user host and never
run Orbit as root. Closing the tab leaves sessions running. To stop a
foreground daemon, save your work and press **Ctrl+C** in the terminal
that launched it.

[Pair your own devices](docs/guide.md#personal-lan-access) · [Security](SECURITY.md)

## Coordinate a group

![Orbit Workspace showing a coordinator, a Git diff, five passing tests and a shared board](docs/workspace.png)

*In this sample project, a trail exactly 10 km away was missing. One
worker checks the filter, another tests the boundary, and the coordinator
checks the results. The example uses local shells and fictional data.*

Install and sign in to the CLI you plan to use, then choose **+ Group**.
Pick `codex` or `agy` for the coordinator and add a **Worker**. In
**Coordinator Split**, check the **Dispatch** target before sending a task.
Use the **Shared board** to see what came back.

For a Git project, turn on **Isolate workers in Git worktrees** when
creating the group. Open **Repo → Worktrees → Inspect** to review commits and
local edits. Interactive workers get separate checkouts. Browser batches
share the project root. All workers run with your Linux permissions.

Open **Ops → Fleet** to check [shared Codex and AGY background servers](docs/guide.md#shared-servers)
and estimated worker capacity. For shared Codex sessions, leave **Effort**
at **Default** and choose a named **Codex profile** (`-p`) if needed.

| I want to… | Start here |
| --- | --- |
| Review a worker's changes | [Worktrees and patch previews](docs/guide.md#review-a-worker-change) |
| Read a file in the right checkout | [Read-only file browser](docs/guide.md#browse-files) for projects and worktrees |
| Compare commits with a tracking branch | [Offline Git remotes](docs/guide.md#compare-git-remotes) and up to ten unpushed commits |
| Set defaults and save daemon profiles | Host badge → [Settings & Remotes](docs/guide.md#daemon-settings) |
| Catch up after a break | [Timeline, logs and handoffs](docs/guide.md#follow-the-work) |
| Check a group from a terminal | [Coordination CLI](docs/guide.md#coordination-cli) |
| Move project records and board history | [Portable backup and restore](docs/guide.md#portable-backup-and-restore) with `schema: 1` JSON and an import preview |

For Codex and AGY coordinators, [install the agent kit](docs/guide.md#coordination-cli)
from a checkout or daemon bundle. The [`skills/orbit/` guide](skills/orbit/SKILL.md)
starts with `orbit-ctl context` to check the host and role. After an
update, refresh the kit with `orbit-ctl install-kit`.

For optional [Forgejo or Gitea monitoring](docs/guide.md#read-only-panels),
set the server and repositories in **Settings & Remotes**. The daemon's
`ORBIT_FORGEJO_URL` and `ORBIT_FORGEJO_REPOS` override saved values.
The panel reads commits, CI checks and open pull requests.

## Choose where to run Orbit

The quick start uses just the daemon. Orbit 0.17.0 provides four
[independent runtime bundles](docs/runtimes.md).

| Runtime | Start with | What it does |
| --- | --- | --- |
| `daemon` | `python3 -I orbitd.py` | Runs sessions on the project host and serves its own Workspace on port 4780. |
| `workspace` | `python3 -I orbit_workspace.py` | Serves a standalone Workspace on port 4790. Use the **Host Switcher** to choose among daemons. |
| `hub` | `python3 -I orbit_hub.py` | Serves a read-only [Fleet Hub](docs/fleet-hub.md) on port 8080 with host status, session counts, [telemetry and action queues](docs/fleet-hub.md#publish-status-snapshots). |
| `accounts` | `python3 -I orbit.py` | Runs the local Tk panel for account dates and reported quotas. |

All three web listeners default to loopback. To work on a second machine,
keep the project and CLI sign-in there. Save a [private remote daemon
profile](docs/remote-dev.md), start its SSH tunnel and check the selected
host and role [before dispatching work](docs/guide.md#switch-between-daemons).

## Try the local panel

The desktop panel also needs Tk and X11 or XWayland. On Debian and Ubuntu
the package is `python3-tk`. Start the panel from the same folder.

```sh
python3 -I orbit.py
```

![The desktop panel with five fictional accounts, quota reset times and a plan reminder](docs/panel.png)

- **+ Add account** or **Import list** adds local records. Press **Ctrl+K**
  in the panel to [set plan dates](docs/guide.md#fill-in-dates-without-typing).
- **Check usage** reads the account currently signed in to the official
  [Antigravity CLI](https://antigravity.google/docs/install/). Selecting
  a row does not change that sign-in. [Review unmatched readings](docs/guide.md#compare-five-accounts)
  before saving.
- **Login** can sign you out of the current CLI account. Save your work
  and [review the sign-in flow](docs/guide.md#sign-in-in-the-panel) first.
- **Workspace** starts or opens the local browser console from a full
  checkout. With the accounts bundle, start the daemon separately.
  Opening the panel alone starts neither a terminal nor a usage check.

The guide covers [automatic snapshots](docs/guide.md#optional-account-observations-from-the-cli),
[recent conversations](docs/guide.md#recent-conversations) and the
[live overlay](docs/guide.md#live-quota-overlay).

## Upgrading

Back up [your local data](docs/guide.md#storage-and-verification) privately
while Orbit is closed. If you're upgrading from 0.15.0 or earlier, extract
0.17.0 into a **fresh directory**. Old `orbit_*.py` files left at the
top level can shadow the new modules in `orbit_lib/`.

Keep each bundle together, including `web/` and `skills/` for the daemon
and standalone Workspace. See the
[0.17.0 release notes](CHANGELOG.md) before upgrading.

## Toward v1

Workspace can inspect local Git remotes and preview files today. The
[v1 roadmap](docs/roadmap.md) covers publishing commits and changing files.

## Project

[Contributing and tests](CONTRIBUTING.md) · [Privacy](PRIVACY.md) ·
[Service terms](docs/terms.md) · [Security](SECURITY.md) · [MIT license](LICENSE)

Inspired by the [Antigravity Context Viewer contributors](ACKNOWLEDGMENTS.md).
Orbit is an independent project. Google does not sponsor or endorse it.
