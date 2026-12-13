#!/bin/bash
# Puts the External Secrets role onto the server. Run by Terraform, not by a person.
# The id is not written into user-data, which the api pod can read from the metadata address.
set -euo pipefail

: "${INSTANCE_ID:?}" "${ROLE_ARN:?}" "${EXTERNAL_ID:?}"

remote=$(cat <<EOF
install -d -m 755 /etc/opspilot
umask 077
cat > /etc/opspilot/external-secrets.yaml <<'END'
externalSecrets:
  roleArn: "${ROLE_ARN}"
  externalId: "${EXTERNAL_ID}"
END
EOF
)

params=$(mktemp)
trap 'rm -f "$params"' EXIT
PARAMS="$params" REMOTE="$remote" python3 -c 'import json, os; json.dump({"commands": [os.environ["REMOTE"]]}, open(os.environ["PARAMS"], "w"))'

id=
for _ in $(seq 36); do
  if id=$(aws ssm send-command \
    --instance-ids "$INSTANCE_ID" \
    --document-name AWS-RunShellScript \
    --comment "opspilot external secrets role" \
    --parameters "file://$params" \
    --query Command.CommandId --output text); then
    break
  fi
  id=
  sleep 10
done
[ -n "$id" ] || { echo "the server did not accept the command"; exit 1; }

for _ in $(seq 30); do
  status=$(aws ssm get-command-invocation --command-id "$id" --instance-id "$INSTANCE_ID" \
    --query Status --output text 2>/dev/null || echo Pending)
  case "$status" in
    Success) exit 0 ;;
    Failed|Cancelled|TimedOut)
      echo "writing the external secrets values failed: $status"
      exit 1
      ;;
  esac
  sleep 5
done
echo "timed out waiting for the external secrets values"
exit 1
