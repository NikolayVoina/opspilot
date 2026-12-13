# Things that stay between sessions and cost well under a dollar a month:
# image storage, the secret, the spending alerts, and GitHub's permission to deploy.

variable "alert_email" {
  description = "Where spending alerts are sent"
  type        = string
  sensitive   = true # so a plan posted to a pull request does not show it

  validation {
    condition     = can(regex("^[^@ ]+@[^@ ]+$", var.alert_email))
    error_message = "Give an email address. An empty one would switch the spending alerts off."
  }
}

variable "github_repository" {
  description = "The only repository that may deploy, with the ids GitHub adds so a reused name gets no access"
  type        = string
  default     = "NikolayVoina@161150950/opspilot@1495230907"
}

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

locals {
  account = data.aws_caller_identity.current.account_id
  region  = data.aws_region.current.region
}

# --- Images and Helm charts --------------------------------------------------

resource "aws_ecr_repository" "this" {
  for_each             = toset(["opspilot", "charts/opspilot"])
  name                 = each.key
  image_tag_mutability = "IMMUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "keep_recent" {
  for_each   = aws_ecr_repository.this
  repository = each.value.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      # A signature and an SBOM are stored as images too, so one version takes three places.
      description = "Keep the last 30"
      selection   = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 30 }
      action      = { type = "expire" }
    }]
  })
}

# --- Secret ------------------------------------------------------------------

# Only the empty box. The value is typed into the AWS console, so it never reaches Terraform state.
resource "aws_secretsmanager_secret" "app" {
  name                    = "opspilot/app"
  description             = "JSON with the API keys of OpsPilot"
  recovery_window_in_days = 7
}

# The salt LiteLLM encrypts its stored keys with. Made here, at random, and never seen by anyone:
# the value is an ephemeral one, sent once through a write-only argument, so it is in neither the
# plan nor the state. It must never change, or LiteLLM can no longer read what it stored, so the
# version stays 1; raising it would write a new salt.
ephemeral "aws_secretsmanager_random_password" "litellm_salt" {
  password_length     = 48
  exclude_punctuation = true
}

resource "aws_secretsmanager_secret" "litellm_salt" {
  name                    = "opspilot/litellm-salt"
  description             = "Salt that LiteLLM encrypts its stored keys with. Never change it"
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret_version" "litellm_salt" {
  secret_id                = aws_secretsmanager_secret.litellm_salt.id
  secret_string_wo         = "sk-${ephemeral.aws_secretsmanager_random_password.litellm_salt.random_password}"
  secret_string_wo_version = 1
}

# --- Saved incidents, which outlive the server --------------------------------

resource "aws_dynamodb_table" "incidents" {
  name                        = "opspilot-incidents"
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "incident_id"
  deletion_protection_enabled = true

  attribute {
    name = "incident_id"
    type = "S"
  }

  attribute {
    name = "month"
    type = "S"
  }

  attribute {
    name = "place"
    type = "S"
  }

  attribute {
    name = "client"
    type = "S"
  }

  # The newest incidents without reading the whole table
  global_secondary_index {
    name               = "newest"
    hash_key           = "month"
    range_key          = "place"
    projection_type    = "INCLUDE"
    non_key_attributes = ["created_at", "description"]
  }

  # One API-key client's incidents, without reading another client's pages.
  global_secondary_index {
    name               = "for_client"
    hash_key           = "client"
    range_key          = "place"
    projection_type    = "INCLUDE"
    non_key_attributes = ["created_at", "description"]
  }

  point_in_time_recovery {
    enabled = true
  }

  lifecycle {
    prevent_destroy = true
  }
}

# --- Spending alerts ---------------------------------------------------------

resource "aws_budgets_budget" "monthly" {
  name         = "opspilot-monthly"
  budget_type  = "COST"
  time_unit    = "MONTHLY"
  limit_amount = "50"
  limit_unit   = "USD"

  # Count what gifted credits pay for too, or the alerts stay silent until the credits are gone.
  cost_types {
    include_credit = false
  }

  dynamic "notification" {
    for_each = [10, 30, 50]
    content {
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value
      threshold_type             = "ABSOLUTE_VALUE"
      notification_type          = "ACTUAL"
      subscriber_email_addresses = [var.alert_email]
    }
  }
}

# --- GitHub Actions: short-lived access, no stored AWS keys ------------------

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

# Two roles, because building and deploying are different amounts of trust.
# build: any commit on main may upload an image. It cannot touch the server.
# deploy: only a job in the GitHub Environment `production`, where the approval is, may install one.
# GitHub signs `ref:refs/heads/main` or `environment:production` into the token, and AWS checks it.
data "aws_iam_policy_document" "github_trust" {
  for_each = {
    build  = "ref:refs/heads/main"
    deploy = "environment:production"
  }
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
      values   = ["repo:${var.github_repository}:${each.value}"]
    }
  }
}

data "aws_iam_policy_document" "github_build" {
  statement {
    sid       = "EcrLogin"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid = "PushImages"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:BatchGetImage",
      "ecr:CompleteLayerUpload",
      "ecr:DescribeImages",
      "ecr:GetDownloadUrlForLayer",
      "ecr:InitiateLayerUpload",
      "ecr:PutImage",
      "ecr:UploadLayerPart",
    ]
    resources = [for r in aws_ecr_repository.this : r.arn]
  }
}

data "aws_iam_policy_document" "github_deploy" {
  statement {
    sid       = "EcrLogin"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  # Read only: find the digest of a version and check its signature. Nothing is built at deploy.
  statement {
    sid       = "ReadImages"
    actions   = ["ecr:BatchGetImage", "ecr:DescribeImages", "ecr:GetDownloadUrlForLayer"]
    resources = [for r in aws_ecr_repository.this : r.arn]
  }
  statement {
    sid       = "RunTheDeployDocument"
    actions   = ["ssm:SendCommand"]
    resources = ["arn:aws:ssm:${local.region}:${local.account}:document/opspilot-deploy"]
  }
  statement {
    sid       = "OnlyOnOurServer"
    actions   = ["ssm:SendCommand"]
    resources = ["arn:aws:ec2:${local.region}:${local.account}:instance/*"]
    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/project"
      values   = ["opspilot"]
    }
  }
  statement {
    sid       = "FindServerAndReadResult"
    actions   = ["ec2:DescribeInstances", "ssm:GetCommandInvocation"]
    resources = ["*"]
  }
}

resource "aws_iam_role" "github_build" {
  name                 = "opspilot-github-build"
  description          = "Upload images and charts from main. No access to the server"
  assume_role_policy   = data.aws_iam_policy_document.github_trust["build"].json
  max_session_duration = 3600
}

resource "aws_iam_role_policy" "github_build" {
  name   = "build"
  role   = aws_iam_role.github_build.id
  policy = data.aws_iam_policy_document.github_build.json
}

resource "aws_iam_role" "github" {
  name                 = "opspilot-github-deploy"
  description          = "Install a built version on the server, only through the Environment production"
  assume_role_policy   = data.aws_iam_policy_document.github_trust["deploy"].json
  max_session_duration = 3600
}

resource "aws_iam_role_policy" "github" {
  name   = "deploy"
  role   = aws_iam_role.github.id
  policy = data.aws_iam_policy_document.github_deploy.json
}

output "github_build_role_arn" {
  description = "Goes into the GitHub Actions variable AWS_BUILD_ROLE_ARN"
  value       = aws_iam_role.github_build.arn
}

output "github_role_arn" {
  description = "Goes into the GitHub Actions variable AWS_ROLE_ARN"
  value       = aws_iam_role.github.arn
}
