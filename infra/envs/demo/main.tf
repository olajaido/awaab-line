# Awaab Line demo environment (us-east-1). Nothing here is applied without the owner's go-ahead.
terraform {
  # Exact pins (HCSEC-2026-64): all published before the 5 Dec 2026 HashiCorp intrusion.
  # Never `init -upgrade`; the committed lock file holds the checksums.
  required_version = "= 1.14.2"
  required_providers {
    aws    = { source = "hashicorp/aws", version = "= 6.75.0" }
    random = { source = "hashicorp/random", version = "= 3.9.1" }
  }
  # Remote state with native S3 locking (no DynamoDB lock table). Values come from
  # backend.hcl at init time: terraform init -backend-config=backend.hcl
  backend "s3" {
    key          = "awaab-line/demo/terraform.tfstate"
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region = "us-east-1"
  default_tags {
    tags = {
      Project     = "awaab-line"
      Environment = "demo"
      Owner       = var.owner
      ManagedBy   = "terraform"
      CostCentre  = "hackathon"
    }
  }
}

variable "owner" {
  type = string
}

variable "image_tag" {
  type = string
}

variable "alarm_email" {
  description = "Email for alarm notifications (confirm the SNS subscription email)."
  type        = string
}

variable "sms_enabled" {
  description = "Send real texts. Needs the owner-created SSM parameters twilio-account-sid and twilio-sms-from."
  type        = bool
  default     = false
}

variable "demo_aliases_enabled" {
  description = "Map the owner's phone to a synthetic tenancy (owner-created SSM parameter demo-caller-aliases)."
  type        = bool
  default     = false
}

variable "email_enabled" {
  description = "Email each case to the repairs team via Resend. Needs owner-created SSM parameters resend-api-key, email-from and repairs-email."
  type        = bool
  default     = false
}

variable "staff_view_enabled" {
  description = "Let staff unlock summaries and caller-given addresses on the dashboard with /staff?key=. Needs owner-created SSM parameter staff-token."
  type        = bool
  default     = false
}

variable "transfer_enabled" {
  description = "Warm transfer of emergency callers to the on-call officer. Needs owner-created SSM parameter on-call-number (E.164)."
  type        = bool
  default     = false
}

variable "followup_enabled" {
  description = "Outbound follow-up calls before a deadline slips, with a text fallback. Needs owner-created SSM parameters twilio-account-sid and twilio-voice-from (the Twilio voice number, E.164)."
  type        = bool
  default     = false
}

data "aws_partition" "current" {}
data "aws_region" "current" {}
data "aws_caller_identity" "current" {}

locals {
  name        = "awaab-line-demo"
  cases_table = "${local.name}-cases"
  # Built from known values (not the resource attribute) so the task policy is known at plan.
  cases_table_arn = "arn:${data.aws_partition.current.partition}:dynamodb:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:table/${local.cases_table}"
  photo_bucket    = "${local.name}-photos-${data.aws_caller_identity.current.account_id}"
}

module "network" {
  source = "../../modules/network"
  name   = local.name
}

resource "aws_sns_topic" "alarms" {
  name              = "${local.name}-alarms"
  kms_master_key_id = "alias/aws/sns"
}

resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.alarms.arn
  protocol  = "email"
  endpoint  = var.alarm_email
}

# ---- case store and photos ---------------------------------------------------------------

