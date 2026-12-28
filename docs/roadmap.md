# Road to v1

## Available in Orbit 0.15.0

Start with [a local shell](../README.md#try-workspace). The daemon runs
terminals where the project lives. Add the standalone Workspace to
[switch between daemons](guide.md#switch-between-daemons) using private
remote profiles, the [Fleet Hub](fleet-hub.md) for read-only monitoring,
or the accounts panel for local plan dates and quotas. Each has its own
[runtime bundle](runtimes.md).

Coordinators can check [shared Codex and AGY servers](guide.md#shared-servers),
choose a Codex profile and review worker capacity before dispatch.
The [agent kit](guide.md#coordination-cli) installs the
[Orbit skill](../skills/orbit/SKILL.md) and the `orbit-ctl` launcher.
Use `orbit-ctl context` to verify where work will run. A
[portable backup](guide.md#portable-backup-and-restore) can move project
records and board history between machines. Git still handles the files.

## Planned for v1

The next two areas of work are Git and file management. The details
may change as we test them.

### Git and Forgejo

Imagine a worker fixes a distance filter in a separate checkout. Today
you can open [Worktrees](guide.md#review-a-worker-change), inspect the
patch and use Git in a terminal to continue the review. A remote daemon
profile selects a machine. A Git remote identifies a repository.

The next step is to let you choose the project's remote and development
branch in Workspace. You should be able to see which commits would leave
the machine, confirm the destination and follow the checks for that
branch. A local Git project should continue to work without a Forgejo
account or a configured remote.

We plan to keep monitoring separate from publishing. Connecting a
read-only panel should never turn on pushes. A publish action should
show the repository, branch and commit for review before it runs.

### Files in a project

The proposed file manager starts with a folder you choose. From a
worker's diff, you should be able to open the changed file in the right
checkout and see whether it has local edits.

We plan to start with browsing and previews. File changes would come
later, with the affected paths visible before a move, replacement or
deletion. The file manager's scope would apply to its own operations.
Shells and agent CLIs still run with the permissions of their Linux user.

## Try the review workflow today

1. [Give each worker a separate checkout](guide.md#coordinate-a-group)
   and assign a small change.
2. Inspect the worker's patch and [compare the handoffs](guide.md#follow-the-work)
   before bringing the changes into the project.
3. If you already run Forgejo, [opt in to read-only monitoring](guide.md#read-only-panels)
   with `ORBIT_FORGEJO_URL` and `ORBIT_FORGEJO_REPOS`. Set
   `ORBIT_MULLVAD_EXCLUDE=1` only if you want Forgejo requests to
   bypass Mullvad on a private network.

When sharing feedback, describe which checkout, file or branch you
expected to work with and what Orbit showed. Use fictional names and
remove private paths, credentials and terminal output.
