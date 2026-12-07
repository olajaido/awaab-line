output "public_base_url" {
  description = "HTTPS base URL Twilio calls. Point the number's voice webhook at <this>/twiml."
  value       = local.public_base_url
}

output "relay_wss_url" {
  value = replace(local.public_base_url, "https://", "wss://")
}

output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
}

output "cluster_name" {
  value = aws_ecs_cluster.this.name
}

output "service_name" {
  value = aws_ecs_service.app.name
}

output "task_role_arn" {
  value = aws_iam_role.task.arn
}

output "task_role_name" {
  value = aws_iam_role.task.name
}

output "task_security_group_id" {
  value = aws_security_group.task.id
}

output "log_group_name" {
  value = aws_cloudwatch_log_group.app.name
}

output "distribution_id" {
  value = aws_cloudfront_distribution.app.id
}

output "web_acl_arn" {
  value = aws_wafv2_web_acl.edge.arn
}
