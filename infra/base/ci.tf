# Terraform from GitHub Actions (.github/workflows/terraform.yml), with two roles:
# one that can only look, for `terraform plan` on every pull request,
# and one that can change things, for `terraform apply` after a person agreed.

variable "state_bucket" {
  description = "The S3 bucket with the Terraform state. Empty means opspilot-tfstate-<account id>, as docs/aws-setup.md names it"
  type        = string
  default     = ""
}

locals {
  state_bucket = coalesce(var.state_bucket, "opspilot-tfstate-${local.account}")
  github_sub   = "repo:${var.github_repository}"
}

# --- plan: read only ----------------------------------------------------------

# A pull request runs code that nobody has reviewed yet, so its role must not be able to change
# or read anything valuable. GitHub names such a run `pull_request` in the token it signs.
data "aws_iam_policy_document" "github_plan_trust" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = ["${local.github_sub}:pull_request", "${local.github_sub}:ref:refs/heads/main"]
    }
  }
}

data "aws_iam_policy_document" "github_plan" {
  # The plan asks AWS for a random string for the salt, even though it never shows or stores it.
  statement {
    sid       = "RandomPassword"
    actions   = ["secretsmanager:GetRandomPassword"]
    resources = ["*"]
  }
  # Terraform checks that the salt has a value. It keeps only the version id, not the value.
  statement {
    sid       = "CheckTheSalt"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.litellm_salt.arn]
  }
  # AWS's ReadOnlyAccess also reads data. The plan needs settings only, so the data is taken away:
  # a Deny always wins over an Allow.
  statement {
    sid       = "NoApiKeys"
    effect    = "Deny"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.app.arn]
  }
  statement {
    sid    = "NoIncidents"
    effect = "Deny"
    actions = [
      "dynamodb:BatchGetItem",
      "dynamodb:GetItem",
      "dynamodb:GetRecords",
      "dynamodb:PartiQLSelect",
      "dynamodb:Query",
      "dynamodb:Scan",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_role" "github_plan" {
  name                 = "opspilot-github-plan"
  description          = "terraform plan from GitHub Actions: can look, cannot change"
  assume_role_policy   = data.aws_iam_policy_document.github_plan_trust.json
  max_session_duration = 3600
}

resource "aws_iam_role_policy_attachment" "github_plan_read" {
  role       = aws_iam_role.github_plan.name
  policy_arn = "arn:aws:iam::aws:policy/ReadOnlyAccess"
}

resource "aws_iam_role_policy" "github_plan" {
  name   = "plan"
  role   = aws_iam_role.github_plan.id
  policy = data.aws_iam_policy_document.github_plan.json
}

# --- apply: can change, only from the GitHub Environment `infra` ---------------

# A job gets this role only if it runs in the GitHub Environment `infra`. GitHub then signs
# `environment:infra` into the token instead of the branch, and the Environment is where the
# required approval and the "main only" rule are set.
data "aws_iam_policy_document" "github_apply_trust" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = ["${local.github_sub}:environment:infra"]
    }
  }
}

# Everything Terraform manages here, and no more of IAM than the names it owns.
# PowerUserAccess (below) is AWS's "all services, but no IAM"; this adds the IAM part.
data "aws_iam_policy_document" "github_apply" {
  statement {
    sid = "OwnRolesOnly"
    actions = [
      "iam:AddRoleToInstanceProfile",
      "iam:AttachRolePolicy",
      "iam:CreateInstanceProfile",
      "iam:CreateRole",
      "iam:DeleteInstanceProfile",
      "iam:DeleteRole",
      "iam:DeleteRolePolicy",
      "iam:DetachRolePolicy",
      "iam:PassRole",
      "iam:PutRolePolicy",
      "iam:RemoveRoleFromInstanceProfile",
      "iam:TagInstanceProfile",
      "iam:TagRole",
      "iam:UntagInstanceProfile",
      "iam:UntagRole",
      "iam:UpdateAssumeRolePolicy",
      "iam:UpdateRole",
      "iam:UpdateRoleDescription",
    ]
    resources = [
      "arn:aws:iam::${local.account}:role/opspilot-*",
      "arn:aws:iam::${local.account}:instance-profile/opspilot-*",
    ]
  }
  # GitHub's identity provider, and the cluster's own (infra/cluster, "What each pod may do in
  # AWS"), whose address is the bucket that holds its public keys.
  statement {
    sid = "OurIdentityProviders"
    actions = [
      "iam:AddClientIDToOpenIDConnectProvider",
      "iam:CreateOpenIDConnectProvider",
      "iam:DeleteOpenIDConnectProvider",
      "iam:RemoveClientIDFromOpenIDConnectProvider",
      "iam:TagOpenIDConnectProvider",
      "iam:UntagOpenIDConnectProvider",
      "iam:UpdateOpenIDConnectProviderThumbprint",
    ]
    resources = [
      aws_iam_openid_connect_provider.github.arn,
      "arn:aws:iam::${local.account}:oidc-provider/opspilot-oidc-${local.account}.s3.${local.region}.amazonaws.com",
    ]
  }
  statement {
    sid       = "ReadIam"
    actions   = ["iam:Get*", "iam:List*"]
    resources = ["*"]
  }
}

resource "aws_iam_role" "github_apply" {
  name                 = "opspilot-github-apply"
  description          = "terraform apply from GitHub Actions, only through the Environment infra"
  assume_role_policy   = data.aws_iam_policy_document.github_apply_trust.json
  max_session_duration = 3600
}

resource "aws_iam_role_policy_attachment" "github_apply_services" {
  role       = aws_iam_role.github_apply.name
  policy_arn = "arn:aws:iam::aws:policy/PowerUserAccess"
}

resource "aws_iam_role_policy" "github_apply" {
  name   = "iam"
  role   = aws_iam_role.github_apply.id
  policy = data.aws_iam_policy_document.github_apply.json
}

output "github_plan_role_arn" {
  description = "Goes into the GitHub Actions variable AWS_PLAN_ROLE_ARN"
  value       = aws_iam_role.github_plan.arn
}

output "github_apply_role_arn" {
  description = "Goes into the GitHub Actions variable AWS_APPLY_ROLE_ARN"
  value       = aws_iam_role.github_apply.arn
}

output "state_bucket" {
  description = "Goes into the GitHub Actions variable TF_STATE_BUCKET"
  value       = local.state_bucket
}
