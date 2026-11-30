resource "aws_security_group" "alb" {
  name   = "${var.project}-alb"
  vpc_id = aws_vpc.main.id
  ingress {
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

# One group per role, so the database and Redis can say exactly who may connect.
resource "aws_security_group" "task" {
  for_each = toset(["api", "worker", "agent", "mockpay"])
  name     = "${var.project}-${each.key}"
  vpc_id   = aws_vpc.main.id
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_vpc_security_group_ingress_rule" "api_from_alb" {
  security_group_id            = aws_security_group.task["api"].id
  referenced_security_group_id = aws_security_group.alb.id
  from_port                    = 8000
  to_port                      = 8000
  ip_protocol                  = "tcp"
}

# The agent calls the REST API like any client, through Service Connect (inside the VPC).
resource "aws_vpc_security_group_ingress_rule" "api_from_agent" {
  security_group_id            = aws_security_group.task["api"].id
  referenced_security_group_id = aws_security_group.task["agent"].id
  from_port                    = 8000
  to_port                      = 8000
  ip_protocol                  = "tcp"
}

resource "aws_vpc_security_group_ingress_rule" "mockpay_from_backend" {
  for_each                     = toset(["api", "worker"])
  security_group_id            = aws_security_group.task["mockpay"].id
  referenced_security_group_id = aws_security_group.task[each.key].id
  from_port                    = 8001
  to_port                      = 8001
  ip_protocol                  = "tcp"
}

resource "aws_security_group" "db" {
  name   = "${var.project}-db"
  vpc_id = aws_vpc.main.id
}

# The agent connects too, but as rushline_agent, which can only use the agent schema.
resource "aws_vpc_security_group_ingress_rule" "db_from_tasks" {
  for_each                     = toset(["api", "worker", "agent"])
  security_group_id            = aws_security_group.db.id
  referenced_security_group_id = aws_security_group.task[each.key].id
  from_port                    = 5432
  to_port                      = 5432
  ip_protocol                  = "tcp"
}

resource "aws_security_group" "redis" {
  name   = "${var.project}-redis"
  vpc_id = aws_vpc.main.id
}

resource "aws_vpc_security_group_ingress_rule" "redis_from_tasks" {
  for_each                     = toset(["api", "worker", "agent"])
  security_group_id            = aws_security_group.redis.id
  referenced_security_group_id = aws_security_group.task[each.key].id
  from_port                    = 6379
  to_port                      = 6379
  ip_protocol                  = "tcp"
}
