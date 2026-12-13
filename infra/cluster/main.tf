# The server and its network. This is what costs money by the hour, and what
# `terraform destroy` removes at the end of a session.

variable "instance_type" {
  description = "m7i-flex.large is the 8 GB type that the AWS Free plan allows"
  type        = string
  default     = "m7i-flex.large"
}

variable "spot" {
  description = "Use a cheaper spot server that AWS may take back at any moment"
  type        = bool
  default     = false
}

variable "k3s_version" {
  description = "Kubernetes"
  type        = string
  default     = "v1.37.3+k3s1"
}

variable "helm_version" {
  description = "Helm on the server"
  type        = string
  default     = "v4.3.3"
}

variable "cnpg_chart_version" {
  description = "PostgreSQL operator"
  type        = string
  default     = "0.30.0"
}

variable "policy_controller_chart_version" {
  description = "Sigstore policy-controller, which checks image signatures when a pod is created"
  type        = string
  default     = "0.10.8"
}

variable "kserve" {
  description = "Install KServe and KEDA (with cert-manager, which KServe needs), to serve our own model as an InferenceService that scales on its queue. Off: the model, when switched on, is a plain Deployment."
  type        = bool
  default     = false
}

variable "kserve_versions" {
  description = "cert-manager, KEDA and KServe, used only when `kserve` is on"
  type        = object({ cert_manager = string, keda = string, kserve = string })
  default     = { cert_manager = "v1.21.3", keda = "2.21.1", kserve = "v0.21.0" }
}

variable "external_secrets_chart_version" {
  description = "Operator that copies the secret from AWS into Kubernetes"
  type        = string
  default     = "2.15.0"
}

variable "gitops" {
  description = "Install Argo CD, which then keeps the cluster equal to the repository. Off: the deploy workflow runs Helm itself"
  type        = bool
  default     = false
}

variable "gitops_repo_url" {
  description = "The repository Argo CD watches"
  type        = string
  default     = "https://github.com/NikolayVoina/opspilot.git"
}

variable "gitops_revision" {
  description = "The branch Argo CD follows"
  type        = string
  default     = "main"
}

variable "argocd_chart_version" {
  description = "Argo CD, as the Helm chart argo-cd"
  type        = string
  default     = "10.20.6"
}

variable "bedrock_inference_profile" {
  description = "The Bedrock model LiteLLM falls back to (alias fast-bedrock): an EU cross-Region inference profile, so requests stay in the EU. Must match litellm/config.yaml"
  type        = string
  default     = "eu.anthropic.claude-haiku-5-5"
}

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

data "aws_availability_zones" "available" {
  state = "available"
}

data "aws_ssm_parameter" "ami" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
}

data "aws_secretsmanager_secret" "app" {
  name = "opspilot/app"
}

data "aws_secretsmanager_secret" "litellm_salt" {
  name = "opspilot/litellm-salt"
}

locals {
  account  = data.aws_caller_identity.current.account_id
  region   = data.aws_region.current.region
  registry = "${local.account}.dkr.ecr.${local.region}.amazonaws.com"

  # eu.anthropic.claude-haiku-5-5 -> anthropic.claude-haiku-5-5
  bedrock_model       = replace(var.bedrock_inference_profile, "/^[a-z]+\\./", "")
  bedrock_profile_arn = "arn:aws:bedrock:${local.region}:${local.account}:inference-profile/${var.bedrock_inference_profile}"
}

# --- Network: one public subnet, nothing may connect in ----------------------

resource "aws_vpc" "this" {
  cidr_block           = "10.20.0.0/16"
  enable_dns_hostnames = true
  tags                 = { Name = "opspilot" }
}

resource "aws_internet_gateway" "this" {
  vpc_id = aws_vpc.this.id
}

# The server has a public address only to reach the internet without a NAT Gateway.
resource "aws_subnet" "public" {
  vpc_id                  = aws_vpc.this.id
  cidr_block              = "10.20.1.0/24"
  availability_zone       = data.aws_availability_zones.available.names[0]
  map_public_ip_on_launch = true
  tags                    = { Name = "opspilot-public" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.this.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.this.id
  }
}

