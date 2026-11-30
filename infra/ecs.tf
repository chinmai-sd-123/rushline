locals {
  image      = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"
  db_secret  = aws_db_instance.main.master_user_secret[0].secret_arn
  app_secret = aws_secretsmanager_secret.app.arn

  common_env = [
    { name = "RUSHLINE_DATABASE_URL", value = "postgresql+asyncpg://${var.project}:from-secret@${aws_db_instance.main.address}:5432/${var.project}" },
    { name = "RUSHLINE_REDIS_URL", value = "redis://${aws_elasticache_cluster.main.cache_nodes[0].address}:6379/0" },
    { name = "RUSHLINE_SQS_QUEUE_URL", value = aws_sqs_queue.agent_jobs.url },
    { name = "RUSHLINE_PAYMENT_URL", value = "http://mockpay:8001" }, # Service Connect name
    { name = "RUSHLINE_API_URL", value = "http://api:8000" },
    { name = "RUSHLINE_ENABLE_DEV_LOGIN", value = tostring(var.enable_dev_login) },
  ]
  # The API embeds policy search queries, the agent calls the model, and the seed embeds
  # the policies: all three need the key, or searches compare different embeddings.
  openai_key = { name = "RUSHLINE_OPENAI_API_KEY", valueFrom = "${local.app_secret}:OPENAI_API_KEY::" }
  common_secrets = [
    { name = "RUSHLINE_DATABASE_PASSWORD", valueFrom = "${local.db_secret}:password::" },
    { name = "RUSHLINE_JWT_SECRET", valueFrom = "${local.app_secret}:JWT_SECRET::" },
  ]

  roles = {
    api = {
      cpu     = 512, memory = 1024, port = 8000
      command = null # the image default: uvicorn
      env     = []
      secrets = [local.openai_key]
    }
    worker = {
      cpu     = 256, memory = 512, port = null
      command = ["python", "-m", "rushline.worker"]
      env     = []
      secrets = []
    }
    agent = {
      cpu     = 512, memory = 1024, port = null
      command = ["python", "-m", "rushline.agent.worker"]
      env     = [{ name = "RUSHLINE_AGENT_DATABASE_URL", value = "postgresql://rushline_agent:from-secret@${aws_db_instance.main.address}:5432/${var.project}" }]
      secrets = [
        local.openai_key,
        { name = "RUSHLINE_AGENT_DATABASE_PASSWORD", valueFrom = "${local.app_secret}:AGENT_DB_PASSWORD::" },
      ]
    }
    mockpay = {
      cpu     = 256, memory = 512, port = 8001
      command = ["uvicorn", "rushline.mockpay:app", "--host", "0.0.0.0", "--port", "8001"]
      env     = []
      secrets = []
    }
  }
}

resource "aws_ecs_cluster" "main" {
  name = var.project
  setting {
    name  = "containerInsights"
    value = "disabled" # cost; ALB and app metrics cover the SLOs
  }
}

resource "aws_service_discovery_http_namespace" "main" {
  name = var.project
}

resource "aws_cloudwatch_log_group" "app" {
  for_each          = toset(concat(keys(local.roles), ["migrate"]))
  name              = "/ecs/${var.project}/${each.key}"
  retention_in_days = 7
}

resource "aws_ecs_task_definition" "role" {
  for_each                 = local.roles
  family                   = "${var.project}-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = each.value.cpu
  memory                   = each.value.memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task[each.key].arn
  runtime_platform {
    cpu_architecture        = "X86_64"
    operating_system_family = "LINUX"
  }
  container_definitions = jsonencode([{
    name         = each.key
    image        = local.image
    command      = each.value.command
    essential    = true
    stopTimeout  = 30 # SIGTERM, then up to 30s to finish in-flight work
    environment  = concat(local.common_env, each.value.env, [{ name = "RUSHLINE_SERVICE_NAME", value = "rushline-${each.key}" }])
    secrets      = concat(local.common_secrets, each.value.secrets)
    portMappings = each.value.port == null ? [] : [{ name = each.key, containerPort = each.value.port, protocol = "tcp" }]
    # Liveness only: a failing /health restarts the container. Readiness is the ALB's job.
    healthCheck = each.key == "api" ? {
      command     = ["CMD-SHELL", "python -c \"import urllib.request; urllib.request.urlopen('http://localhost:8000/health')\""]
      interval    = 15
      timeout     = 5
      retries     = 3
      startPeriod = 30
    } : null
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.app[each.key].name
        awslogs-region        = var.region
        awslogs-stream-prefix = each.key
      }
    }
  }])
}

# One-off task run by each deploy: migrations, then let the agent role log in.
resource "aws_ecs_task_definition" "migrate" {
  family                   = "${var.project}-migrate"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task["worker"].arn
  container_definitions = jsonencode([{
    name        = "migrate"
    image       = local.image
    command     = ["sh", "-c", "alembic upgrade head && python -m rushline.ops agent-login"]
    essential   = true
    environment = local.common_env
    secrets = concat(local.common_secrets, [
      local.openai_key, # for a one-off seed run (command override)
      { name = "RUSHLINE_AGENT_DATABASE_PASSWORD", valueFrom = "${local.app_secret}:AGENT_DB_PASSWORD::" },
    ])
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.app["migrate"].name
        awslogs-region        = var.region
        awslogs-stream-prefix = "migrate"
      }
    }
  }])
}

resource "aws_ecs_service" "role" {
  for_each               = local.roles
  name                   = each.key
  cluster                = aws_ecs_cluster.main.id
  task_definition        = aws_ecs_task_definition.role[each.key].arn
  desired_count          = 1
  launch_type            = "FARGATE"
  enable_execute_command = false
  # Deploys replace tasks one at a time; a failed deploy rolls back by itself.
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  network_configuration {
    subnets          = aws_subnet.public[*].id
    security_groups  = [aws_security_group.task[each.key].id]
    assign_public_ip = true # no NAT: this is how tasks reach ECR and OpenAI
  }
  service_connect_configuration {
    enabled   = true
    namespace = aws_service_discovery_http_namespace.main.arn
    dynamic "service" {
      for_each = each.value.port == null ? [] : [each.value.port]
      content {
        port_name = each.key
        client_alias {
          port     = service.value
          dns_name = each.key
        }
      }
    }
  }
  dynamic "load_balancer" {
    for_each = each.key == "api" ? [1] : []
    content {
      target_group_arn = aws_lb_target_group.api.arn
      container_name   = "api"
      container_port   = 8000
    }
  }
  health_check_grace_period_seconds = each.key == "api" ? 60 : null
  lifecycle { ignore_changes = [task_definition] } # deploys register new revisions
  depends_on = [aws_lb_listener.http]
}
