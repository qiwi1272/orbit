# Orbit runtime guide

Use one `daemon` on each machine that runs work. Add a `workspace` on your
desktop to switch between daemons, a `hub` for read-only monitoring, or
`accounts` for the desktop account panel. Each runtime runs independently
with Python 3.9+ in isolated mode. There is no pip install or frontend build.

| Runtime | Start from its bundle | Responsibilities and boundaries |
| --- | --- | --- |
| `daemon` | `python3 -I orbitd.py` | Owns sessions, PTYs, structured execution, worktrees, pairing and SQLite. Includes `orbit_ctl.py`, the HTTP/WebSocket server, `web/` and `skills/orbit/`. No Tk or desktop login helpers. |
| `workspace` | `python3 -I orbit_workspace.py` | Serves `web/` and routes HTTP and terminal WebSockets to loopback daemons. Bundles `skills/orbit/` for local reference. No coordination CLI, Tk, SQLite, PTY, execution or daemon authentication backend. |
| `hub` | `python3 -I orbit_hub.py` | Serves a built-in read-only dashboard. Just `orbit_hub.py` and `orbit_lib/` (`__init__.py`, `orbit_remotes.py`, `orbit_forgejo.py`, `orbit_lan_viewer.py`). No `web/`, session control, database, pairing, Tk or WebSockets. |
| `accounts` | `python3 -I orbit.py` | Tk account directory, SQLite, login, launch, status, title and notification helpers. No `web/`, PTY backend, WebSocket server, hub or workspace router. |

## Verify and package a release

Run `orbit_runtimes.py` from the **complete source checkout**. The packager
itself stays there. Use a fresh output directory outside the checkout for
each release. Stop if verification reports missing files or violations.

```sh
python3 -I orbit_runtimes.py list --json
python3 -I orbit_runtimes.py verify --json
python3 -I orbit_runtimes.py verify --runtime workspace --root "$PWD"

umask 077
release="$(mktemp -d "$HOME/orbit-release.XXXXXXXX")"
for runtime in daemon workspace hub accounts; do
  python3 -I orbit_runtimes.py export --runtime "$runtime" --dest "$release/$runtime" || break
done
```

- `list --json` shows each entry point, Python files, `include_web`,
  `include_skills` and forbidden imports. `verify` checks Python files and
  scans imports and literal `sibling()` calls. Expect `ok` to be true with
  empty `missing_files` and `violations`. Run the service checks below separately.
- `export` copies the listed Python files. Only `daemon` and `workspace` also
  copy regular files recursively from `web/` and `skills/`, skipping hidden
  entries. This includes `skills/orbit/SKILL.md` and its `references/`.
  Minimal source trees may omit `skills/`. A symlink or file in place of
  that directory fails the export. Keep both trees free of symlinks and
  choose a destination outside them.
- New directories use `0700`. Python files, skills and the manifest use
  `0600`, and web assets use `0644`. Preserve the layout and modes in transit.
  Repositories, profiles, databases and CLI sign-ins stay on their own hosts.
- The default `runtime-manifest.json` contains schema `1`, runtime, entry point
  and SHA-256 hashes keyed by relative file path. Retain a trusted copy for
  comparison after transfer. `--no-manifest` omits it. All four subcommands
  accept `--json` for automation.

For a release with the agent kit, check the exported workspace against the
original manifest and confirm it includes the Orbit skill.
After transfer, set `bundle` to the installed directory and supply the trusted
manifest separately.

```sh
bundle="$release/workspace"
python3 -I - "$bundle" "$release/workspace/runtime-manifest.json" <<'PY'
import hashlib, json, pathlib, sys
root, manifest = map(pathlib.Path, sys.argv[1:])
data = json.loads(manifest.read_text(encoding="utf-8"))
if data["runtime"] in ("daemon", "workspace") and "skills/orbit/SKILL.md" not in data["files"]:
    raise SystemExit("This release lacks the Orbit skill")
for name, digest in data["files"].items():
    path = root / name
    if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise SystemExit(f"Check failed for {name}")
print(data["runtime"], len(data["files"]), "files verified")
PY
```

### Install the agent kit on the desktop and dev

Exporting a bundle leaves user settings untouched. On each host where AGY
or Codex will coordinate work, use a complete checkout or an integrated
`daemon` bundle containing `orbit_ctl.py`, `orbit_lib/orbit_agent_kit.py` and
`skills/orbit/`. The `workspace` bundle lacks the CLI and installer.
Keep the installation directory in place because the launcher points to
its `orbit_ctl.py`. Add `~/.local/bin` to the user's `PATH`.

Preview the local changes with `python3 -I orbit_lib/orbit_agent_kit.py install --dry-run`.
Review any stale files marked for removal in the two managed skill directories.
Then run these commands from the installation directory on each host.

```sh
python3 -I orbit_ctl.py install-kit
python3 -I orbit_lib/orbit_agent_kit.py status
orbit-ctl context
```

