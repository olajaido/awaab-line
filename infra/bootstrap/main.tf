# One-time bootstrap, run by the account owner from their own machine with admin credentials:
#   cd infra/bootstrap && terraform init && terraform apply -var owner=<you>
# Creates the encrypted remote-state bucket and the two GitHub OIDC roles CI uses.
# Its own state stays local (it creates the bucket the rest of the state lives in): keep
# infra/bootstrap/terraform.tfstate safe, it is gitignored. Nothing here holds a secret.
terraform {
  required_version = "= 1.14.2"
  required_providers {
    aws = { source = "hashicorp/aws", version = "= 6.75.0" }
  }
}

provider "aws" {
  region = "us-east-1"
  default_tags {
    tags = {
      Project     = "awaab-line"
      Environment = "shared"
      Owner       = var.owner
      ManagedBy   = "terraform"
      CostCentre  = "hackathon"
    }
  }
}

variable "owner" {
  description = "Who owns these resources (a name or handle, used for tagging)."
  type        = string
}

variable "github_oidc_sub_prefix" {
  description = <<-EOT
    Start of the GitHub OIDC "sub" claim for this repository, without the trailing colon.
    Read it with: gh api repos/<owner>/<repo>/actions/oidc/customization/sub (field
    sub_claim_prefix). With GitHub's immutable subjects it carries the owner and repo IDs,
    e.g. "repo:olajaido@102736714/awaab-line@1487205791"; otherwise it is "repo:<owner>/<repo>".
  EOT
  type        = string
  default     = "repo:olajaido@102736714/awaab-line@1487205791"

  validation {
    condition     = can(regex("^repo:[^:]+/[^:]+$", var.github_oidc_sub_prefix))
    error_message = "Use the sub_claim_prefix value, e.g. repo:owner@123/name@456 (no trailing colon)."
  }
}

variable "create_github_oidc_provider" {
  description = "Create the account's GitHub OIDC provider. False by default: Pretexter's bootstrap already created token.actions.githubusercontent.com in this account."
  type        = bool
  default     = false
}

data "aws_caller_identity" "current" {}

locals {
  account   = data.aws_caller_identity.current.account_id
  name      = "awaab-line-demo" # every resource the apply role may manage starts with this
  bucket    = "awaab-line-tfstate-${local.account}"
  state_key = "awaab-line/demo/terraform.tfstate"
  oidc_host = "token.actions.githubusercontent.com"
}

# ---- state bucket -------------------------------------------------------------------------

resource "aws_kms_key" "state" {
  #checkov:skip=CKV2_AWS_64:Default key policy delegates to IAM in this single-owner account; the plan and apply roles are scoped to this key
  description         = "Awaab Line Terraform state"
  enable_key_rotation = true
}

resource "aws_kms_alias" "state" {
  name          = "alias/awaab-line-tfstate"
  target_key_id = aws_kms_key.state.key_id
}

resource "aws_s3_bucket" "state" {
  #checkov:skip=CKV_AWS_144:Cross-region replication is not worth it for a hackathon state file
  #checkov:skip=CKV_AWS_18:Access logging for a single-user state bucket is not needed; CloudTrail covers API calls
  #checkov:skip=CKV2_AWS_62:No event notifications needed
  bucket = local.bucket
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_ownership_controls" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "state" {
  bucket                  = aws_s3_bucket.state.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "state" {
  bucket = aws_s3_bucket.state.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.state.arn
    }
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    id     = "old-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 90
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

data "aws_iam_policy_document" "state_bucket" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.state.arn, "${aws_s3_bucket.state.arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "state" {
  bucket = aws_s3_bucket.state.id
  policy = data.aws_iam_policy_document.state_bucket.json
}

# ---- GitHub OIDC --------------------------------------------------------------------------

resource "aws_iam_openid_connect_provider" "github" {
  count          = var.create_github_oidc_provider ? 1 : 0
  url            = "https://${local.oidc_host}"
  client_id_list = ["sts.amazonaws.com"]
}

data "aws_iam_openid_connect_provider" "github" {
  count = var.create_github_oidc_provider ? 0 : 1
  url   = "https://${local.oidc_host}"

  lifecycle {
    postcondition {
      condition     = contains(self.client_id_list, "sts.amazonaws.com")
      error_message = "The existing GitHub OIDC provider has no sts.amazonaws.com audience, so the GitHub roles cannot be assumed. Add it, or set create_github_oidc_provider = true."
    }
  }
}

