resource "aws_ecs_cluster" "mint" {
  name = "mint"
}

resource "aws_cloudwatch_log_group" "mint" {
  name              = "/ecs/mint"
  retention_in_days = 30
}

resource "aws_ecs_task_definition" "mint" {
  family                   = local.task_family
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 2048
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn

  runtime_platform {
    operating_system_family = "LINUX"
    # An arm64 image fails at start with an exec format error; deploy.sh
    # builds linux/amd64.
    cpu_architecture = "X86_64"
  }

  container_definitions = jsonencode([{
    name      = "mint"
    image     = "${aws_ecr_repository.mint.repository_url}:${var.image_tag}"
    essential = true

    # The image entrypoint is `mint`; this supplies its subcommand.
    command = ["run"]

    environment = [
      { name = "MINT_BUCKET", value = aws_s3_bucket.data.id },
      { name = "MINT_REGION", value = var.region },
      { name = "MINT_EMAIL_FROM", value = "Mint <mint@${var.notify_domain}>" },
      { name = "MINT_EMAIL_TO", value = var.report_email },
      { name = "MINT_GITHUB_REPO", value = var.github_repo },
      { name = "MINT_GITHUB_REF", value = var.github_ref },
      { name = "TZ", value = "UTC" },
    ]

    # Created by hand (never in Terraform state). /mint/anthropic_api_key is
    # added in Plan 3: a referenced-but-missing parameter stops the task from
    # starting, so it must not be listed before it exists.
    secrets = [
      {
        name      = "MINT_GITHUB_TOKEN"
        valueFrom = "arn:aws:ssm:${var.region}:${local.account_id}:parameter/mint/github_token"
      },
    ]

    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.mint.name
        awslogs-region        = var.region
        awslogs-stream-prefix = "ecs"
      }
    }
  }])
}
