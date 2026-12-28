# Use Orbit on dev from a desktop or Ubuntu laptop

Keep the repositories, PTYs, CLI sign-ins and Git worktrees on `dev`.
The examples use `dev` as an SSH alias for the development host. Open its
workspace through SSH. You can also keep a separate Orbit workspace running
on the client.

| From the client | Workspace | Where commands run |
| --- | --- | --- |
| `http://127.0.0.1:4780/` | Local, if running | Desktop or laptop |
| `http://127.0.0.1:4781/` | Forwarded through SSH | dev, on `127.0.0.1:4780` |

Use your own trusted devices and account. SSH makes the forwarded connection
appear local to Orbit. By default, **any process that can reach either end of
the tunnel gets controller access**. For shared machines use `--require-auth`
on the daemon and pair privately in the browser. Use separate browser profiles
for paired daemons on the same hostname because cookies are shared across ports.

## 1. Check dev and start Orbit if needed

Sign in with SSH as your normal user. Substitute your own SSH alias and
verify the host key. In the Orbit checkout on dev, check for an existing
daemon before starting one.

```sh
curl --noproxy '*' -fsS http://127.0.0.1:4780/api/health
```

Reuse a healthy instance with `bind_mode` set to `loopback`. If no daemon is
running against this account database and the port is free, start one in a
terminal that will stay open on dev.

```sh
python3 -I orbitd.py --host 127.0.0.1 --port 4780
```

Leave `--lan` off. Check `auth_required` and `harnesses` in the health response.
Install and sign in to the CLIs you need on dev through their official flows.

## 2. Forward the port from the client

Run this on the desktop or Ubuntu laptop and keep the SSH process open.
This is the `-L 4781:127.0.0.1:4780` forward with an explicit loopback bind.

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:4781:127.0.0.1:4780 -- dev
```

In another client terminal check the destination, then open
`http://127.0.0.1:4781/`. A successful SSH bind alone does not confirm that
the daemon is listening on dev.

```sh
curl --noproxy '*' -fsS http://127.0.0.1:4781/api/health
```

For an unpaired, loopback-only instance, check sessions from a fresh terminal
outside Orbit, in the client's Orbit checkout.

```sh
python3 -I orbit_ctl.py --url http://127.0.0.1:4781 status
```

If port 4781 is busy, choose another free local port and update the URL and
profile together. If forwarding fails after SSH connects, recheck health on
dev. To disconnect, press Ctrl-C in the **forwarding** terminal. Sessions on
dev continue while its daemon runs.

### Save the connection in Remotes

In Orbit 0.16.0, open the **local daemon's** Workspace on the client.
Click the host badge, choose **Settings & Remotes** and use **Add Profile**
with these values. The URL points to the client end of the tunnel. The SSH
host is the machine that runs the daemon.

```json
{
  "name": "dev",
  "url": "http://127.0.0.1:4781",
  "ssh_host": "dev",
  "remote_port": 4780,
  "local_port": 4781,
  "use_mullvad_exclude": false,
  "notes": "Development workspace"
}
```

**Copy** produces a command for you to review and run. Saving a profile
never starts SSH. Enable `use_mullvad_exclude` only if you intend SSH to
bypass the VPN. Check the preview for `mullvad-exclude` since the prefix is
omitted when the helper is unavailable. Profiles live in
`~/.orbit-agy/remotes.json` (mode `0600`, directory `0700`). Observers can read
them. Keep credentials out of every field, including notes and URLs.