locals {
  oidc_arn = var.create_github_oidc_provider ? aws_iam_openid_connect_provider.github[0].arn : data.aws_iam_openid_connect_provider.github[0].arn
}

data "aws_iam_policy_document" "trust_plan" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [local.oidc_arn]
    }
    condition {
      test     = "StringEquals"
      variable = "${local.oidc_host}:aud"
      values   = ["sts.amazonaws.com"]
    }
    # Pull requests from this repo (forks get no OIDC token) and pushes to main.
    condition {
      test     = "StringEquals"
      variable = "${local.oidc_host}:sub"
      values = [
        "${var.github_oidc_sub_prefix}:pull_request",
        "${var.github_oidc_sub_prefix}:ref:refs/heads/main",
      ]
    }
  }
}

data "aws_iam_policy_document" "trust_apply" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [local.oidc_arn]
    }
    condition {
      test     = "StringEquals"
      variable = "${local.oidc_host}:aud"
      values   = ["sts.amazonaws.com"]
    }
    # Only jobs in the "demo" GitHub environment, which requires the owner's approval.
    condition {
      test     = "StringEquals"
      variable = "${local.oidc_host}:sub"
      values   = ["${var.github_oidc_sub_prefix}:environment:demo"]
    }
  }
}

# State access, shared by both roles (plan also takes the lock).
data "aws_iam_policy_document" "state_access" {
  statement {
    sid       = "StateList"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.state.arn]
  }
  statement {
    sid       = "StateObjects"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = ["${aws_s3_bucket.state.arn}/${local.state_key}", "${aws_s3_bucket.state.arn}/${local.state_key}.tflock"]
  }
  statement {
    sid       = "StateKms"
    actions   = ["kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.state.arn]
  }
}

resource "aws_iam_role" "plan" {
  name                 = "awaab-line-gha-plan"
  description          = "GitHub Actions: terraform plan for awaab-line (read-only plus state lock)"
  assume_role_policy   = data.aws_iam_policy_document.trust_plan.json
  max_session_duration = 3600
}

resource "aws_iam_role_policy_attachment" "plan_readonly" {
  role       = aws_iam_role.plan.name
  policy_arn = "arn:aws:iam::aws:policy/ReadOnlyAccess"
}

data "aws_iam_policy_document" "plan_extra" {
  source_policy_documents = [data.aws_iam_policy_document.state_access.json]
  statement {
    sid       = "ReadSecureStringParamsViaSsm"
    actions   = ["kms:Decrypt"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ssm.us-east-1.amazonaws.com"]
    }
  }
}

resource "aws_iam_role_policy" "plan" {
  name   = "state-and-ssm"
  role   = aws_iam_role.plan.id
  policy = data.aws_iam_policy_document.plan_extra.json
}

resource "aws_iam_role" "apply" {
  name                 = "awaab-line-gha-apply"
  description          = "GitHub Actions: terraform apply and image push for awaab-line-demo (demo environment only)"
  assume_role_policy   = data.aws_iam_policy_document.trust_apply.json
  max_session_duration = 3600
}

