#!/bin/bash
# Copies the cluster's OIDC discovery document and public keys from the server to the S3 bucket
# that AWS STS reads them from (infra/cluster/main.tf, "What each pod may do in AWS").
# Run by Terraform with the credentials of whoever applies it, not by a person. The server has no
# right to write there, so a pod that reached the node's role cannot replace the keys.
set -euo pipefail

: "${INSTANCE_ID:?}" "${BUCKET:?}" "${ISSUER:?}"

# Waits for k3s, checks that it signs tokens as $ISSUER, and prints the two files, one per line.
remote=$(cat <<EOF_REMOTE
set -e
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
for _ in \$(seq 90); do k3s kubectl get --raw /openid/v1/jwks > /dev/null 2>&1 && break; sleep 10; done
k3s kubectl get --raw /.well-known/openid-configuration | tr -d '\n'
echo
k3s kubectl get --raw /openid/v1/jwks | tr -d '\n'
EOF_REMOTE
)

params=$(mktemp)
out=$(mktemp)
trap 'rm -f "$params" "$out" "$out".*' EXIT
PARAMS="$params" REMOTE="$remote" python3 -c 'import json, os; json.dump({"commands": [os.environ["REMOTE"]], "executionTimeout": ["1200"]}, open(os.environ["PARAMS"], "w"))'

id=
for _ in $(seq 36); do
  if id=$(aws ssm send-command \
    --instance-ids "$INSTANCE_ID" \
    --document-name AWS-RunShellScript \
    --comment "opspilot: read the cluster's public keys" \
    --parameters "file://$params" \
    --query Command.CommandId --output text); then
    break
  fi
  id=
  sleep 10
done
[ -n "$id" ] || { echo "the server did not accept the command"; exit 1; }

status=Pending
for _ in $(seq 150); do
  status=$(aws ssm get-command-invocation --command-id "$id" --instance-id "$INSTANCE_ID" \
    --query Status --output text 2>/dev/null || echo Pending)
  case "$status" in
    Success) break ;;
    Failed|Cancelled|TimedOut) echo "reading the keys on the server failed: $status"; exit 1 ;;
  esac
  sleep 10
done
[ "$status" = Success ] || { echo "timed out waiting for the server's keys"; exit 1; }

aws ssm get-command-invocation --command-id "$id" --instance-id "$INSTANCE_ID" \
  --query StandardOutputContent --output text > "$out"
sed -n 1p "$out" > "$out.discovery"
sed -n 2p "$out" > "$out.jwks"

# A token signed under another issuer would be refused by STS; better to stop here and say why.
ISSUER="$ISSUER" python3 - "$out.discovery" "$out.jwks" <<'EOF_CHECK'
import json, os, sys
discovery, jwks = (json.load(open(path)) for path in sys.argv[1:])
issuer = os.environ["ISSUER"]
assert discovery["issuer"] == issuer, f"k3s signs as {discovery['issuer']}, not {issuer}"
assert discovery["jwks_uri"] == f"{issuer}/openid/v1/jwks", discovery["jwks_uri"]
assert jwks["keys"], "the key set is empty"
EOF_CHECK

aws s3api put-object --bucket "$BUCKET" --key .well-known/openid-configuration \
  --body "$out.discovery" --content-type application/json > /dev/null
aws s3api put-object --bucket "$BUCKET" --key openid/v1/jwks \
  --body "$out.jwks" --content-type application/json > /dev/null
echo "published the cluster's public keys to $ISSUER"
