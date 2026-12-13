"""Each pod that calls AWS has a role of its own (infra/cluster/main.tf, "What each pod may do in
AWS"). The role trusts one ServiceAccount by name, and the chart, Argo CD and the server's boot
script each spell those names again. A typo in any of them shows up only on the server, as
AccessDenied, so these tests tie the spellings together."""

import re
from pathlib import Path

import yaml

MAIN = Path("infra/cluster/main.tf").read_text(encoding="utf-8")
CHART = Path("deploy/helm/opspilot")


def block(start: str) -> str:
    """The Terraform block that begins with `start`, up to its closing brace at column 0."""
    begin = MAIN.index(start)
    return MAIN[begin : MAIN.index("\n}\n", begin)]


def pod_roles() -> dict[str, list[str]]:
    found = re.search(r"\n  pod_roles = \{\n(.*?)\n  \}", MAIN, re.S)
    assert found, "pod_roles not found in infra/cluster/main.tf"
    return {
        name: re.findall(r'"([^"]+)"', accounts)
        for name, accounts in re.findall(r"^\s*([\w-]+)\s*=\s*\[(.*?)\]", found.group(1), re.M)
    }


def camel(name: str) -> str:
    first, *rest = name.split("-")
    return first + "".join(part.title() for part in rest)


def service_accounts(text: str) -> set[tuple[str, str]]:
    """(namespace, name) of each ServiceAccount in a manifest or chart template."""
    found = set()
    for part in text.split("---"):
        if re.search(r"^kind: ServiceAccount$", part, re.M):
            name = re.search(r"^  name: ([\w-]+)$", part, re.M)
            namespace = re.search(r"^  namespace: ([\w-]+)$", part, re.M)
            assert name, part
            found.add((namespace.group(1) if namespace else "opspilot", name.group(1)))
    return found


def test_every_trusted_service_account_exists():
    chart = service_accounts((CHART / "templates/identities.yaml").read_text(encoding="utf-8"))
    argocd = service_accounts(
        Path("deploy/argocd/repo-credentials.yaml").read_text(encoding="utf-8")
    )
    roles = pod_roles()
    assert set(roles) == {"api", "litellm", "external-secrets"}
    for role, accounts in roles.items():
        for account in accounts:
            namespace, name = account.split("/")
            assert (namespace, name) in chart | argocd, (
                f"{role} trusts {account}, which nobody makes"
            )


def test_each_place_names_the_same_roles():
    roles = {camel(name) for name in pod_roles()}
    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    assert set(values["awsRoles"]) == roles
    argo = yaml.safe_load(Path("deploy/argocd/application.yaml").read_text(encoding="utf-8"))
    assert set(argo["spec"]["source"]["helm"]["valuesObject"]["awsRoles"]) == roles
    # The boot script writes /etc/opspilot/aws.yaml for deploy.sh, key by key.
    boot = Path("infra/cluster/user_data.sh.tftpl").read_text(encoding="utf-8")
    written = dict(re.findall(r'^  (\w+): "\$\{pod_roles\["([\w-]+)"\]\}"$', boot, re.M))
    assert {key: camel(role) for key, role in written.items()} == {r: r for r in roles}
    # The role names that the server is told are the names Terraform gives the roles.
    assert 'name                 = "opspilot-${each.key}"' in block('resource "aws_iam_role" "pod"')
    assert ':role/opspilot-${name}"' in MAIN


def test_the_cluster_signs_tokens_as_the_issuer_aws_trusts():
    boot = Path("infra/cluster/user_data.sh.tftpl").read_text(encoding="utf-8")
    assert "--kube-apiserver-arg=service-account-issuer=${oidc_issuer}" in boot
    assert "--kube-apiserver-arg=service-account-jwks-uri=${oidc_issuer}/openid/v1/jwks" in boot
    assert "oidc_issuer               = local.oidc_issuer" in MAIN
    assert "url            = local.oidc_issuer" in block(
        'resource "aws_iam_openid_connect_provider" "cluster"'
    )
    # The chart asks for tokens with the audience the roles accept.
    helpers = (CHART / "templates/_helpers.tpl").read_text(encoding="utf-8")
    assert "audience: sts.amazonaws.com" in helpers
    assert '"sts.amazonaws.com"' in block('data "aws_iam_policy_document" "pod_trust"')


def test_the_node_role_holds_nothing_an_application_needs():
    """A pod outside our namespace that reaches the metadata address gets the node's role."""
    server = block('data "aws_iam_policy_document" "server"')
    actions = set(re.findall(r'"((?:\w+):[\w*]+)"', server))
    assert actions == {
        "ecr:GetAuthorizationToken",
        "ecr:BatchGetImage",
        "ecr:GetDownloadUrlForLayer",
    }
    # Only External Secrets' role may read the application secret.
    reads = [m.start() for m in re.finditer(r"secretsmanager:GetSecretValue", MAIN)]
    allowed = block('data "aws_iam_policy_document" "external_secrets"')
    start = MAIN.index(allowed)
    assert reads and all(start <= at < start + len(allowed) for at in reads)


def test_no_pod_of_ours_may_reach_the_metadata_address():
    text = (CHART / "templates/network.yaml").read_text(encoding="utf-8")
    assert "169.254.169.254" not in text
    for line in text.splitlines():
        if "0.0.0.0/0" in line:
            # The rule may be on this line or the next ones of the same ipBlock.
            at = text.index(line)
            assert "169.254.0.0/16" in text[at : at + 200], line
