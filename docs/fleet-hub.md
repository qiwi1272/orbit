# Orbit fleet hub on a small Linux host

Run the read-only dashboard on a dedicated host such as a small Linux SBC or VM
(1 GiB RAM is plenty), shown here as `hub@192.168.1.21`. Keep
the repositories, CLI sign-ins, shared server and workers on `dev`
(`192.168.1.20`). Substitute your own SSH logins and addresses. The hub polls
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
ssh hub@192.168.1.21 'python3 --version && install -d -m 700 ~/orbit-hub'
scp -rp /tmp/orbit-hub-bundle/. hub@192.168.1.21:orbit-hub/
ssh hub@192.168.1.21 'python3 -I -B ~/orbit-hub/orbit_hub.py --help'
```

## Connect the hub to dev

Use SSH when direct access to `192.168.1.20:4780` or `192.168.1.20:8080` is
filtered or the services listen only on dev's loopback. Leave the firewall
rules in place. On the hub host, replace `user` with your dev login and keep this
command running. The second forward assumes a LAN viewer on dev's loopback.
Omit that forward if using local snapshots.

```sh
ssh -N -o ExitOnForwardFailure=yes \
  -L 127.0.0.1:14780:127.0.0.1:4780 \
  -L 127.0.0.1:18080:127.0.0.1:8080 -- user@192.168.1.20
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

For local snapshots, replace `--lan-viewer-url http://127.0.0.1:18080` with
`--snapshot-dir /home/hub/orbit-hub/snapshots`. Publish one JSON object
per regular `*.json` file (up to 256 KiB each) in this dedicated directory.
The filename stem identifies the source. Snapshots take precedence over a
viewer, even when the directory is empty. Omit both options for fleet only.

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
`ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:28080:127.0.0.1:8080 -- hub@192.168.1.21`.
Open `http://127.0.0.1:28080/`. The dashboard polls every 10 seconds.
Use **Refresh** to bypass the five-second fleet cache.
