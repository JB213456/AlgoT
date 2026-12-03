#!/usr/bin/env bash
# Launch a backfill GROUP (not a single symbol) as a Kubernetes Job, using
# the same template run-backfill.sh uses but pointed at the console script
# that group ships as, inside the ingestion image (see Backfill/pyproject.toml's
# [project.scripts]). Symbols are not passed on the command line: each group
# script queries market_data_db's REFERENCE dataset for its own assigned
# symbols at run time (see backfill_engine.registry).
#
#   run-group-backfill.sh standard         # Alpaca+LSE equities/ETFs/crypto
#   run-group-backfill.sh lse-spot         # LSE-only spot FX/commodity/VIX
#   run-group-backfill.sh lse-yield        # LSE-only Treasury yields
#   run-group-backfill.sh sec-edgar        # SEC EDGAR-only fundamentals (equities/ETFs)
#   run-group-backfill.sh full             # every group, one after another
#   run-group-backfill.sh seed-registry    # (re)seed the symbol registry
#
# The alternative, for a quick run against the live pod's own coverage store:
#   kubectl exec -n algot-data deployment/data-ingestion -c live-ingestion -- \
#     market-backfill-standard
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
NS=algot-data
TEMPLATE="$REPO_ROOT/kubernetes/ingestion/backfill-job.yaml"
TF_DIR="${TF_DIR:-$REPO_ROOT/infrastructure/terraform}"
TERRAFORM="${TERRAFORM:-terraform}"
DIGESTS="${DIGEST_FILE:-$REPO_ROOT/deployment/manifests/arm64-digests.json}"
FOLLOW="${FOLLOW:-1}"

GROUP="${1:-}"
case "$GROUP" in
  standard)       COMMAND=market-backfill-standard ;;
  lse-spot)       COMMAND=market-backfill-lse-spot ;;
  lse-yield)      COMMAND=market-backfill-lse-yield ;;
  sec-edgar)      COMMAND=market-backfill-sec-edgar ;;
  full)           COMMAND=market-backfill-full ;;
  seed-registry)  COMMAND=market-backfill-seed-registry ;;
  *)
    echo "Usage: $0 standard|lse-spot|lse-yield|sec-edgar|full|seed-registry [extra args]" >&2
    echo "  e.g. $0 standard --phase 4,5   # resume just the hourly/intraday phases" >&2
    exit 2
    ;;
esac
shift
EXTRA_ARGS=("$@")

export OCI_CLI_SUPPRESS_FILE_PERMISSIONS_WARNING=True

INGESTION_IMAGE="$(python3 -c "import json;print(json.load(open('$DIGESTS'))['ingestion'])")"
TOOLBOX_IMAGE="$(python3 -c "import json;print(json.load(open('$DIGESTS'))['toolbox'])")"
OCI_NAMESPACE="$("$TERRAFORM" -chdir="$TF_DIR" output -raw objectstorage_namespace)"

# Only one backfill at a time: concurrent historical downloads would compete
# with live ingestion for the node's CPU and breach provider rate limits.
RUNNING=$(kubectl -n "$NS" get jobs -l app.kubernetes.io/name=data-backfill \
  -o jsonpath='{range .items[?(@.status.active>0)]}{.metadata.name}{"\n"}{end}' 2>/dev/null | grep -c . || true)
if [[ "${RUNNING:-0}" -gt 0 ]]; then
  echo "A backfill Job is already active. Wait for it or delete it first:" >&2
  kubectl -n "$NS" get jobs -l app.kubernetes.io/name=data-backfill >&2
  exit 1
fi

RENDERED="$(mktemp)"
trap 'rm -f "$RENDERED"' EXIT

sed -e "s|__INGESTION_IMAGE__|$INGESTION_IMAGE|g" \
    -e "s|__TOOLBOX_IMAGE__|$TOOLBOX_IMAGE|g" \
    -e "s|__OCI_NAMESPACE__|$OCI_NAMESPACE|g" \
    "$TEMPLATE" > "$RENDERED"

python3 - "$RENDERED" "$COMMAND" "${EXTRA_ARGS[@]}" <<'PY'
import sys, pathlib, yaml

path = pathlib.Path(sys.argv[1])
command = sys.argv[2]
extra_args = sys.argv[3:]
doc = yaml.safe_load(path.read_text())

containers = doc["spec"]["template"]["spec"]["containers"]
backfill = next(c for c in containers if c["name"] == "backfill")
# args[1] is "$0" in the shell script (args[0]); replacing it with the
# group's console script is all this template needs to run a whole group
# instead of a single --symbol backfill. Anything after the group name on
# this script's own command line (e.g. --phase 4,5) is passed straight
# through to that console script.
backfill["args"][1] = command
backfill["args"].extend(extra_args)

path.write_text(yaml.safe_dump(doc, default_flow_style=False, sort_keys=False))
print(f"backfill command: {command} {' '.join(extra_args)}".rstrip())
PY

echo "==> Creating backfill Job"
JOB_NAME="$(kubectl -n "$NS" create -f "$RENDERED" -o jsonpath='{.metadata.name}')"
echo "    job/$JOB_NAME"

if [[ "$FOLLOW" != "1" ]]; then
  echo "Follow it with: kubectl -n $NS logs -f job/$JOB_NAME -c backfill"
  exit 0
fi

echo "==> Waiting for the pod to start"
for _ in $(seq 1 60); do
  POD="$(kubectl -n "$NS" get pod -l "job-name=$JOB_NAME" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
  [[ -n "$POD" ]] && break
  sleep 3
done
[[ -n "${POD:-}" ]] || { echo "Pod never appeared; inspect: kubectl -n $NS describe job/$JOB_NAME" >&2; exit 1; }

kubectl -n "$NS" wait --for=condition=Initialized "pod/$POD" --timeout=300s >/dev/null 2>&1 || true
kubectl -n "$NS" logs -f "$POD" -c backfill || true

echo
echo "==> Result"
kubectl -n "$NS" get job "$JOB_NAME" -o wide
SUCCEEDED="$(kubectl -n "$NS" get job "$JOB_NAME" -o jsonpath='{.status.succeeded}' 2>/dev/null)"
if [[ "${SUCCEEDED:-0}" == "1" ]]; then
  echo "Backfill group completed. Coverage snapshot uploaded to object storage."
else
  echo "Backfill group did not report success." >&2
  kubectl -n "$NS" describe job "$JOB_NAME" | tail -20 >&2
  exit 1
fi