resource "aws_route_table_association" "public" {
  subnet_id      = aws_subnet.public.id
  route_table_id = aws_route_table.public.id
}

resource "aws_security_group" "server" {
  name        = "opspilot-server"
  description = "No way in. Access goes through SSM Session Manager."
  vpc_id      = aws_vpc.this.id
}

resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.server.id
  description       = "Model APIs, image downloads and SSM"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

# --- What the server may do in AWS -------------------------------------------
# The node's own role: pull our images and be managed through SSM. Nothing an application needs.
# Pods that call AWS get roles of their own (below), so the node's role is worth little to a pod.

data "aws_iam_policy_document" "ec2_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "server" {
  statement {
    sid       = "EcrLogin"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid     = "PullImages"
    actions = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
    resources = [
      "arn:aws:ecr:${local.region}:${local.account}:repository/opspilot",
      "arn:aws:ecr:${local.region}:${local.account}:repository/charts/opspilot",
    ]
  }
}

resource "aws_iam_role" "server" {
  name               = "opspilot-server"
  assume_role_policy = data.aws_iam_policy_document.ec2_trust.json
}

resource "aws_iam_role_policy" "server" {
  name   = "opspilot"
  role   = aws_iam_role.server.id
  policy = data.aws_iam_policy_document.server.json
}

