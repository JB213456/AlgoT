#!/usr/bin/env bash
# Deploy Risk Management, Execution Engine, Portfolio Manager, Signal
# Aggregator and the Reconciler to algot-core by signed ARM64 digest.
# Mirrors deploy-features.sh's verify-then-apply shape; run after:
#   vault-secrets.sh core-keys   (once)
#   vault-secrets.sh sync-core   (creates the five role-key Secrets)
#   a reviewed policy applied as the algot-risk-policy ConfigMap (operator
#   step -- this script does not touch it, since changing Risk Management's
#   policy is a decision, not a deploy mechanic)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
K8S_DIR="$REPO_ROOT/kubernetes"
TF_DIR="${TF_DIR:-$REPO_ROOT/infrastructure/terraform}"
DIGEST_FILE="${DIGEST_FILE:-$REPO_ROOT/deployment/manifests/arm64-digests.json}"
COSIGN_PUB="${COSIGN_PUB:-$REPO_ROOT/deployment/security/cosign.pub}"
NS=algot-core
WORK="$(mktemp -d)"
chmod 700 "$WORK"
trap 'rm -rf "$WORK"' EXIT

for tool in kubectl docker cosign oci terraform; do
  command -v "$tool" >/dev/null || { echo "FATAL: missing $tool" >&2; exit 1; }
done

[[ -f "$DIGEST_FILE" ]] || { echo "FATAL: no digest file at $DIGEST_FILE. Run build-arm64-images.sh first." >&2; exit 1; }

RISK_IMAGE="$(python3 -c "import json;print(json.load(open('$DIGEST_FILE'))['risk-management'])")"
EXECUTION_IMAGE="$(python3 -c "import json;print(json.load(open('$DIGEST_FILE'))['execution-engine'])")"
PORTFOLIO_IMAGE="$(python3 -c "import json;print(json.load(open('$DIGEST_FILE'))['portfolio-manager'])")"
AGGREGATOR_IMAGE="$(python3 -c "import json;print(json.load(open('$DIGEST_FILE'))['signal-aggregator'])")"
RECONCILER_IMAGE="$(python3 -c "import json;print(json.load(open('$DIGEST_FILE'))['reconciler'])")"
for img in "$RISK_IMAGE" "$EXECUTION_IMAGE" "$PORTFOLIO_IMAGE" "$AGGREGATOR_IMAGE" "$RECONCILER_IMAGE"; do
  [[ "$img" == *@sha256:* ]] || { echo "FATAL: $img must use a digest" >&2; exit 1; }
done

VAULT_ID="$(terraform -chdir="$TF_DIR" output -raw vault_id)"
REGISTRY="$(terraform -chdir="$TF_DIR" output -raw registry_endpoint)"
OCIR_NS="$(terraform -chdir="$TF_DIR" output -raw registry_namespace)"
TOKEN="$(oci secrets secret-bundle get-secret-bundle-by-name \
  --secret-name algot-ocir-auth-token --vault-id "$VAULT_ID" \
  --query 'data."secret-bundle-content".content' --raw-output | base64 -d)"
[[ -n "$TOKEN" ]] || { echo "FATAL: missing OCIR token" >&2; exit 1; }
if [[ -n "${OCIR_USERNAME:-}" ]]; then
  USER_NAME="$OCIR_USERNAME"
else
  USER_OCID="${OCI_CLI_USER:-$(awk -F= '/^user[[:space:]]*=/{gsub(/[[:space:]]/,"",$2); print $2; exit}' "${OCI_CLI_CONFIG_FILE:-$HOME/.oci/config}")}"
  USER_NAME="$(oci iam user get --user-id "$USER_OCID" --query 'data.name' --raw-output)"
fi
printf '%s' "$TOKEN" | DOCKER_CONFIG="$WORK" docker login "$REGISTRY" \
  -u "${OCIR_NS}/${USER_NAME}" --password-stdin >/dev/null
unset TOKEN

for img in "$RISK_IMAGE" "$EXECUTION_IMAGE" "$PORTFOLIO_IMAGE" "$AGGREGATOR_IMAGE" "$RECONCILER_IMAGE"; do
  echo "==> Verifying $img"
  DOCKER_CONFIG="$WORK" cosign verify --key "$COSIGN_PUB" "$img" >/dev/null
  ARCH="$(DOCKER_CONFIG="$WORK" docker buildx imagetools inspect "$img" --format '{{.Image.Architecture}}')"
  [[ "$ARCH" == arm64 ]] || { echo "FATAL: $img is $ARCH, not arm64" >&2; exit 1; }
