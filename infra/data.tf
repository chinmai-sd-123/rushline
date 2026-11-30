resource "aws_db_subnet_group" "main" {
  name       = var.project
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_db_instance" "main" {
  identifier                  = var.project
  engine                      = "postgres"
  engine_version              = "16"
  instance_class              = "db.t4g.micro"
  allocated_storage           = 20
  storage_type                = "gp3"
  db_name                     = var.project
  username                    = var.project
  manage_master_user_password = true # RDS keeps the password in Secrets Manager
  db_subnet_group_name        = aws_db_subnet_group.main.name
  vpc_security_group_ids      = [aws_security_group.db.id]
  publicly_accessible         = false
  backup_retention_period     = 1
  skip_final_snapshot         = true # torn down when idle (design: cost)
  deletion_protection         = false
}

resource "aws_elasticache_subnet_group" "main" {
  name       = var.project
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_elasticache_cluster" "main" {
  cluster_id         = var.project
  engine             = "redis"
  engine_version     = "7.1"
  node_type          = "cache.t4g.micro"
  num_cache_nodes    = 1
  subnet_group_name  = aws_elasticache_subnet_group.main.name
  security_group_ids = [aws_security_group.redis.id]
}

# Agent runs: SQS with a dead-letter queue (design). Visibility matches the worker setting.
resource "aws_sqs_queue" "agent_jobs_dlq" {
  name                      = "${var.project}-agent-jobs-dlq"
  message_retention_seconds = 1209600 # 14 days to look into failures
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "agent_jobs" {
  name                       = "${var.project}-agent-jobs"
  visibility_timeout_seconds = 300
  receive_wait_time_seconds  = 20 # long polling
  sqs_managed_sse_enabled    = true
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.agent_jobs_dlq.arn
    maxReceiveCount     = 5
  })
}

resource "aws_ecr_repository" "app" {
  name                 = var.project
  image_tag_mutability = "MUTABLE"
  force_delete         = true
  image_scanning_configuration { scan_on_push = true }
}

resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last 10 images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
      action       = { type = "expire" }
    }]
  })
}

resource "random_password" "jwt" {
  length  = 48
  special = false
}

resource "random_password" "agent_db" {
  length  = 32
  special = false
}

# App secrets. OPENAI_API_KEY is set by hand after apply; Terraform never sees the real key.
resource "aws_secretsmanager_secret" "app" {
  name                    = "${var.project}/app"
  recovery_window_in_days = 0
}

resource "aws_secretsmanager_secret_version" "app" {
  secret_id = aws_secretsmanager_secret.app.id
  secret_string = jsonencode({
    JWT_SECRET        = random_password.jwt.result
    AGENT_DB_PASSWORD = random_password.agent_db.result
    OPENAI_API_KEY    = "set-me"
  })
  lifecycle { ignore_changes = [secret_string] }
}
