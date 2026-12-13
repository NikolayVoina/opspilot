#!/bin/bash
# Installs one version of OpsPilot on the server and proves that it answers.
# If the new version does not become healthy, the server goes back to the one before.
#
# Two ways, chosen by what is on the server:
#   Helm     this script runs `helm upgrade` itself.
#   GitOps   Argo CD is installed (infra/cluster, gitops = true). Then Argo CD does the installing,
#            from the digest that the deploy workflow committed to Git; this script only waits
#            for it and tests the result. Going back is a revert of that commit, done by the workflow.
#
# GitHub runs this through SSM (infra/cluster, the document opspilot-deploy), and CI runs the
# same file against a throwaway cluster (tests/deploy/test_rollback.sh).
#
# What it reads from the environment:
#   IMAGE          the image by digest: registry/opspilot@sha256:...
#   CHART          the Helm chart by digest: oci://registry/charts/opspilot@sha256:...
#   RELEASE        the Helm release name, opspilot by default
#   NAMESPACE      opspilot by default
#   WAIT_SECONDS   how long to wait for the new pods, 900 by default
#   SMOKE_URL      where the api listens, http://localhost:30800 by default
#   SMOKE_ASK      1 asks one real question through the model (the default), 0 only checks /readyz
# Arguments, if any, go to `helm upgrade` as they are. Only the test uses them.
set -euo pipefail

: "${IMAGE:?}" "${CHART:?}"
RELEASE=${RELEASE:-opspilot}
NAMESPACE=${NAMESPACE:-opspilot}
WAIT_SECONDS=${WAIT_SECONDS:-900}
SMOKE_URL=${SMOKE_URL:-http://localhost:30800}
SMOKE_ASK=${SMOKE_ASK:-1}

# The revision that works now. Empty on the very first install.
previous=$(helm history "$RELEASE" --namespace "$NAMESPACE" --max 1 --output json 2>/dev/null |
  grep -o '"revision":[0-9]*' | grep -o '[0-9]*' || true)

smoke() {
  # The pods are ready, but can a user get an answer? Ask the way a user would.
  curl --silent --show-error --fail --retry 10 --retry-delay 3 --retry-all-errors --max-time 10 \
    "$SMOKE_URL/readyz" > /dev/null || { echo "smoke test: /readyz says a part is down"; return 1; }
  [ "$SMOKE_ASK" = 1 ] || return 0
  # One question goes the whole way: api, Weaviate, LiteLLM, the model. It costs a fraction of a cent.
  # The api wants a client's key. The chart keeps the demo client's key in the Secret api-keys.
  key=$(kubectl get secret api-keys --namespace "$NAMESPACE" --output 'jsonpath={.data.demo}' | base64 --decode) ||
    { echo "smoke test: cannot read the demo API key"; return 1; }
  answer=$(curl --silent --show-error --fail --retry 2 --retry-delay 5 --max-time 90 \
    --header 'content-type: application/json' --header "x-api-key: $key" \
    --data '{"question":"Pod is in CrashLoopBackOff, what do I check first?"}' \
    "$SMOKE_URL/v1/ask") || { echo "smoke test: /v1/ask failed"; return 1; }
  case "$answer" in
    *'"sources":[{'*) ;;
    *) echo "smoke test: /v1/ask answered without a runbook: $answer"; return 1 ;;
  esac
}

# Helm and Argo CD are content once the new pods are ready, but for a few seconds an old pod can still be
# shutting down and answering. Wait until it is gone, or the smoke test may talk to the old version.
old_pods_gone() {
  local wanted pods
  for _ in $(seq 60); do
    wanted=$(kubectl get deployment api --namespace "$NAMESPACE" --output 'jsonpath={.spec.replicas}')
    pods=$(kubectl get pods --namespace "$NAMESPACE" --selector app=api --no-headers 2>/dev/null | wc -l)
    [ "$pods" -le "$wanted" ] && return 0
    sleep 2
  done
  echo "old api pods are still shutting down after 2 minutes"; return 1
}

application() {  # application JSONPATH: one field of the Argo CD application, empty if there is none
  kubectl get applications.argoproj.io "$RELEASE" --namespace argocd --output "jsonpath=$1" 2>/dev/null || true
}

