output "api_url" {
  value = "http://${aws_lb.main.dns_name}"
}

output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
}

output "deploy_role_arn" {
  description = "Set as the AWS_DEPLOY_ROLE_ARN repository variable for the deploy workflow"
  value       = aws_iam_role.deploy.arn
}

output "ecs_cluster" {
  value = aws_ecs_cluster.main.name
}

output "migrate_network" {
  description = "Subnets and security group the deploy workflow uses to run migrations"
  value = {
    subnets        = aws_subnet.public[*].id
    security_group = aws_security_group.task["worker"].id
  }
}