done

kubectl apply -f "$K8S_DIR/features/resource-quota.yaml"
kubectl apply -f "$K8S_DIR/networking/network-policies.yaml"

kubectl apply -f "$K8S_DIR/risk/default-deny.yaml"
kubectl apply -f "$K8S_DIR/risk/networkpolicy.yaml"
kubectl apply -f "$K8S_DIR/risk/pvc.yaml"
kubectl apply -f "$K8S_DIR/risk/service.yaml"
sed "s|__RISK_IMAGE__|$RISK_IMAGE|g" "$K8S_DIR/risk/deployment.yaml" > "$WORK/risk-deployment.yaml"
kubectl apply -f "$WORK/risk-deployment.yaml"
kubectl -n "$NS" rollout status deployment/algot-risk-management --timeout=300s

kubectl apply -f "$K8S_DIR/execution/default-deny.yaml"
kubectl apply -f "$K8S_DIR/execution/networkpolicy.yaml"
kubectl apply -f "$K8S_DIR/execution/pvc.yaml"
kubectl apply -f "$K8S_DIR/execution/service.yaml"
sed "s|__EXECUTION_IMAGE__|$EXECUTION_IMAGE|g" "$K8S_DIR/execution/deployment.yaml" > "$WORK/execution-deployment.yaml"
kubectl apply -f "$WORK/execution-deployment.yaml"
kubectl -n "$NS" rollout status deployment/algot-execution-engine --timeout=300s

kubectl apply -f "$K8S_DIR/portfolio/default-deny.yaml"
kubectl apply -f "$K8S_DIR/portfolio/networkpolicy.yaml"
kubectl apply -f "$K8S_DIR/portfolio/scheduler-networkpolicy.yaml"
kubectl apply -f "$K8S_DIR/portfolio/pvc.yaml"
kubectl apply -f "$K8S_DIR/portfolio/service.yaml"
sed "s|__PORTFOLIO_IMAGE__|$PORTFOLIO_IMAGE|g" "$K8S_DIR/portfolio/deployment.yaml" > "$WORK/portfolio-deployment.yaml"
kubectl apply -f "$WORK/portfolio-deployment.yaml"
sed "s|__PORTFOLIO_IMAGE__|$PORTFOLIO_IMAGE|g" "$K8S_DIR/portfolio/cronjob.yaml" > "$WORK/portfolio-cronjob.yaml"
kubectl apply -f "$WORK/portfolio-cronjob.yaml"
kubectl -n "$NS" rollout status deployment/algot-portfolio-manager --timeout=300s

kubectl apply -f "$K8S_DIR/aggregator/default-deny.yaml"
kubectl apply -f "$K8S_DIR/aggregator/network-policy.yaml"
kubectl apply -f "$K8S_DIR/aggregator/pvc.yaml"
kubectl apply -f "$K8S_DIR/aggregator/service.yaml"
sed "s|__AGGREGATOR_IMAGE__|$AGGREGATOR_IMAGE|g" "$K8S_DIR/aggregator/deployment.yaml" > "$WORK/aggregator-deployment.yaml"
kubectl apply -f "$WORK/aggregator-deployment.yaml"
kubectl -n "$NS" rollout status deployment/algot-signal-aggregator --timeout=300s

# Deployed last: it is the one component the other four depend on actually
# receiving real state from (see Core/Reconciler/README.md), so there is no
# point bringing it up before they can be reached.
kubectl apply -f "$K8S_DIR/reconciler/default-deny.yaml"
kubectl apply -f "$K8S_DIR/reconciler/networkpolicy.yaml"
kubectl apply -f "$K8S_DIR/reconciler/service.yaml"
sed "s|__RECONCILER_IMAGE__|$RECONCILER_IMAGE|g" "$K8S_DIR/reconciler/deployment.yaml" > "$WORK/reconciler-deployment.yaml"
kubectl apply -f "$WORK/reconciler-deployment.yaml"
kubectl -n "$NS" rollout status deployment/algot-reconciler --timeout=300s

echo
echo "Deployed:"
echo "  risk-management:    $RISK_IMAGE"
echo "  execution-engine:   $EXECUTION_IMAGE"
echo "  portfolio-manager:  $PORTFOLIO_IMAGE"
echo "  signal-aggregator:  $AGGREGATOR_IMAGE"
echo "  reconciler:         $RECONCILER_IMAGE"