resource "aws_iam_role_policy_attachment" "ssm" {
  role       = aws_iam_role.server.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "server" {
  name = "opspilot-server"
  role = aws_iam_role.server.name
}

# --- What each pod may do in AWS (IRSA on k3s) ---------------------------------
# The way EKS gives a pod its own role, without EKS. Kubernetes signs a short-lived token for the
# pod's ServiceAccount with audience sts.amazonaws.com; AWS STS checks the signature against the
# cluster's public keys and returns keys for the one role that trusts that ServiceAccount. For that,
# the cluster's OIDC discovery document and key set must be public: an S3 bucket holds the two files
# (public keys only), and Terraform copies them there from the server (publish-oidc.sh).

resource "aws_s3_bucket" "oidc" {
  bucket        = "opspilot-oidc-${local.account}"
  force_destroy = true
}

# S3's own keys. A customer key (KMS) would lock out the anonymous reader these files are for.
#trivy:ignore:AVD-AWS-0132
#trivy:ignore:AWS-0132
resource "aws_s3_bucket_server_side_encryption_configuration" "oidc" {
  bucket = aws_s3_bucket.oidc.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# Public reads of the two files only, by bucket policy; ACLs stay off. Public on purpose: STS
# reads them without credentials, the way it reads EKS's or GitHub's.
#trivy:ignore:AVD-AWS-0087
#trivy:ignore:AWS-0087
#trivy:ignore:AVD-AWS-0093
#trivy:ignore:AWS-0093
resource "aws_s3_bucket_public_access_block" "oidc" {
  bucket                  = aws_s3_bucket.oidc.id
  block_public_acls       = true
  ignore_public_acls      = true
  block_public_policy     = false
  restrict_public_buckets = false
}

data "aws_iam_policy_document" "oidc_public" {
  statement {
    sid     = "TheClustersPublicKeys"
    actions = ["s3:GetObject"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    resources = [for key in local.oidc_files : "${aws_s3_bucket.oidc.arn}/${key}"]
  }
}

resource "aws_s3_bucket_policy" "oidc" {
  bucket     = aws_s3_bucket.oidc.id
  policy     = data.aws_iam_policy_document.oidc_public.json
  depends_on = [aws_s3_bucket_public_access_block.oidc]
}

# AWS checks the bucket's TLS certificate against its own list of trusted authorities, so no
# thumbprint. Created after the files are in place, so AWS finds them when it looks.
resource "aws_iam_openid_connect_provider" "cluster" {
  url            = local.oidc_issuer
  client_id_list = ["sts.amazonaws.com"]
  depends_on     = [terraform_data.oidc_published]
}

locals {
  oidc_host   = aws_s3_bucket.oidc.bucket_regional_domain_name
  oidc_issuer = "https://${aws_s3_bucket.oidc.bucket_regional_domain_name}"
  oidc_files  = [".well-known/openid-configuration", "openid/v1/jwks"]

  # Role name -> the ServiceAccounts (namespace/name) whose pods may take it. The chart makes
  # these ServiceAccounts; tests/test_pod_roles.py checks that the names match.
  pod_roles = {
    api              = ["opspilot/api"]
    litellm          = ["opspilot/litellm"]
    external-secrets = ["opspilot/external-secrets", "argocd/external-secrets"]
  }
  # Written as text, not read from the roles: the server must exist before AWS will accept the
  # identity provider (its files come from the server), and the roles trust that provider.
  pod_role_arns = { for name in keys(local.pod_roles) : name => "arn:aws:iam::${local.account}:role/opspilot-${name}" }
}

data "aws_iam_policy_document" "pod_trust" {
  for_each = local.pod_roles
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.cluster.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "${local.oidc_host}:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "${local.oidc_host}:sub"
      values   = [for account in each.value : "system:serviceaccount:${replace(account, "/", ":")}"]
    }
  }
}

resource "aws_iam_role" "pod" {
  for_each             = local.pod_roles
  name                 = "opspilot-${each.key}"
  assume_role_policy   = data.aws_iam_policy_document.pod_trust[each.key].json
  max_session_duration = 3600
}

# The api: writes and reads the incident archive. Nothing else.
data "aws_iam_policy_document" "api" {
  statement {
    sid       = "SaveIncidents"
    actions   = ["dynamodb:PutItem", "dynamodb:GetItem"]
    resources = ["arn:aws:dynamodb:${local.region}:${local.account}:table/opspilot-incidents"]
  }
  statement {
    sid     = "ListIncidents"
    actions = ["dynamodb:Query"]
    resources = [
      "arn:aws:dynamodb:${local.region}:${local.account}:table/opspilot-incidents/index/newest",
      "arn:aws:dynamodb:${local.region}:${local.account}:table/opspilot-incidents/index/for_client",
    ]
  }
}

# LiteLLM: Claude on Bedrock, the second provider (ADR-0016). Only this one model, and only
# through the EU inference profile: the profile ARN, plus the model in whichever EU Region the
# profile sends the request to, allowed only when the request came through that profile.
data "aws_iam_policy_document" "litellm" {
  statement {
    sid       = "InvokeClaudeThroughTheEuProfile"
    actions   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    resources = [local.bedrock_profile_arn]
  }
  statement {
    sid       = "InvokeClaudeInEuRegions"
    actions   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    resources = ["arn:aws:bedrock:eu-*::foundation-model/${local.bedrock_model}"]
    condition {
      test     = "StringEquals"
      variable = "bedrock:InferenceProfileArn"
      values   = [local.bedrock_profile_arn]
    }
  }
}

# External Secrets: the only role that may read opspilot/app, and the LiteLLM salt, because one
# SecretStore uses one identity for both.
data "aws_iam_policy_document" "external_secrets" {
  statement {
    sid       = "ReadOurSecret"
    actions   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
    resources = [data.aws_secretsmanager_secret.app.arn, data.aws_secretsmanager_secret.litellm_salt.arn]
  }
}

resource "aws_iam_role_policy" "pod" {
  for_each = {
    api              = data.aws_iam_policy_document.api.json
    litellm          = data.aws_iam_policy_document.litellm.json
    external-secrets = data.aws_iam_policy_document.external_secrets.json
  }
  name   = "opspilot"
  role   = aws_iam_role.pod[each.key].id
  policy = each.value
}

# Copies the cluster's public keys to the bucket, from the server, with the credentials of
# whoever runs Terraform. The server itself cannot write there: a pod that reached the node's
# role could otherwise replace the keys and sign tokens for any role above.
resource "terraform_data" "oidc_published" {
  triggers_replace = [aws_instance.server.id, aws_s3_bucket.oidc.id]

  provisioner "local-exec" {
    interpreter = ["bash"]
    command     = "${path.module}/publish-oidc.sh"
    environment = {
      INSTANCE_ID = aws_instance.server.id
      BUCKET      = aws_s3_bucket.oidc.id
      ISSUER      = local.oidc_issuer
    }
  }
  depends_on = [aws_s3_bucket_policy.oidc]
}

# --- Server ------------------------------------------------------------------

resource "aws_instance" "server" {
  ami                         = data.aws_ssm_parameter.ami.value
  instance_type               = var.instance_type
  subnet_id                   = aws_subnet.public.id
  vpc_security_group_ids      = [aws_security_group.server.id]
  iam_instance_profile        = aws_iam_instance_profile.server.name
  user_data_replace_on_change = true

  user_data = templatefile("${path.module}/user_data.sh.tftpl", {
    k3s_version               = var.k3s_version
    oidc_issuer               = local.oidc_issuer
    pod_roles                 = local.pod_role_arns
    helm_version              = var.helm_version
    cnpg_version              = var.cnpg_chart_version
    external_secrets_version  = var.external_secrets_chart_version
    policy_controller_version = var.policy_controller_chart_version
    kserve                    = var.kserve
    kserve_versions           = var.kserve_versions
    gitops                    = var.gitops
    argocd_version            = var.argocd_chart_version
    argocd_values             = file("${path.module}/../../deploy/argocd/values.yaml")
    argocd_manifests = join("\n---\n", [
      templatefile("${path.module}/../../deploy/argocd/repo-credentials.yaml", {
        region                = local.region
        repo_url              = var.gitops_repo_url
        aws_secret            = data.aws_secretsmanager_secret.app.name
        external_secrets_role = local.pod_role_arns["external-secrets"]
      }),
      templatefile("${path.module}/../../deploy/argocd/application.yaml", {
        repo_url              = var.gitops_repo_url
        revision              = var.gitops_revision
        image_repository      = "${local.registry}/opspilot"
        api_role              = local.pod_role_arns["api"]
        litellm_role          = local.pod_role_arns["litellm"]
        external_secrets_role = local.pod_role_arns["external-secrets"]
      }),
    ])
  })

  # Two hops, so a pod can reach the metadata address at all: the Sigstore policy-controller
  # (namespace cosign-system) reads our signatures from ECR with the node's role. No pod of the
  # opspilot namespace can: network.yaml gives none of them a route to 169.254.0.0/16, and they
  # take their own roles above instead. What a pod that does get there finds is the node's role,
  # which may only pull our two repositories and talk to SSM.
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 2
  }

  root_block_device {
    volume_type = "gp3"
    volume_size = 40
    encrypted   = true
  }

  dynamic "instance_market_options" {
    for_each = var.spot ? [1] : []
    content {
      market_type = "spot"
    }
  }

  tags = { Name = "opspilot" }

  # k3s and its operators need the internet from the first second.
  depends_on = [aws_route_table_association.public, aws_vpc_security_group_egress_rule.all]

  lifecycle {
    ignore_changes = [ami]
  }
}

