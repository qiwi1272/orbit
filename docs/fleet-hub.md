# Orbit fleet hub on a small Linux host

Run the read-only dashboard on a dedicated host such as a small Linux SBC or VM.
The examples use SSH aliases `hub` for that host and `dev` for the host running
the workers. Keep the repositories, CLI sign-ins and shared server on `dev`.
Substitute your own SSH aliases and verify each host key. The hub polls
public health and optional status data. It has no login screen. Keep it on
loopback and use SSH from trusted devices.

## Prepare dev for up to 16 workers

1. Install the official Codex CLI on dev under the account that runs Orbit.
   Check `codex --version` and complete `codex login` there if needed.
2. Set `model_reasoning_effort = "ultra"` at the top level of
   `~/.codex/config.toml`, before the first section. Update the existing
   setting if present. Use the shared defaults for these workers.
3. Check `codex app-server daemon version`. If inactive, run
   `codex app-server daemon start` and verify the running state.
4. Check `curl --noproxy '*' -fsS http://127.0.0.1:4780/api/health`.
   Reuse a healthy loopback daemon with `auth_required` set to `true`.
   If no daemon is running and the port is free, start one from the
   Orbit checkout on dev with
   `python3 -I orbitd.py --host 127.0.0.1 --port 4780 --require-auth`.
   Forwarding exposes the whole daemon to local processes on the hub host. Check
   that pairing is required before forwarding port 4780. The hub only
   reads public health data and needs no credentials.
5. In the Orbit workspace on dev, check **Shared servers** for
   `mode = shared`, the active count and enough headroom for the additional
   workers. From idle the estimate for 16 is 2,048 + 16 × 150 = 4,448 MiB
   available. Start in small batches and recheck memory, CPU and headroom
   before adding workers. The estimate cannot predict build or test peaks.

## Install the hub bundle

From the Orbit checkout, export the `hub` bundle (`orbit_hub.py` plus
`orbit_lib/`), verify the SSH host key, and check for Python 3.9+ on the hub
host. The hub needs only the standard library and these files.

```sh
python3 -I orbit_runtimes.py export --runtime hub --dest /tmp/orbit-hub-bundle
ssh hub 'python3 --version && install -d -m 700 ~/orbit-hub'
scp -rp /tmp/orbit-hub-bundle/. hub:orbit-hub/
ssh hub 'python3 -I -B ~/orbit-hub/orbit_hub.py --help'
```

## Connect the hub to dev

