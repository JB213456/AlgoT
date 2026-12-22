#!/usr/bin/env bash
# Keep the Oracle ClusterIP database reachable only from the local strategy
# Docker bridge. kubectl obtains a short-lived OKE token through the OCI CLI.
set -euo pipefail
export PATH="$HOME/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
KUBECONFIG_PATH="${KUBECONFIG_PATH:-$HOME/.kube/algot-oke.config}"
TUNNEL_BIND_ADDRESS="${TUNNEL_BIND_ADDRESS:-172.20.0.1}"
TUNNEL_PORT="${TUNNEL_PORT:-18001}"

KUBECONFIG_PATH="$KUBECONFIG_PATH" "$REPO_ROOT/deployment/scripts/setup-kubeconfig.sh" >/dev/null
exec kubectl --kubeconfig "$KUBECONFIG_PATH" -n algot-data port-forward \
  --address "$TUNNEL_BIND_ADDRESS" service/market-data-db-unified \
  "$TUNNEL_PORT:8001"