# The only command GitHub may run on the server. It takes two fingerprints (digests) and nothing
# else, so the server installs exactly the bytes that were built and signed, never "the latest".
# The steps themselves are deploy/server/deploy.sh, the same file that CI tests on a throwaway cluster.
resource "aws_ssm_document" "deploy" {
  name            = "opspilot-deploy"
  document_type   = "Command"
  document_format = "JSON"

  content = jsonencode({
    schemaVersion = "2.2"
    description   = "Install one version of OpsPilot, check that it answers, go back if it does not"
    parameters = {
      ImageDigest = {
        type           = "String"
        allowedPattern = "^sha256:[0-9a-f]{64}$"
      }
      ChartDigest = {
        type           = "String"
        allowedPattern = "^sha256:[0-9a-f]{64}$"
      }
    }
    mainSteps = [{
      action = "aws:runShellScript"
      name   = "deploy"
      inputs = {
        timeoutSeconds = "2400"
        runCommand = concat([
          "set -eu",
          "export KUBECONFIG=/etc/rancher/k3s/k3s.yaml HOME=/root PATH=$PATH:/usr/local/bin",
          "test -f /var/lib/opspilot-ready || { echo 'the server is still starting'; exit 1; }",
          "password=$(aws ecr get-login-password --region ${local.region})",
          "echo \"$password\" | helm registry login --username AWS --password-stdin ${local.registry}",
          "export IMAGE=${local.registry}/opspilot@{{ ImageDigest }}",
          "export CHART=oci://${local.registry}/charts/opspilot@{{ ChartDigest }}",
          "k3s ctr images pull --user \"AWS:$password\" \"$IMAGE\" > /dev/null",
          "cat > /tmp/opspilot-deploy.sh <<'OPSPILOT_DEPLOY_SH'",
          ], split("\n", file("${path.module}/../../deploy/server/deploy.sh")), [
          "OPSPILOT_DEPLOY_SH",
          # The namespace gets its labels before the first pod: Pod Security `restricted` refuses a pod
          # that asks for more than an ordinary program needs, and the second label hands the
          # namespace's pods to the signature check. With Argo CD the same labels come from
          # deploy/argocd/application.yaml.
          "k3s kubectl create namespace opspilot --dry-run=client -o yaml | k3s kubectl apply -f -",
          "k3s kubectl label --overwrite namespace opspilot pod-security.kubernetes.io/enforce=restricted pod-security.kubernetes.io/enforce-version=latest policy.sigstore.dev/include=true",
          # The signature policy only where the policy-controller is installed.
          "signed=false; k3s kubectl get crd clusterimagepolicies.policy.sigstore.dev > /dev/null 2>&1 && signed=true",
          "bash /tmp/opspilot-deploy.sh --set signatures.enabled=$signed",
        ])
      }
    }]
  })
}

