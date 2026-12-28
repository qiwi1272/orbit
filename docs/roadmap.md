# Road to v1

## Available in Orbit 0.16.1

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

Use [Settings & Remotes](guide.md#daemon-settings) to set the default
harness for new projects, choose a Codex profile and configure monitoring.
A daemon profile selects a machine. A Git remote identifies a repository.

- [Git Remotes](guide.md#compare-git-remotes) compares the current commit
  with an upstream or another tracking branch offline. It shows ahead and
  behind counts and up to ten unpushed commits. [Forgejo and Gitea](guide.md#read-only-panels)
  add optional read-only CI and pull request summaries.
- The [read-only file browser](guide.md#browse-files) shows Git markers
  and redacted text previews in a project or registered worker checkout.
- [Fleet Hub](fleet-hub.md#publish-status-snapshots) shows telemetry and
  action queues from status snapshots. It cannot run the listed actions.

## Planned for v1

### Git publishing

We plan to let you review the destination repository, branch and outgoing
commits before confirming a publish action, then follow checks on that
branch. Connecting a monitoring panel should never enable pushes. Local
projects should continue to work without a configured remote.

### Files in a project

We plan to link a worker's diff directly to the changed file in the
correct checkout. Future file operations should show the affected paths
before a move, replacement or deletion and stay within the chosen folder.
Shells and agent CLIs still run with the permissions of their Linux user.

## Try the review workflow today

1. [Give each worker a separate checkout](guide.md#coordinate-a-group)
   and assign a small change.
2. [Inspect the worker's patch](guide.md#review-a-worker-change) and open
   **Files** on the same worktree card to read the surrounding code.
3. [Compare the handoffs](guide.md#follow-the-work) before bringing the
   changes into the project. Open **Git** in the project to review the
   resulting commits against a local tracking branch.

When sharing feedback, describe which checkout, file or branch you
expected to work with and what Orbit showed. Use fictional names and
remove private paths, credentials and terminal output.
