#!/bin/bash
# Proves on a real Kubernetes that Argo CD can do what deploy/argocd/ says:
#   1. render and apply the OpsPilot chart straight from this repository at one commit;
#   2. put back what somebody deletes or changes by hand (self-heal).
# The pods of OpsPilot cannot become healthy here, since there is no AWS behind them, so the
# second part uses the small stand-in chart from tests/deploy/.
# Needs: a cluster, helm, kubectl, and REPO_URL, REVISION, GH_TOKEN (a token that can read the repository).
set -euo pipefail
cd "$(dirname "$0")/../.."
: "${REPO_URL:?}" "${REVISION:?}" "${GH_TOKEN:?}"

version_of() { grep -A3 "variable \"$1\"" infra/cluster/main.tf | grep default | cut -d'"' -f2; }
app() { kubectl get applications.argoproj.io "$1" -n argocd -o "jsonpath=$2"; }
wait_for() {  # wait_for SECONDS "what" command...
  local seconds=$1 what=$2; shift 2
  for _ in $(seq $((seconds / 5))); do
    if "$@" > /dev/null 2>&1; then echo "ok: $what"; return 0; fi
    sleep 5
  done
  echo "NOT OK: $what"
  kubectl get applications.argoproj.io -n argocd || true
  for name in opspilot stub; do
    echo "--- status of the application $name"
    kubectl get applications.argoproj.io "$name" -n argocd \
      -o jsonpath='{.status.sync.status} {.status.health.status}{"\n"}{.status.operationState.message}{"\n"}{range .status.conditions[*]}{.type}: {.message}{"\n"}{end}{range .status.resources[*]}{.kind}/{.name}: {.status} {.health.status} {.health.message}{"\n"}{end}' || true
  done
  kubectl get pods,services -n stub || true
  kubectl get events -n stub --sort-by=.lastTimestamp | tail -15 || true
  exit 1
}

echo "--- The same operators and the same Argo CD as on the server"
helm upgrade --install cnpg cloudnative-pg --repo https://cloudnative-pg.github.io/charts \
  --version "$(version_of cnpg_chart_version)" --namespace cnpg-system --create-namespace --wait --timeout 5m
helm upgrade --install external-secrets external-secrets --repo https://charts.external-secrets.io \
  --version "$(version_of external_secrets_chart_version)" --namespace external-secrets --create-namespace --wait --timeout 5m
helm upgrade --install argocd argo-cd --repo https://argoproj.github.io/argo-helm \
  --version "$(version_of argocd_chart_version)" --namespace argocd --create-namespace \
  --values deploy/argocd/values.yaml --wait --timeout 5m

# On the server this secret comes from AWS Secrets Manager (deploy/argocd/repo-credentials.yaml).
kubectl create secret generic repo-opspilot -n argocd --from-literal=type=git --from-literal="url=$REPO_URL" \
  --from-literal=username=x-access-token --from-literal="password=$GH_TOKEN"
kubectl label secret repo-opspilot -n argocd argocd.argoproj.io/secret-type=repository

echo "--- 1. Argo CD renders the real chart from Git and applies it"
# What Terraform and the server's boot script fill in. The roles are made up: there is no AWS here.
role=arn:aws:iam::000000000000:role
api_service=$(kubectl get service kubernetes -n default -o jsonpath='{.spec.clusterIP}:{.spec.ports[0].port}')
api_node=$(kubectl get endpointslice kubernetes -n default -o jsonpath='{.endpoints[0].addresses[0]}:{.ports[0].port}')
sed -e "s|\${repo_url}|$REPO_URL|" -e "s|\${revision}|$REVISION|" -e "s|\${image_repository}|example/opspilot|" \
  -e "s|\${api_role}|$role/opspilot-api|" -e "s|\${litellm_role}|$role/opspilot-litellm|" \
  -e "s|\${external_secrets_role}|$role/opspilot-external-secrets|" \
  -e "s|@KUBE_API_SERVICE@|$api_service|" -e "s|@KUBE_API_NODE@|$api_node|" \
  deploy/argocd/application.yaml | kubectl apply -f -
# No version is promoted in Git at first, so give the digest here.
kubectl patch applications.argoproj.io opspilot -n argocd --type json -p '[{"op":"add","path":"/spec/source/helm/parameters/-",
  "value":{"name":"imageDigest","value":"sha256:0000000000000000000000000000000000000000000000000000000000000000"}}]'
synced() { [ "$(app "$1" '{.status.sync.status}')" = Synced ]; }
wait_for 300 "the OpsPilot chart is rendered from Git and applied" synced opspilot
wait_for 30 "the api got the image from the two halves" \
  kubectl get deployment api -n opspilot -o jsonpath='{.spec.template.spec.containers[0].image}{"\n"}'
kubectl get deployment api -n opspilot -o jsonpath='{.spec.template.spec.containers[0].image}{"\n"}' | grep -q '^example/opspilot@sha256:0000'
kubectl get configmap litellm -n opspilot -o jsonpath='{.data.config\.yaml}' | grep -q model_list
echo "ok: the LiteLLM config came from /litellm/config.yaml"
# The two values only the boot script knows reached the chart: the mcp pod may reach the API at
# exactly those addresses, and the api pod carries its role.
cidrs=$(kubectl get networkpolicy mcp -n opspilot -o jsonpath='{range .spec.egress[*].to[*]}{.ipBlock.cidr}{" "}{end}')
for want in "${api_service%:*}/32" "${api_node%:*}/32"; do
  case " $cidrs " in *" $want "*) ;; *) echo "NOT OK: the mcp policy has [$cidrs], not $want"; exit 1 ;; esac
done
kubectl get serviceaccount api -n opspilot -o jsonpath='{.metadata.annotations.eks\.amazonaws\.com/role-arn}' | grep -q 'role/opspilot-api$'
echo "ok: the API addresses and the roles came from the Application"

echo "--- 2. Argo CD puts back what is changed by hand"
good=busybox:1.37.0@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec
kubectl apply -f - <<MANIFEST
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata: { name: stub, namespace: argocd }
spec:
  project: default
  source:
    repoURL: $REPO_URL
    targetRevision: $REVISION
    path: tests/deploy/chart
    helm:
      parameters:
        - { name: image, value: "$good" }
        - { name: nodePort, value: "30801" }  # 30800 is taken by the real api above
  destination: { server: https://kubernetes.default.svc, namespace: stub }
  syncPolicy:
    automated: { prune: true, selfHeal: true }
    syncOptions: [CreateNamespace=true]
MANIFEST
healthy() { [ "$(app stub '{.status.sync.status} {.status.health.status}')" = "Synced Healthy" ]; }
wait_for 180 "the stand-in is installed and healthy" healthy

kubectl delete service api -n stub
wait_for 120 "a deleted Service comes back" kubectl get service api -n stub

kubectl set image deployment/api -n stub api=busybox:1.36
image_is_back() { [ "$(kubectl get deployment api -n stub -o jsonpath='{.spec.template.spec.containers[0].image}')" = "$good" ]; }
wait_for 120 "an image changed by hand is changed back" image_is_back