output "gitops" {
  description = "Whether Argo CD deploys on this server"
  value       = var.gitops
}

output "instance_id" {
  description = "Used to open a tunnel to the server"
  value       = aws_instance.server.id
}

# --- Rehearsal: AWS takes the spot server back --------------------------------
# AWS Fault Injection Service (FIS) can send the real two-minute warning to a spot server and
# then stop it. The template costs nothing until somebody starts it (docs/rehearsals).

data "aws_iam_policy_document" "fis_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["fis.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account]
    }
  }
}

data "aws_iam_policy_document" "fis" {
  statement {
    sid       = "InterruptOnlyThisServer"
    actions   = ["ec2:SendSpotInstanceInterruptions"]
    resources = [aws_instance.server.arn]
  }
}

resource "aws_iam_role" "fis" {
  count              = var.spot ? 1 : 0
  name               = "opspilot-fis"
  assume_role_policy = data.aws_iam_policy_document.fis_trust.json
}

resource "aws_iam_role_policy" "fis" {
  count  = var.spot ? 1 : 0
  name   = "interrupt-the-server"
  role   = aws_iam_role.fis[0].id
  policy = data.aws_iam_policy_document.fis.json
}

resource "aws_fis_experiment_template" "spot_interruption" {
  count       = var.spot ? 1 : 0
  description = "AWS takes the OpsPilot spot server back, with the usual 2 minutes of warning"
  role_arn    = aws_iam_role.fis[0].arn

  # Nothing to stop early: the experiment is one action and ends by itself.
  stop_condition {
    source = "none"
  }

  action {
    name      = "interrupt"
    action_id = "aws:ec2:send-spot-instance-interruptions"

    parameter {
      key   = "durationBeforeInterruption"
      value = "PT2M"
    }

    target {
      key   = "SpotInstances"
      value = "server"
    }
  }

  target {
    name           = "server"
    resource_type  = "aws:ec2:spot-instance"
    selection_mode = "ALL"
    resource_arns  = [aws_instance.server.arn]
  }

  tags = { Name = "opspilot-spot-interruption" }
}

output "spot_interruption_template" {
  description = "Start it to rehearse a spot interruption; empty when the server is not a spot one"
  value       = one(aws_fis_experiment_template.spot_interruption[*].id)
}
