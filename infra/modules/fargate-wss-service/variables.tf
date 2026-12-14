variable "name" {
  description = "Service name, used as a prefix for every resource (for example awaab-line-demo)."
  type        = string
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,28}[a-z0-9]$", var.name))
    error_message = "name must be 4-30 lowercase letters, digits or hyphens."
  }
}

variable "vpc_id" {
  description = "VPC for the internal ALB and the tasks."
  type        = string
}

variable "vpc_cidr" {
  description = "Deprecated since v0.1.1 and unused: ALB ingress now uses the CloudFront origin-facing prefix list. Kept so existing callers keep working."
  type        = string
  default     = null
}

variable "private_subnet_ids" {
  description = "At least two private subnets in different AZs (ALB and tasks)."
  type        = list(string)
  validation {
    condition     = length(var.private_subnet_ids) >= 2
    error_message = "An ALB needs subnets in at least two AZs."
  }
}

variable "image_tag" {
  description = "Immutable image tag to run (for example the git SHA). Never latest."
  type        = string
  validation {
    condition     = var.image_tag != "latest"
    error_message = "Use an immutable tag such as the git SHA, not latest."
  }
}

variable "container_port" {
  type    = number
  default = 8080
}

variable "cpu" {
  type    = number
  default = 256
}

variable "memory" {
  type    = number
  default = 512
}

variable "cpu_architecture" {
  description = "X86_64 or ARM64. Must match the image."
  type        = string
  default     = "ARM64"
  validation {
    condition     = contains(["X86_64", "ARM64"], var.cpu_architecture)
    error_message = "cpu_architecture must be X86_64 or ARM64."
  }
}

variable "desired_count" {
  description = "Tasks to run. One is enough for a demo; ECS replaces a failed task."
  type        = number
  default     = 1
}

variable "environment" {
  description = "Plain (non-secret) environment variables for the container."
  type        = map(string)
  default     = {}
}

variable "secrets" {
  description = "Container env var name => SSM parameter ARN (SecureString). Read at task start."
  type        = map(string)
  default     = {}
}

variable "secrets_kms_key_arns" {
  description = "Customer-managed KMS keys that encrypt the SSM parameters, if any. Leave empty for the AWS-managed aws/ssm key."
  type        = list(string)
  default     = []
}

variable "attach_task_policy" {
  description = "Attach task_role_policy_json to the task role. A plain bool so the count is known at plan, even when the policy references ARNs created in the same apply."
  type        = bool
  default     = false
}

variable "task_role_policy_json" {
  description = "Least-privilege IAM policy for the app itself (DynamoDB table, S3 prefix...). Used only when attach_task_policy is true."
  type        = string
  default     = null
}

variable "health_check_path" {
  type    = string
  default = "/healthz"
}

variable "connection_drain_seconds" {
  description = "How long a replaced task keeps live calls before it is stopped."
  type        = number
  default     = 300
}

variable "edge_mode" {
  description = "cloudfront_default uses the *.cloudfront.net name. custom_domain needs domain_name and an ACM certificate in us-east-1."
  type        = string
  default     = "cloudfront_default"
  validation {
    condition     = contains(["cloudfront_default", "custom_domain"], var.edge_mode)
    error_message = "edge_mode must be cloudfront_default or custom_domain."
  }
}

variable "domain_name" {
  type    = string
  default = null
}

variable "acm_certificate_arn" {
  description = "ACM certificate in us-east-1 for domain_name (custom_domain mode only)."
  type        = string
  default     = null
}

variable "waf_rate_limit_per_5min" {
  description = "Requests per 5 minutes per IP before WAF blocks. Twilio uses many IPs."
  type        = number
  default     = 600
}

variable "log_retention_days" {
  type    = number
  default = 30
}

variable "logs_kms_key_arn" {
  description = "Optional customer-managed KMS key for CloudWatch log groups."
  type        = string
  default     = null
}

variable "alarm_topic_arn" {
  description = "SNS topic for alarms. Null disables alarm actions (alarms still exist)."
  type        = string
  default     = null
}

variable "tags" {
  description = "Extra tags. Prefer provider default_tags for Project, Environment, Owner, ManagedBy."
  type        = map(string)
  default     = {}
}
