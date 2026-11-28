output "ecr_repository_url" {
  value = aws_ecr_repository.mint.repository_url
}

output "cluster_name" {
  value = aws_ecs_cluster.mint.name
}

output "task_family" {
  value = aws_ecs_task_definition.mint.family
}

output "subnet_ids" {
  value = [for s in aws_subnet.public : s.id]
}

output "security_group_id" {
  value = aws_security_group.task.id
}

output "run_task_command" {
  description = "One-off run. Replace the subcommand overrides, e.g. [\"probe\",\"--date\",\"2026-11-27\"] or [\"backfill\",...]."
  value       = <<-EOT
    aws ecs run-task --region ${var.region} --cluster ${aws_ecs_cluster.mint.name} \
      --launch-type FARGATE --task-definition ${aws_ecs_task_definition.mint.family} \
      --network-configuration 'awsvpcConfiguration={subnets=[${join(",", [for s in aws_subnet.public : s.id])}],securityGroups=[${aws_security_group.task.id}],assignPublicIp=ENABLED}' \
      --overrides '{"containerOverrides":[{"name":"mint","command":["probe"]}]}'
  EOT
}