if [ -n "$(application '{.metadata.name}')" ]; then
  echo "Argo CD deploys on this server. Waiting until it runs $IMAGE"
  # Do not wait for the next poll of GitHub: look now.
  kubectl annotate applications.argoproj.io "$RELEASE" --namespace argocd argocd.argoproj.io/refresh=normal --overwrite > /dev/null
  waited=0
  while :; do
    running=$(kubectl get deployment api --namespace "$NAMESPACE" \
      --output 'jsonpath={.spec.template.spec.containers[0].image}' 2>/dev/null || true)
    state="$(application '{.status.sync.status}') $(application '{.status.health.status}')"
    [ "$running" = "$IMAGE" ] && [ "$state" = "Synced Healthy" ] && break
    if [ "$waited" -ge "$WAIT_SECONDS" ]; then
      echo "DEPLOY FAILED: after $WAIT_SECONDS seconds Argo CD is '$state' and the api runs '$running'."
      application '{.status.operationState.message}'; echo
      application '{.status.conditions[*].message}'; echo
      kubectl get pods --namespace "$NAMESPACE" || true
      exit 1
    fi
    sleep 10; waited=$((waited + 10))
  done
  if ! { old_pods_gone && smoke; }; then
    echo "DEPLOY FAILED: the smoke test did not pass. The workflow now reverts the commit, and Argo CD goes back."
    exit 1
  fi
  echo "DEPLOY OK: $IMAGE is running and answers. Argo CD is $state."
  kubectl get pods --namespace "$NAMESPACE"
  exit 0
fi

# Are OpsPilot's own pods ready? Only this namespace is asked. The chart also installs demo
# services in another namespace that are broken on purpose and never become ready, which is why
# Helm's own --rollback-on-failure (--atomic in Helm 3) cannot be used: it waits for everything
# in the release, would give up every time, and would roll back a healthy version.
ready() {
  local workload left
  for workload in $(kubectl get deployments,statefulsets --namespace "$NAMESPACE" --output name); do
    left=$((WAIT_SECONDS - SECONDS))
    [ "$left" -gt 0 ] || left=1
    kubectl rollout status "$workload" --namespace "$NAMESPACE" --timeout "${left}s" || return 1
  done
}

go_back() {  # go_back "why"
  echo "DEPLOY FAILED: $1"
  kubectl get pods --namespace "$NAMESPACE" || true
  kubectl get events --namespace "$NAMESPACE" --sort-by=.lastTimestamp 2>/dev/null | tail -20 || true
  if [ -n "$previous" ]; then
    echo "Going back to revision $previous."
    helm rollback "$RELEASE" "$previous" --namespace "$NAMESPACE" --wait=hookOnly --timeout "${WAIT_SECONDS}s"
    SECONDS=0
    ready || echo "The previous version is not ready either. Look at the pods above."
  else
    echo "There is no earlier version to go back to. The failed one is left in place, to be looked at."
  fi
  exit 1
}

echo "Installing $IMAGE"
SECONDS=0
# Three steps instead of one `helm upgrade --wait`, to wait for our own namespace only:
# apply the change, wait for the pods, then let Helm run the chart's jobs (keys for LiteLLM,
# loading the runbooks), which need those pods. Helm waits for the jobs itself.
install() {  # install EXTRA_HELM_ARGUMENTS...
  helm upgrade --install "$RELEASE" "$CHART" --namespace "$NAMESPACE" --create-namespace \
    --set "image=$IMAGE" --wait=hookOnly --timeout "${WAIT_SECONDS}s" --history-max 10 "$@"
}
# The role External Secrets assumes. Terraform writes it; it is not in the chart, because the
# api pod can read instance user-data and must not learn this id.
secrets=()
if [ -f /etc/opspilot/external-secrets.yaml ]; then
  secrets=(-f /etc/opspilot/external-secrets.yaml)
fi
install --no-hooks "${secrets[@]}" "$@" || go_back "Helm could not apply the new version."
ready || go_back "the new version did not become ready in $WAIT_SECONDS seconds."
install "${secrets[@]}" "$@" || go_back "a job of the chart failed."
{ old_pods_gone && smoke; } || go_back "the smoke test did not pass."

echo "DEPLOY OK: $IMAGE is running and answers."
helm history "$RELEASE" --namespace "$NAMESPACE" --max 3
kubectl get pods --namespace "$NAMESPACE"