# What the demo stack creates. Resources that support name-scoping are limited to the
# awaab-line-demo prefix; EC2, ELB, ECS, CloudFront and WAF cannot be name-scoped at create
# time, so they are limited by service and to us-east-1 (CloudFront and WAF are global).
data "aws_iam_policy_document" "apply" {
  #checkov:skip=CKV_AWS_111:EC2/ELB/ECS/CloudFront/WAF cannot be name-scoped at create time; tightened from CloudTrail via Access Analyzer after the first deploy
  #checkov:skip=CKV_AWS_356:Same as above; the role is only assumable from the protected demo environment on main
  #checkov:skip=CKV_AWS_109:IAM role actions are limited to awaab-line-demo-* roles; PassRole only to ECS tasks
  source_policy_documents = [data.aws_iam_policy_document.state_access.json]

  statement {
    sid       = "RegionalInfra"
    actions   = ["ec2:*", "elasticloadbalancing:*", "ecs:*", "cloudwatch:*", "application-autoscaling:*"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "aws:RequestedRegion"
      values   = ["us-east-1"]
    }
  }
  statement {
    sid       = "Edge"
    actions   = ["cloudfront:*", "wafv2:*"]
    resources = ["*"]
  }
  statement {
    sid       = "EcrAuth"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid       = "Ecr"
    actions   = ["ecr:*"]
    resources = ["arn:aws:ecr:us-east-1:${local.account}:repository/${local.name}"]
  }
  statement {
    sid     = "Logs"
    actions = ["logs:*"]
    resources = [
      "arn:aws:logs:us-east-1:${local.account}:log-group:/ecs/${local.name}*",
      "arn:aws:logs:us-east-1:${local.account}:log-group:/vpc/${local.name}/*",
      "arn:aws:logs:us-east-1:${local.account}:log-group:aws-waf-logs-${local.name}*",
    ]
  }
  statement {
    sid       = "LogsDescribe"
    actions   = ["logs:DescribeLogGroups", "logs:ListTagsForResource", "logs:CreateLogDelivery", "logs:PutResourcePolicy", "logs:DescribeResourcePolicies", "logs:GetLogDelivery", "logs:ListLogDeliveries", "logs:UpdateLogDelivery", "logs:DeleteLogDelivery"]
    resources = ["*"]
  }
  statement {
    sid       = "Ssm"
    actions   = ["ssm:*Parameter*", "ssm:AddTagsToResource", "ssm:RemoveTagsFromResource", "ssm:ListTagsForResource"]
    resources = ["arn:aws:ssm:us-east-1:${local.account}:parameter/${local.name}/*"]
  }
  statement {
    sid       = "SsmDescribe"
    actions   = ["ssm:DescribeParameters"]
    resources = ["*"]
  }
  statement {
    sid       = "SsmKms"
    actions   = ["kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ssm.us-east-1.amazonaws.com", "ecr.us-east-1.amazonaws.com", "dynamodb.us-east-1.amazonaws.com", "sns.us-east-1.amazonaws.com"]
    }
  }
  statement {
    sid       = "KmsRead"
    actions   = ["kms:DescribeKey", "kms:ListAliases", "kms:CreateGrant"]
    resources = ["*"]
  }
  statement {
    sid       = "Dynamo"
    actions   = ["dynamodb:*"]
    resources = ["arn:aws:dynamodb:us-east-1:${local.account}:table/${local.name}*"]
  }
  statement {
    sid     = "PhotoBucket"
    actions = ["s3:*"]
    resources = [
      "arn:aws:s3:::${local.name}-*",
      "arn:aws:s3:::${local.name}-*/*",
    ]
  }
  statement {
    sid       = "Sns"
    actions   = ["sns:*"]
    resources = ["arn:aws:sns:us-east-1:${local.account}:${local.name}*"]
  }
  statement {
    sid = "IamRoles"
    actions = [
      "iam:CreateRole", "iam:DeleteRole", "iam:GetRole", "iam:UpdateRole", "iam:TagRole", "iam:UntagRole",
      "iam:PutRolePolicy", "iam:GetRolePolicy", "iam:DeleteRolePolicy", "iam:ListRolePolicies",
      "iam:ListAttachedRolePolicies", "iam:ListInstanceProfilesForRole", "iam:UpdateAssumeRolePolicy",
    ]
    resources = ["arn:aws:iam::${local.account}:role/${local.name}-*"]
  }
  statement {
    sid       = "PassRoles"
    actions   = ["iam:PassRole"]
    resources = ["arn:aws:iam::${local.account}:role/${local.name}-*"]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["ecs-tasks.amazonaws.com", "vpc-flow-logs.amazonaws.com"]
    }
  }
  statement {
    sid       = "ServiceLinkedRoles"
    actions   = ["iam:CreateServiceLinkedRole"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "iam:AWSServiceName"
      values   = ["ecs.amazonaws.com", "elasticloadbalancing.amazonaws.com", "vpcorigin.cloudfront.amazonaws.com", "wafv2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role_policy" "apply" {
  name   = "deploy-awaab-line-demo"
  role   = aws_iam_role.apply.id
  policy = data.aws_iam_policy_document.apply.json
}

output "state_bucket" {
  value = aws_s3_bucket.state.bucket
}

output "state_kms_key_arn" {
  value = aws_kms_key.state.arn
}

output "plan_role_arn" {
  value = aws_iam_role.plan.arn
}

output "apply_role_arn" {
  value = aws_iam_role.apply.arn
}