resource "aws_dynamodb_table" "cases" {
  #checkov:skip=CKV_AWS_119:AWS-owned key is enough for synthetic demo tenancies; use a CMK for real tenant data
  name         = local.cases_table
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "call_sid"

  attribute {
    name = "call_sid"
    type = "S"
  }
  attribute {
    name = "kind"
    type = "S"
  }
  attribute {
    name = "aware_at"
    type = "S"
  }
  attribute {
    name = "fu"
    type = "S"
  }
  attribute {
    name = "fu_due"
    type = "S"
  }

  # Dashboard: newest cases first, without scanning the table.
  global_secondary_index {
    name            = "recent"
    hash_key        = "kind"
    range_key       = "aware_at"
    projection_type = "ALL"
  }

  # Follow-up queue: sparse (only cases with a call still waiting carry fu/fu_due), so the
  # scheduler queries due items every 30s without scanning the table.
  global_secondary_index {
    name            = "followups"
    hash_key        = "fu"
    range_key       = "fu_due"
    projection_type = "ALL"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  point_in_time_recovery {
    enabled = true
  }

  server_side_encryption {
    enabled = true
  }

  deletion_protection_enabled = true
}

resource "aws_s3_bucket" "photos" {
  #checkov:skip=CKV_AWS_144:Cross-region replication is not worth it for 30-day demo photos
  #checkov:skip=CKV_AWS_145:SSE-S3 is enough for synthetic demo photos; use a CMK for real tenant data
  #checkov:skip=CKV_AWS_18:Access logging off for the demo; CloudTrail data events can be enabled if needed
  #checkov:skip=CKV2_AWS_62:No event notifications needed
  bucket = local.photo_bucket
}

resource "aws_s3_bucket_public_access_block" "photos" {
  bucket                  = aws_s3_bucket.photos.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "photos" {
  bucket = aws_s3_bucket.photos.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "photos" {
  bucket = aws_s3_bucket.photos.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "photos" {
  bucket = aws_s3_bucket.photos.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "photos" {
  bucket = aws_s3_bucket.photos.id
  rule {
    id     = "expire-demo-photos"
    status = "Enabled"
    filter {}
    expiration {
      days = 30
    }
    noncurrent_version_expiration {
      noncurrent_days = 1
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

data "aws_iam_policy_document" "photos_tls_only" {
  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.photos.arn,
      "${aws_s3_bucket.photos.arn}/*",
    ]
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

resource "aws_s3_bucket_policy" "photos" {
  bucket = aws_s3_bucket.photos.id
  policy = data.aws_iam_policy_document.photos_tls_only.json
}

data "aws_iam_policy_document" "task" {
  statement {
    sid       = "Cases"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query"]
    resources = [local.cases_table_arn, "${local.cases_table_arn}/index/recent"]
  }
  statement {
    sid       = "FollowUpQueue"
    actions   = ["dynamodb:Query", "dynamodb:UpdateItem"]
    resources = [local.cases_table_arn, "${local.cases_table_arn}/index/followups"]
  }
  statement {
    sid       = "PhotosWriteOnly"
    actions   = ["s3:PutObject"]
    resources = ["arn:${data.aws_partition.current.partition}:s3:::${local.photo_bucket}/photos/*"]
  }
}

# Secrets are created outside Terraform so their values never enter state:
#   aws ssm put-parameter --type SecureString --name /awaab-line-demo/twilio-auth-token ...
data "aws_ssm_parameter" "twilio_auth_token" {
  name            = "/${local.name}/twilio-auth-token"
  with_decryption = false
}

data "aws_ssm_parameter" "anthropic_api_key" {
  name            = "/${local.name}/anthropic-api-key"
  with_decryption = false
}

# Optional owner-created parameters. The aliases hold the owner's real phone number, so they live
# in SSM, never in the repo or tfvars.
locals {
  optional_params = merge(
    var.sms_enabled ? {
      TWILIO_ACCOUNT_SID = "twilio-account-sid"
      TWILIO_SMS_FROM    = "twilio-sms-from"
    } : {},
    var.demo_aliases_enabled ? { DEMO_CALLER_ALIASES = "demo-caller-aliases" } : {},
    var.email_enabled ? {
      RESEND_API_KEY = "resend-api-key"
      EMAIL_FROM     = "email-from"
      REPAIRS_EMAIL  = "repairs-email"
    } : {},
    var.staff_view_enabled ? { STAFF_TOKEN = "staff-token" } : {},
    var.transfer_enabled ? { ON_CALL_NUMBER = "on-call-number" } : {},
    var.followup_enabled ? {
      TWILIO_ACCOUNT_SID = "twilio-account-sid"
      TWILIO_VOICE_FROM  = "twilio-voice-from"
    } : {},
  )
}

data "aws_ssm_parameter" "optional" {
  for_each        = local.optional_params
  name            = "/${local.name}/${each.value}"
  with_decryption = false
}

module "service" {
  source             = "../../modules/fargate-wss-service"
  name               = local.name
  vpc_id             = module.network.vpc_id
  private_subnet_ids = module.network.private_subnet_ids
  image_tag          = var.image_tag
  edge_mode          = "cloudfront_default"
  alarm_topic_arn    = aws_sns_topic.alarms.arn
  cpu                = 512 # photo assessment runs alongside live turns
  memory             = 1024

  attach_task_policy    = true
  task_role_policy_json = data.aws_iam_policy_document.task.json

  environment = {
    LOG_LEVEL        = "INFO"
    CASES_TABLE      = local.cases_table
    PHOTO_BUCKET     = local.photo_bucket
    FOLLOWUP_ENABLED = var.followup_enabled ? "true" : "false"
  }
  secrets = merge(
    {
      TWILIO_AUTH_TOKEN = data.aws_ssm_parameter.twilio_auth_token.arn
      ANTHROPIC_API_KEY = data.aws_ssm_parameter.anthropic_api_key.arn
    },
    { for k, d in data.aws_ssm_parameter.optional : k => d.arn },
  )
}

# ---- follow-up call alarms ---------------------------------------------------------------
# Counted from fixed log phrases in awaab/followup.py, so no extra code or permissions.

resource "aws_cloudwatch_log_metric_filter" "followup_failures" {
  name           = "${local.name}-followup-failures"
  log_group_name = module.service.log_group_name
  pattern        = "?\"follow-up call failed\" ?\"follow-up scheduler tick failed\""
  metric_transformation {
    name          = "FollowUpFailures"
    namespace     = "AwaabLine"
    value         = "1"
    default_value = "0"
  }
}

resource "aws_cloudwatch_metric_alarm" "followup_failures" {
  alarm_name          = "${local.name}-followup-failures"
  alarm_description   = "Follow-up calls are failing to start, or the scheduler loop is erroring."
  namespace           = "AwaabLine"
  metric_name         = "FollowUpFailures"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
}

output "public_base_url" {
  description = "Point the Twilio number's voice webhook at <this>/twiml (POST)."
  value       = module.service.public_base_url
}

output "dashboard_url" {
  value = "${module.service.public_base_url}/dashboard"
}

output "cluster_name" {
  value = module.service.cluster_name
}

output "service_name" {
  value = module.service.service_name
}

output "ecr_repository_url" {
  value = module.service.ecr_repository_url
}