The defaults install `~/.local/bin/orbit-ctl`, sync `~/.agents/skills/orbit/`
and `~/.codex/skills/orbit/`, and update the Orbit block in
`~/.codex/AGENTS.md`. Run `orbit-ctl install-kit` to refresh an existing
installation after an in-place update. If the path changes, repeat the
installation from the new directory. Before a
[desktop ↔ dev handoff](remote-dev.md#onboard-agents-on-both-hosts), compare
the `daemon_id` from `orbit-ctl --profile dev context` on the desktop with
the one from `orbit-ctl context` on dev.

### Generate a systemd unit

`systemd` renders a unit for `daemon`, `workspace` or `hub`. Use the absolute
**installation** path on the target host. For example, preview a hub unit
before installing it on the hub host.

```sh
python3 -I orbit_runtimes.py systemd --runtime hub \
  --workdir /home/hub/orbit-hub --python-bin /usr/bin/python3 \
  --host 127.0.0.1 --port 8080
```

Review `WorkingDirectory`, `ExecStart`, `NoNewPrivileges=true` and
`PrivateTmp=true`. For a daemon, `--path-prefix` can add the absolute
directory containing the user's CLI binaries. Run as the owning,
unprivileged user. For a system unit set `User=` accordingly. Check profile
paths and any additional flags against the foreground command first.
Keep pairing credentials out of service logs. Use a private interactive
terminal for a daemon that displays pairing tokens at startup.
[Fleet hub service installation](fleet-hub.md#start-the-hub-service)
covers a complete unit, custom remotes, installation and health checks.

## Run the daemon on dev

The examples use `user@192.168.1.20` for dev and `hub@192.168.1.21` for the hub host.
Substitute your own SSH logins and addresses and verify the host keys.
Work under the account that owns the projects. Install and sign in to the
required unmodified CLIs there. Check for an existing daemon first.

```sh
curl --noproxy '*' -fsS http://127.0.0.1:4780/api/health
```

Reuse a healthy instance. For a new installation with a free port and no
daemon using the account database, start in a private terminal on dev.

```sh
python3 -I orbitd.py --host 127.0.0.1 --port 4780 --require-auth
```

Check health again. Expect `bind_mode` of `loopback`, `auth_required` true
and the intended `harnesses`. Compare the full `daemon_id` with the one
through each tunnel. The ID normally lives beside
`~/.orbit-agy/accounts.sqlite3` in `daemon-id`. Keep each machine's ID local.
Require pairing before forwarding because a tunnel also gives local
processes on the client a route to the daemon.

The daemon serves its own workspace at `http://127.0.0.1:4780/`. In this
mode `/workspace/hosts` returns 404, the switcher stays hidden and paths
start directly with `/api/` and `/ws/`.

## Use a desktop as a multi-daemon thin client

1. On the desktop, keep this [SSH local forward](https://man.openbsd.org/ssh.1#L)
   running. Port `4780` on the desktop remains available for its own daemon.

   ```sh
   ssh -N -o ExitOnForwardFailure=yes \
     -L 127.0.0.1:4781:127.0.0.1:4780 -- user@192.168.1.20
   ```

2. In another desktop terminal, check the destination. A listening SSH port
   alone cannot confirm the remote service is up.

   ```sh
   curl --noproxy '*' -fsS http://127.0.0.1:4781/api/health
   ```

3. Add `dev` to the JSON array in `~/.orbit-agy/remotes.json` on the
   **desktop**. Preserve existing entries. Use a private directory (`0700`),
   a regular file (`0600`) and unique names. Reserve `local` for the built-in
   daemon. Profiles contain no credentials. Saving a profile does not start SSH.

   ```json
   [
     {"name": "dev", "url": "http://127.0.0.1:4781", "ssh_host": "user@192.168.1.20",
      "local_port": 4781, "remote_port": 4780}
   ]
   ```

4. From the workspace bundle on the desktop, start the router.

   ```sh
   python3 -I orbit_workspace.py --host 127.0.0.1 --port 4790 \
     --local-daemon http://127.0.0.1:4780 --remotes "$HOME/.orbit-agy/remotes.json"
   ```

   The router has no independent login. Both `--host` and the target of
   `--local-daemon` must be on loopback. Use the bundled `web/` or point
   `--web-root` at a matching asset directory. A local daemon is optional.
   Without one, select `dev` even if `local` appears offline.

5. Check configuration, live probes and the routed health response in
   another terminal. Open `http://127.0.0.1:4790/` and select **dev**.

   ```sh
   curl --noproxy '*' -fsS http://127.0.0.1:4790/workspace/config
   curl --noproxy '*' -fsS http://127.0.0.1:4790/workspace/hosts
   curl --noproxy '*' -fsS http://127.0.0.1:4790/d/dev/api/health
   ```

Expect `mode` of `workspace` and `dev` with `proxied` and `reachable` both
true. Pair privately for each daemon when prompted. Check the selected host
and role before sending input. Controllers can change sessions. Observers
can read them. Each daemon owns its own session IDs. Session 1 on dev
uses `/d/dev/ws/sessions/1` and has no relation to session 1 on local.
The router scopes pairing cookies to `/d/<host>/`. It checks browser origins
on writes and WebSocket upgrades. Closing the client leaves daemon sessions
running.

### Diagnose a failed host selection

| Symptom | Action |
| --- | --- |
| `(tunnel required)` or `403 loopback_only` | The target is a bookmark outside loopback. Forward a free local port, change the profile URL to that port and reload. Only `127.0.0.1`, `localhost` and `::1` targets can be proxied. |
| `(offline)` or `502 host_offline` | Check health on dev, then on the forwarded port. Restore SSH and choose **Reconnect**. A failed reconnect keeps the selected host. |
| `409 daemon_mismatch` | A request with `X-Orbit-Expected-Daemon-Id` failed the router's live health check before forwarding. Stop input. Compare the full daemon IDs and verify the SSH destination. Correct the forward or confirm the intended replacement before **Reconnect** accepts the refreshed identity. |
| `404 not_found` on a routed path | Check the profile name and the router's `--remotes` file. Restore the profile or explicitly choose another host. |

After recovery, check the host, role and session again before deciding
whether a previous action needs to be repeated.

## Monitor from a small Linux host

Check whether your hub host has a firewall installed. The hub is read-only and unauthenticated.
Bind it to loopback and forward the dashboard to your desktop. Leave
repositories, workers, CLI logins and the daemon on dev.

From the machine where you exported the bundles, copy the hub into a fresh
directory on the hub host. Check that Python is at least 3.9.

```sh
ssh hub@192.168.1.21 'python3 --version && install -d -m 700 ~/orbit-hub'
scp -rp "$release/hub/." hub@192.168.1.21:orbit-hub/
```

On the hub host, forward dev's daemon to `14780` and its optional LAN status viewer
to `18080`. Omit the second forward when there is no viewer. Keep the SSH
session open.

```sh
ssh -N -o ExitOnForwardFailure=yes \
  -L 127.0.0.1:14780:127.0.0.1:4780 \
  -L 127.0.0.1:18080:127.0.0.1:8080 -- user@192.168.1.20
```

In another hub terminal, save the following in `~/orbit-hub/remotes.json`
with mode `0600`. The hub reads its own profiles and needs no pairing token.

```json
[{"name": "dev", "url": "http://127.0.0.1:14780", "local_port": 14780, "remote_port": 4780}]
```

```sh
cd ~/orbit-hub
curl --noproxy '*' -fsS http://127.0.0.1:14780/api/health
python3 -I orbit_hub.py --host 127.0.0.1 --port 8080 --remotes "$PWD/remotes.json" \
  --lan-viewer-url http://127.0.0.1:18080
```

Omit `--lan-viewer-url` for fleet only, or pass `--snapshot-dir` alone or
alongside `--lan-viewer-url`. Combined mode merges live viewer hosts and venues
with local snapshot sources, and local filenames override matching viewer
source names.
In a separate hub terminal check the hub, fleet and optional status feed.

```sh
curl --noproxy '*' -fsS http://127.0.0.1:8080/healthz
curl --noproxy '*' -fsS 'http://127.0.0.1:8080/fleet.json?refresh=1'
curl --noproxy '*' -fsS http://127.0.0.1:8080/status.json
```

Expect `ok` true and `daemons_online` of 1 for this example. On the desktop,
run the following and open `http://127.0.0.1:28080/`. After a disconnect or
reboot, restore both SSH links and repeat the checks.

```sh
ssh -N -o ExitOnForwardFailure=yes \
  -L 127.0.0.1:28080:127.0.0.1:8080 -- hub@192.168.1.21
```

### dev UFW and SSH options

Inspect `sudo ufw status verbose` and `ss -ltn` on **dev** first. With working
SSH the forwards above need no new LAN access to ports `4780` or `8080`.
A firewall rule alone cannot expose a service bound to loopback.

For an intentionally LAN-bound status viewer on a trusted network, preview
a rule limited to the hub host address. See [Ubuntu's UFW guide](https://ubuntu.com/server/docs/how-to/security/firewalls/)
for source restrictions and dry runs.

```sh
sudo ufw --dry-run allow proto tcp from 192.168.1.21 to 192.168.1.20 port 8080
```

Only apply a reviewed rule by dropping `--dry-run` if direct access is
required. Recheck `sudo ufw status verbose`. For that setup use
`--lan-viewer-url http://192.168.1.20:8080` on the hub host and omit the viewer
forward. For direct daemon access, restrict the source to the intended
personal device and use [paired LAN mode with TLS](guide.md#read-only-panels-and-personal-lan-access).
The workspace router still requires a loopback tunnel. Never expose the
unauthenticated router or hub on the LAN.

## Run the accounts panel

On a graphical Linux desktop with Tk available, run `python3 -I orbit.py`
or `python3 -I orbit.py --overlay` from the accounts bundle. Use the official
CLI sign-in flow on that machine. The panel's **Workspace** shortcut can
open an existing daemon on `4780`. Start the separate daemon bundle first
if needed. Open the multi-host router at `4790` in the browser. The optional
Linux status-line integration references `orbit_gate.sh` and needs the full
checkout. Follow [Orbit's service boundaries](terms.md) and keep provider
credentials out of profiles and bundles.
