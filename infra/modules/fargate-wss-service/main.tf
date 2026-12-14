terraform {
  required_version = ">= 1.10"
  required_providers {
    aws    = { source = "hashicorp/aws", version = ">= 6.0, < 7.0" }
    random = { source = "hashicorp/random", version = ">= 3.6, < 4.0" }
  }
}

data "aws_region" "current" {}
data "aws_caller_identity" "current" {}

locals {
  custom_domain = var.edge_mode == "custom_domain"
  log_group     = "/ecs/${var.name}"
  container     = "app"
  ssm_arns      = values(var.secrets)
}

# ---- origin secret: CloudFront adds it, the app checks it -------------------------------------
# The value lives in Terraform state (CloudFront needs it), so state must be encrypted (S3 + KMS).

resource "random_password" "origin_verify" {
  length  = 48
  special = false
}

resource "aws_ssm_parameter" "origin_verify" {
  #checkov:skip=CKV_AWS_337:AWS-managed aws/ssm key is acceptable for this low-value header secret
  name        = "/${var.name}/origin-verify-secret"
  description = "Shared secret header between CloudFront and the app"
  type        = "SecureString"
  value       = random_password.origin_verify.result
  tags        = var.tags
}

# ---- container registry -----------------------------------------------------------------------

resource "aws_ecr_repository" "app" {
  name                 = var.name
  image_tag_mutability = "IMMUTABLE"
  image_scanning_configuration {
    scan_on_push = true
  }
  encryption_configuration {
    encryption_type = "KMS"
  }
  tags = var.tags
}

resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last 20 images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 20 }
      action       = { type = "expire" }
    }]
  })
}

# ---- logs -------------------------------------------------------------------------------------

resource "aws_cloudwatch_log_group" "app" {
  #checkov:skip=CKV_AWS_338:30-day retention is enough for a demo; transcripts are not logged at INFO
  name              = local.log_group
  retention_in_days = var.log_retention_days
  kms_key_id        = var.logs_kms_key_arn
  tags              = var.tags
}

# ---- IAM --------------------------------------------------------------------------------------

data "aws_iam_policy_document" "ecs_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:aws:ecs:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:*"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }
}

resource "aws_iam_role" "execution" {
  name               = "${var.name}-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
  tags               = var.tags
}

data "aws_iam_policy_document" "execution" {
  statement {
    sid       = "EcrAuth"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"] # this action does not support resource-level permissions
  }
  statement {
    sid       = "EcrPull"
    actions   = ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
    resources = [aws_ecr_repository.app.arn]
  }
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.app.arn}:*"]
  }
  statement {
    sid       = "Secrets"
    actions   = ["ssm:GetParameters"]
    resources = concat(local.ssm_arns, [aws_ssm_parameter.origin_verify.arn])
  }
  dynamic "statement" {
    for_each = length(var.secrets_kms_key_arns) > 0 ? [1] : []
    content {
      sid       = "SecretsKms"
      actions   = ["kms:Decrypt"]
      resources = var.secrets_kms_key_arns
    }
  }
}

resource "aws_iam_role_policy" "execution" {
  name   = "execution"
  role   = aws_iam_role.execution.id
  policy = data.aws_iam_policy_document.execution.json
}

resource "aws_iam_role" "task" {
  name               = "${var.name}-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
  tags               = var.tags
}

resource "aws_iam_role_policy" "task" {
  # Driven by a bool, not by the JSON: a policy that references an ARN created in the same
  # apply is unknown at plan, and a count on it fails with "Invalid count argument".
  count  = var.attach_task_policy ? 1 : 0
  name   = "app"
  role   = aws_iam_role.task.id
  policy = var.task_role_policy_json

  lifecycle {
    precondition {
      condition     = var.task_role_policy_json != null
      error_message = "attach_task_policy is true but task_role_policy_json is null."
    }
  }
}

# ---- networking: internal ALB, reachable only through the CloudFront VPC origin ---------------

resource "aws_security_group" "alb" {
  name = "${var.name}-alb"
  # Ingress is the CloudFront origin-facing prefix list (see alb_from_cloudfront). The description
  # keeps its v0.1.0 wording on purpose: changing an SG description forces replacement, and this
  # SG has a fixed name and a live ALB attached, so a replace fails or takes the service down.
  description = "Internal ALB: HTTP from CloudFront VPC origin ENIs inside the VPC only"
  vpc_id      = var.vpc_id
  tags        = merge(var.tags, { Name = "${var.name}-alb" })
}

# CloudFront VPC origins connect from CloudFront's origin-facing range, not from inside the VPC:
# allowing only the VPC CIDR gives a 504 at the edge while targets are healthy. The ALB stays
# internal (no route from the internet) and the app still rejects requests without the secret
# origin header. https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/private-content-vpc-origins.html
data "aws_ec2_managed_prefix_list" "cloudfront_origin_facing" {
  name = "com.amazonaws.global.cloudfront.origin-facing"
}

