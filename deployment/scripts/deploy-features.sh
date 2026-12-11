#!/usr/bin/env bash
# Deploy only the Feature Engineering service to algot-core by signed ARM64 digest.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
TF_DIR="${TF_DIR:-$REPO_ROOT/infrastructure/terraform}"
DIGEST_FILE="${DIGEST_FILE:-$REPO_ROOT/deployment/manifests/arm64-digests.json}"
COSIGN_PUB="${COSIGN_PUB:-$REPO_ROOT/deployment/security/cosign.pub}"
WORK="$(mktemp -d)"
chmod 700 "$WORK"
trap 'rm -rf "$WORK"' EXIT

for tool in kubectl docker cosign oci terraform; do
  command -v "$tool" >/dev/null || { echo "FATAL: missing $tool" >&2; exit 1; }
done

IMAGE="$(python3 - "$DIGEST_FILE" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))["feature-engineering"])
PY
)"
[[ "$IMAGE" == *@sha256:* ]] || { echo "FATAL: feature image must use a digest" >&2; exit 1; }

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
DOCKER_CONFIG="$WORK" cosign verify --key "$COSIGN_PUB" "$IMAGE" >/dev/null
ARCH="$(DOCKER_CONFIG="$WORK" docker buildx imagetools inspect "$IMAGE" --format '{{.Image.Architecture}}')"
[[ "$ARCH" == arm64 ]] || { echo "FATAL: feature image is $ARCH, not arm64" >&2; exit 1; }

kubectl apply -f "$REPO_ROOT/kubernetes/features/namespace.yaml"
kubectl apply -f "$REPO_ROOT/kubernetes/features/resource-quota.yaml"
bash "$SCRIPT_DIR/vault-secrets.sh" feature-key
# OCI Vault can take a few seconds to expose a newly created secret bundle.
for attempt in 1 2 3 4 5; do
  if bash "$SCRIPT_DIR/vault-secrets.sh" sync-features; then
    break
  fi
  if [[ "$attempt" == 5 ]]; then
    echo "FATAL: feature secret sync failed after five attempts" >&2
    exit 1
  fi
  sleep 3
done
kubectl apply -f "$REPO_ROOT/kubernetes/networking/network-policies.yaml"
kubectl apply -f "$REPO_ROOT/kubernetes/features/default-deny.yaml"
kubectl apply -f "$REPO_ROOT/kubernetes/features/network-policy.yaml"
kubectl apply -f "$REPO_ROOT/kubernetes/features/service.yaml"
sed "s|__FEATURES_IMAGE__|$IMAGE|g" "$REPO_ROOT/kubernetes/features/deployment.yaml" > "$WORK/deployment.yaml"
kubectl apply -f "$WORK/deployment.yaml"
kubectl -n algot-core rollout status deployment/algot-feature-engineering --timeout=600s
echo "Deployed algot-feature-engineering: $IMAGE"