The [daemon settings](guide.md#daemon-settings) in the same panel belong
to the selected host. To change dev's Forgejo or Gitea server, LAN viewer,
new project defaults or Codex profile, open the forwarded Workspace and
verify its host and role first. A controller can save non-secret values in
`~/.orbit-agy/settings.json` (mode `0600`) on dev. Environment variables
on that daemon override saved values. Check the **Env override** badges or
run `orbit-ctl --profile dev settings` from an authorized client. Saving
these settings leaves the client's `remotes.json` unchanged.

### Onboard agents on both hosts

Install the [agent kit](runtimes.md#install-the-agent-kit-on-the-desktop-and-dev)
separately on the desktop and `dev`. Both `daemon` and `workspace` exports
include `skills/orbit/` from a complete checkout. For the launcher and
installer, use the checkout or an integrated `daemon` bundle on each host.
Run `python3 -I orbit_ctl.py install-kit` there the first time. After updating
that installation, `orbit-ctl install-kit` refreshes that user's local files.
The SSH forward and the `dev` profile do not install anything remotely.

1. **On dev**, load the `orbit` skill and run `orbit-ctl context`. Record the
   full `daemon_id` and check the project, group, session and shared worker
   capacity. A shell outside Orbit may have no group or session assigned.
2. **On the desktop**, use a fresh terminal outside any local Orbit session.
   With the tunnel open and the `dev` profile saved locally, check both targets.

   ```sh
   orbit-ctl context
   orbit-ctl --profile dev context
   orbit-ctl --profile dev capabilities
   orbit-ctl --profile dev shared
   ```

   The forwarded `daemon_id` must match the one on dev. Check for the
   controller role before writing. An offline context can still show local
   settings and recovery commands. If dev is unreachable or the ID differs,
   stop and check the forward. Browser pairing does not authenticate the CLI.
   For a paired daemon use an authorized Orbit session on dev.
3. **Hand off the work.** Sync the project commit separately. Give the
   receiving coordinator the branch, commit, owned paths, checks and remaining
   tasks. Confirm the destination group on dev because IDs are local to each
   daemon. For parallel writers the coordinator runs `orbit-ctl spawn` with
   `--worktree` on the repository host and assigns disjoint files. Omit
   `--effort` for shared Codex workers.
4. **Confirm receipt.** When instructed, the worker posts from dev with both
   IDs from its assignment. Shared-server shells may lack a session ID.
   Set `group_id` and `session_id` from the dev assignment and `handoff` to
   the summary of the commit, paths, checks and next step.

   ```sh
   orbit-ctl board --group "$group_id" --session "$session_id" \
     --kind handoff --post "$handoff"
   ```

   On the desktop, set `group_id` to the same dev group and run
   `orbit-ctl --profile dev board --group "$group_id"` to confirm the author
   and commit. For the return trip, check the desktop daemon's identity and
   use its own group and session IDs.

## 3. Move workspace metadata to dev (optional)

Forwarding alone needs no migration. To copy a local setup, first put the
actual repositories on dev and verify their directories. Use a controller on
each daemon. Treat the JSON as private because it can contain email addresses,
paths and board history. Keep it outside Git and restrict access to its owner.

With the integrated Wave 7 client, check the installed file, remap and apply
options before transferring anything. Earlier clients lack these commands.

```sh
python3 -I orbit_ctl.py export --help
python3 -I orbit_ctl.py import --help
```

The example assumes `--out FILE`, `--file FILE`, `--remap OLD=NEW` and a dry
run unless you add `--apply`. Confirm the preview behavior in `import --help`
first. Both commands run on the client, so the bundle stays there even when
the target is dev. For paired instances use the browser workflow below.

```sh
umask 077
python3 -I orbit_ctl.py export --url http://127.0.0.1:4780 --out "$HOME/orbit-local.json"
python3 -I orbit_ctl.py import --url http://127.0.0.1:4781 --file "$HOME/orbit-local.json" \
  --mode merge --remap "$HOME/Projects=/srv/projects"
```

1. **Export** from port 4780. Keep host-specific preferences and conversation
   headers excluded unless you need them. Save a separate export of the target
   before making changes.
2. **Preview** on port 4781. For a paired browser use **Export JSON** on the
   source, then select the file, choose `merge`, enter the old and new prefixes
   and choose **Preview import** on the target. The longest complete directory
   prefix wins. The example maps `$HOME/Projects/app` on the client to
   `/srv/projects/app` on dev and leaves `$HOME/Projects-old` alone.
   Check counts and resolve missing project directories before applying.
3. **Apply** the reviewed merge by repeating the import with `--apply` or
   choosing **Apply import**. Preview again after changing any inputs.
   Reserve `replace` for a deliberate restore. It clears the destination's
   existing workspace records.
4. **Verify** the target projects, groups and working directories. Imported
   sessions are `exited`. Restart only the ones you need. Git files, running
   processes and sign-ins stay on the original host. A second merge preview
   should show no duplicate additions.

## Orbit v0.15 Multi-Daemon & Client/Daemon Split RFC

**Proposal for review.** Wave 7 provides bookmarks and manual tunnels. The
next step is to let one owner monitor several independently paired daemons.

- **Host ownership.** Run one `orbitd` per host. It owns the local database,
  CLI processes, PTYs, session buffers, worktrees and authorization checks.
  Disconnecting a client leaves its processes running. Each host remains
  usable on its own.
- **Client routing.** Let `orbit-web` and `orbit-ctl` select a named host.
  Scope every resource ID, cache and WebSocket to the daemon identity. Show
  the host and role beside every terminal and confirmation. Require an explicit
  destination for writes. If dev goes offline, mark it disconnected and never
  replay input or silently fall back to localhost. Start with a separate
  same-origin workspace per tunnel to preserve the existing Host and Origin
  checks.
- **Capability discovery.** After pairing, negotiate a versioned, read-only
  capability response with a stable daemon ID, API and bundle schema versions,
  current role, available harnesses, session modes and supported operations.
  Refresh on reconnect. Hide unsupported actions and invalidate the selection
  if a forwarded port now points at another daemon. Older servers can still
  open in their own workspace. Enforce permissions again on every server call.
- **Authentication and SSO.** Keep SSH transport, Orbit pairing and provider
  sign-in independent. Use revocable, per-daemon controller or observer
  sessions. Future CLI pairing could use a user-approved browser flow with
  short-lived credentials held in memory. For provider SSO, let the owner
  complete the unmodified CLI's documented login on the execution host,
  including browser or device authorization where supported. Keep login,
  logout and account changes under explicit user control.

Follow [Orbit's service boundaries](terms.md). Never read keyrings or private
transcripts, copy OAuth state, store credentials in profiles or bundles, pool
seats, auto-rotate accounts, or proxy raw model requests. Verify the split with
two daemons using overlapping session IDs, one observer connection, a dropped
tunnel and a port reassigned to a different host before enabling cross-host use.