resource "aws_vpc_security_group_ingress_rule" "alb_from_cloudfront" {
  #checkov:skip=CKV_AWS_260:Source is the CloudFront origin-facing prefix list, not 0.0.0.0/0; the ALB is internal.
  security_group_id = aws_security_group.alb.id
  description       = "CloudFront VPC origin (origin-facing prefix list)"
  prefix_list_id    = data.aws_ec2_managed_prefix_list.cloudfront_origin_facing.id
  ip_protocol       = "tcp"
  from_port         = 80
  to_port           = 80
}

resource "aws_vpc_security_group_egress_rule" "alb_to_tasks" {
  security_group_id            = aws_security_group.alb.id
  description                  = "To tasks"
  referenced_security_group_id = aws_security_group.task.id
  ip_protocol                  = "tcp"
  from_port                    = var.container_port
  to_port                      = var.container_port
}

resource "aws_security_group" "task" {
  name        = "${var.name}-task"
  description = "Tasks: app port from the ALB only; HTTPS out to Twilio, Anthropic and AWS APIs"
  vpc_id      = var.vpc_id
  tags        = merge(var.tags, { Name = "${var.name}-task" })
}

resource "aws_vpc_security_group_ingress_rule" "task_from_alb" {
  security_group_id            = aws_security_group.task.id
  description                  = "From ALB"
  referenced_security_group_id = aws_security_group.alb.id
  ip_protocol                  = "tcp"
  from_port                    = var.container_port
  to_port                      = var.container_port
}

# Egress to 0.0.0.0/0 on 443 is needed: Twilio and Anthropic publish no fixed IP ranges.
# Outbound goes through the NAT gateway; nothing can connect in.
resource "aws_vpc_security_group_egress_rule" "task_https_out" {
  security_group_id = aws_security_group.task.id
  description       = "HTTPS to Twilio, Anthropic and AWS APIs via NAT"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

resource "aws_lb" "app" {
  #checkov:skip=CKV_AWS_150:Demo stack is torn down between test sessions
  #checkov:skip=CKV_AWS_91:Internal ALB behind CloudFront; WAF and app logs cover requests
  #checkov:skip=CKV2_AWS_20:Internal ALB only reachable from the CloudFront VPC origin; TLS ends at CloudFront
  name                       = var.name
  internal                   = true
  load_balancer_type         = "application"
  security_groups            = [aws_security_group.alb.id]
  subnets                    = var.private_subnet_ids
  idle_timeout               = 300 # calls have pauses; keep WebSockets open
  drop_invalid_header_fields = true
  enable_deletion_protection = false
  tags                       = var.tags
}

resource "aws_lb_target_group" "app" {
  #checkov:skip=CKV_AWS_378:Task traffic stays inside the VPC
  name                 = var.name
  port                 = var.container_port
  protocol             = "HTTP"
  target_type          = "ip"
  vpc_id               = var.vpc_id
  deregistration_delay = var.connection_drain_seconds
  health_check {
    path                = var.health_check_path
    matcher             = "200"
    interval            = 15
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
  tags = var.tags
}

resource "aws_lb_listener" "http" {
  #checkov:skip=CKV_AWS_2:Private hop from the CloudFront VPC origin inside AWS; no certificate without a domain
  #checkov:skip=CKV_AWS_103:As above, no TLS on the private hop
  load_balancer_arn = aws_lb.app.arn
  port              = 80
  protocol          = "HTTP" # private hop inside AWS: CloudFront VPC origin to internal ALB
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.app.arn
  }
  tags = var.tags
}

# ---- ECS --------------------------------------------------------------------------------------

resource "aws_ecs_cluster" "this" {
  name = var.name
  setting {
    name  = "containerInsights"
    value = "enabled"
  }
  tags = var.tags
}

resource "aws_ecs_task_definition" "app" {
  family                   = var.name
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.cpu
  memory                   = var.memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = var.cpu_architecture
  }
  container_definitions = jsonencode([{
    name                   = local.container
    image                  = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"
    essential              = true
    readonlyRootFilesystem = true
    stopTimeout            = 120
    portMappings           = [{ containerPort = var.container_port, protocol = "tcp" }]
    environment = [for k, v in merge(var.environment, {
      PORT            = tostring(var.container_port)
      PUBLIC_BASE_URL = local.public_base_url
    }) : { name = k, value = v }]
    secrets = [for k, v in merge(var.secrets, {
      ORIGIN_VERIFY_SECRET = aws_ssm_parameter.origin_verify.arn
    }) : { name = k, valueFrom = v }]
    mountPoints = [{ sourceVolume = "tmp", containerPath = "/tmp", readOnly = false }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.app.name
        awslogs-region        = data.aws_region.current.region
        awslogs-stream-prefix = "app"
        mode                  = "non-blocking"
      }
    }
  }])
  volume {
    name = "tmp"
  }
  tags = var.tags
}

resource "aws_ecs_service" "app" {
  name                               = var.name
  cluster                            = aws_ecs_cluster.this.id
  task_definition                    = aws_ecs_task_definition.app.arn
  desired_count                      = var.desired_count
  launch_type                        = "FARGATE"
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200
  health_check_grace_period_seconds  = 30
  enable_execute_command             = false
  propagate_tags                     = "SERVICE"

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [aws_security_group.task.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.app.arn
    container_name   = local.container
    container_port   = var.container_port
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  depends_on = [aws_lb_listener.http]
  tags       = var.tags
}
