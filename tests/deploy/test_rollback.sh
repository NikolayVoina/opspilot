#!/bin/bash
# Proves on a real Kubernetes that deploy/server/deploy.sh keeps the old version when a new one is bad.
# Needs a cluster made from tests/deploy/kind.yaml, plus helm, kubectl and curl.
set -uo pipefail
cd "$(dirname "$0")/../.." || exit 1

good=busybox:1.37.0@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec
export CHART=tests/deploy/chart NAMESPACE=deploy-test RELEASE=stub WAIT_SECONDS=60 SMOKE_ASK=0
failed=0

check() {  # check "what we expect" command...
  local name=$1; shift
  if "$@"; then echo "ok: $name"; else echo "NOT OK: $name"; failed=1; fi
}
running_image() { kubectl get deployment api -n "$NAMESPACE" -o jsonpath='{.spec.template.spec.containers[0].image}'; }
# With retries: after a change the Service needs a moment to point at the new pod.
serves() { curl -sf --max-time 5 --retry 10 --retry-delay 2 --retry-all-errors http://localhost:30800/readyz > /dev/null; }

echo "--- 1. A good version installs"
IMAGE=$good deploy/server/deploy.sh
check "the first deploy succeeds" [ $? = 0 ]
check "the api answers" serves

echo "--- 2. A version whose pods never start is refused, and the old one stays"
IMAGE=busybox:this-tag-does-not-exist deploy/server/deploy.sh
check "the deploy reports failure" [ $? != 0 ]
check "the old image is still the one running" [ "$(running_image)" = "$good" ]
check "the api still answers" serves

echo "--- 3. A version that starts but fails the smoke test is rolled back"
IMAGE=$good deploy/server/deploy.sh --set serves=broken
check "the deploy reports failure" [ $? != 0 ]
kubectl rollout status deployment/api -n "$NAMESPACE" --timeout=60s > /dev/null
check "the api answers again after the rollback" serves

echo "--- 4. A good version still installs afterwards"
IMAGE=$good deploy/server/deploy.sh
check "the deploy succeeds" [ $? = 0 ]

helm history "$RELEASE" -n "$NAMESPACE"
exit $failed
