# Hordebash Fleet Service Deployment Guide

These files are templates for running the standalone Hordebash fleet services under
a user systemd session and, optionally, sharing the read-only page with your own devices over Tailscale Serve.

## 1. Check the paths in the unit files

Both units start `%h/.local/bin/hordebash`, where `pipx install` puts the command. If yours is elsewhere
(`command -v hordebash`), change `ExecStart` in both files.

Default service locations and listeners:
- `hordebash-fleet-mcp.service`: MCP server on `127.0.0.1:2151`, store `~/.hordebash/fleet/fleet.sqlite3`.
- `hordebash-fleet-view.service`: snapshot publisher (read-only against the store) plus
  read-only web page on `127.0.0.1:2150`, serving snapshots from `~/.hordebash/fleet/web`.
  Login emails stay off the page unless you add `--show-emails` after `publish`.

Do not bind either service to a wildcard or LAN address, and never proxy the
MCP port (`2151`) to the tailnet.

## 2. Install and start the systemd user units

```sh
mkdir -p ~/.config/systemd/user ~/.hordebash/fleet/web
cp deploy/systemd/hordebash-fleet-mcp.service ~/.config/systemd/user/
cp deploy/systemd/hordebash-fleet-view.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now hordebash-fleet-mcp.service hordebash-fleet-view.service
```

Optional (keep user services running when logged out):

```sh
loginctl enable-linger "$USER"
```

Verify the local services:

```sh
systemctl --user status hordebash-fleet-mcp.service hordebash-fleet-view.service
ss -tln | grep -E '2150|2151'
curl -sf http://127.0.0.1:2150/v1/snapshot
```

## 3. Optional: share the read-only page on your tailnet (no Funnel)

First check existing Tailscale Serve configuration and confirm your chosen
HTTPS port (for example `8443`) is free:

```sh
tailscale serve status
ss -tln | grep 8443
```

Expose `127.0.0.1:2150` to the whole tailnet over HTTPS on that free port (do
NOT use `tailscale funnel`):

```sh
tailscale serve --bg --https=8443 http://127.0.0.1:2150
```

This exposes only the read-only viewer (`127.0.0.1:2150`) to authenticated
devices on your tailnet with no extra login, cookie, or device allowlist, and
does not expose it to the public internet.

## 4. Check the Tailscale Serve proxy

Inspect the active Serve configuration and confirm Funnel is not enabled:

```sh
tailscale serve status
```

Expected output shows `https://<node>.<tailnet>.ts.net:8443` proxying to
`http://127.0.0.1:2150` with `(tailnet only)` and no Funnel block.

Verify from a tailnet host (replace with your machine's MagicDNS name):

```sh
curl -sf "https://<node>.<tailnet>.ts.net:8443/" >/dev/null && echo "UI OK"
curl -sf "https://<node>.<tailnet>.ts.net:8443/v1/snapshot" | head -c 200
```

Confirm write methods remain rejected:

```sh
curl -i -s -X POST "https://<node>.<tailnet>.ts.net:8443/v1/snapshot" | head -n 1
```