Forward dev's loopback services over SSH. Leave the firewall rules in place.
On the hub host, keep this command running. The second forward assumes a
LAN viewer on dev's loopback. Omit that forward and its `curl` check if
using [local snapshots](#publish-status-snapshots).

```sh
ssh -N -o ExitOnForwardFailure=yes \
  -L 127.0.0.1:14780:127.0.0.1:4780 \
  -L 127.0.0.1:18080:127.0.0.1:8080 -- dev
```

In a second hub terminal check each destination. The separate port
`18080` keeps the viewer upstream distinct from the hub on `8080`.

```sh
curl --noproxy '*' -fsS http://127.0.0.1:14780/api/health
curl --noproxy '*' -fsS -o /dev/null http://127.0.0.1:18080/status.json
```

As `hub`, save the following array in `~/orbit-hub/remotes.json` with
`umask 077`. Run `chmod 600 ~/orbit-hub/remotes.json` and keep the directory
at `0700`. Use regular files and omit credentials from all fields.

```json
[
  {"name": "dev", "url": "http://127.0.0.1:14780", "local_port": 14780, "remote_port": 4780}
]
```

## Start the hub service

Save this example as `/etc/systemd/system/orbit-hub.service`. It assumes
the home directory is `/home/hub` and the SSH forwards run separately.

```ini
[Unit]
Description=Orbit read-only fleet hub
After=network.target

[Service]
User=hub
WorkingDirectory=/home/hub/orbit-hub
ExecStart=/usr/bin/python3 -I -B /home/hub/orbit-hub/orbit_hub.py \
    --host 127.0.0.1 --port 8080 --remotes /home/hub/orbit-hub/remotes.json \
    --lan-viewer-url http://127.0.0.1:18080 --cache-ttl 5
Restart=on-failure
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=read-only

[Install]
WantedBy=multi-user.target
```

For local snapshots, pass `--snapshot-dir /home/hub/orbit-hub/snapshots`
either on its own or alongside `--lan-viewer-url http://127.0.0.1:18080`.
Publish one JSON object per regular `*.json` file (up to 256 KiB each) in
this dedicated directory; the filename stem identifies the source. When both
flags are set, the Hub merges live viewer hosts and venues with local
snapshot `sources` (local snapshot stems override matching viewer source
names and stay visible even if the viewer is temporarily unreachable). Omit
both options for fleet only.

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now orbit-hub.service
curl --noproxy '*' -fsS http://127.0.0.1:8080/healthz
curl --noproxy '*' -fsS 'http://127.0.0.1:8080/fleet.json?refresh=1'
curl --noproxy '*' -fsS http://127.0.0.1:8080/status.json
```

Expect `ok: true` for the hub and `daemons_online: 1` for the sample fleet
when dev is reachable. Check the viewer summary or snapshot `sources`
separately. After reboot or an SSH disconnect, reestablish the forwards
and repeat the destination checks before troubleshooting the hub.

On your desktop, run
`ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:28080:127.0.0.1:8080 -- hub`.
Open `http://127.0.0.1:28080/`. The dashboard polls every 10 seconds.
Use **Refresh** to bypass the five-second fleet cache.

## Publish status snapshots

With `--snapshot-dir`, `GET /status.json` returns a `schema: 1` object
with `execution_enabled: false` and a `sources` map. Each source is the
contents of one file, keyed by its filename without `.json`. For example,
`operator_queue.json` and `telemetry.json` can produce this response.

```json
{
  "schema": 1,
  "execution_enabled": false,
  "sources": {
    "operator_queue": {
      "schema": 1,
      "kind": "operator_queue",
      "items": [
        {"id": "R1", "title": "Review the patch", "status": "READY_FOR_YOU"}
      ]
    },
    "telemetry": {
      "schema": 1,
      "kind": "telemetry",
      "title": "Worker capacity",
      "metrics": [
        {"label": "Active", "value": 3, "limit": 8, "unit": "workers", "status": "OK"}
      ]
    }
  }
}
```

The dashboard selects cards by `kind`, so you can name sources after
different projects. In viewer mode, the Hub reads the same source objects
from `venues[].details` in the LAN viewer summary.

- **Action queue** uses `sources.operator_queue.items` in this example.
  Give each item a `title` or `id` and a `status` of `READY_FOR_YOU`,
  `IN_PROGRESS`, `WAITING_EXTERNAL`, `HOLD` or `DONE`. The **Waiting** filter
  includes both waiting and held items. Optional `owner` and `note` fields
  explain who should act and why. Filters only change the display.
- **Telemetry** uses `sources.telemetry.metrics`. Give each metric a `label`
  and `value`. Optional `limit`, `unit`, `status`, `tone`, and `note`/`detail`
  fields add context to the reading. Optional `title`, `summary`, and
  `updated_at`/`updated_utc` fields label the group.

To publish a single `schema: 1` source atomically (`0600` + `os.replace`)
without writing a helper script, use either the Hub CLI or `orbit-ctl`:

```sh
python3 -I -B orbit_hub.py --publish-snapshot snapshots telemetry --input telemetry.json
orbit-ctl hub-publish --snapshot-dir snapshots --name telemetry --input telemetry.json
```

To try the example, save the response above as `example-status.json` in the
hub bundle directory, outside `snapshots/`. Run this from that directory
as the snapshot owner. Use an empty test directory or choose unused source
names, since publishing replaces the previous file for each name.

```sh
python3 -I -B - <<'PY'
import json
from pathlib import Path
import runpy

publish = runpy.run_path("orbit_hub.py")["write_snapshot_atomic"]
status = json.loads(Path("example-status.json").read_text(encoding="utf-8"))
for name, source in status["sources"].items():
    publish("snapshots", name, source)
PY
```

`write_snapshot_atomic` redacts the source, enforces the 256 KiB limit
and writes a `0600` temporary file in the snapshot directory. It flushes
and syncs the file before calling Python's `os.replace`. Each reader sees
a complete old or new file. Updates to separate sources are independent.
Use an owner-only directory without symlinks and keep private data out of
the input. Check `/status.json` for the new values. The Hub accepts no
status uploads and never executes queue items.
