#!/usr/bin/env bash
# Install the local Oracle database bridge as a restarting user service.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT_PATH="$UNIT_DIR/algot-oracle-db-tunnel.service"
BRIDGE_ADDRESS="$(docker network inspect algot-db-net --format '{{range .IPAM.Config}}{{.Gateway}}{{end}}')"
if [[ "$BRIDGE_ADDRESS" != "172.20.0.1" ]]; then
  echo "Expected algot-db-net gateway 172.20.0.1, found $BRIDGE_ADDRESS" >&2
  exit 1
fi
mkdir -p "$UNIT_DIR"
cat >"$UNIT_PATH" <<EOF
[Unit]
Description=AlgoT private bridge to Oracle unified market database
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=$REPO_ROOT/deployment/scripts/oracle-db-tunnel.sh
Restart=always
RestartSec=10
Environment=TUNNEL_BIND_ADDRESS=172.20.0.1
Environment=TUNNEL_PORT=18001

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now algot-oracle-db-tunnel.service
systemctl --user status --no-pager algot-oracle-db-tunnel.service
