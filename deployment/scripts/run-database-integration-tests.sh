#!/usr/bin/env bash
# Exercise the deployed unified database API from an isolated client Job.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
NS="${NS:-algot-data}"
IMAGE="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["toolbox"])' \
  "$ROOT/deployment/manifests/arm64-digests.json")"

kubectl -n "$NS" create configmap unified-integration-test-script \
  --from-file=unified_live_service_tests.py="$ROOT/Data/Database/tests/integration/unified_live_service_tests.py" \
  --dry-run=client -o yaml | kubectl apply -f - >/dev/null

JOB="$(sed "s|__TOOLBOX_IMAGE__|$IMAGE|g" \
  "$ROOT/kubernetes/database/unified-integration-test.yaml" \
  | kubectl -n "$NS" create -f - -o name)"
echo "Running $NS/$JOB"
if ! kubectl -n "$NS" wait --for=condition=complete "$JOB" --timeout=900s; then
  kubectl -n "$NS" describe "$JOB" >&2 || true
  kubectl -n "$NS" logs "$JOB" --all-containers=true >&2 || true
  exit 1
fi
kubectl -n "$NS" logs "$JOB" --all-containers=true
