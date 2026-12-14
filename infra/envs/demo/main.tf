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

locals {
  name = "awaab-line-demo"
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

module "service" {
  source             = "../../modules/fargate-wss-service"
  name               = local.name
  vpc_id             = module.network.vpc_id
  private_subnet_ids = module.network.private_subnet_ids
  image_tag          = var.image_tag
  edge_mode          = "cloudfront_default"
  alarm_topic_arn    = aws_sns_topic.alarms.arn
  environment = {
    LOG_LEVEL = "INFO"
  }
  secrets = {
    TWILIO_AUTH_TOKEN = data.aws_ssm_parameter.twilio_auth_token.arn
    ANTHROPIC_API_KEY = data.aws_ssm_parameter.anthropic_api_key.arn
  }
}

output "public_base_url" {
  value = module.service.public_base_url
}

output "ecr_repository_url" {
  value = module.service.ecr_repository_url
}
