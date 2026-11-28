# EventBridge Scheduler rather than a Events rule: only Scheduler accepts an
# IANA timezone.

resource "aws_sqs_queue" "scheduler_dlq" {
  name                      = "mint-scheduler-dlq"
  message_retention_seconds = 1209600 # 14 days
}

resource "aws_scheduler_schedule" "daily" {
  name        = "mint-daily"
  group_name  = "default"
  state       = var.schedule_enabled ? "ENABLED" : "DISABLED"
  description = "Daily Mint run; the app itself skips non-session days"

  flexible_time_window {
    mode = "OFF"
  }

  schedule_expression          = "cron(0 19 * * ? *)"
  schedule_expression_timezone = local.timezone

  target {
    arn      = aws_ecs_cluster.mint.arn
    role_arn = aws_iam_role.scheduler.arn

    ecs_parameters {
      task_definition_arn = aws_ecs_task_definition.mint.arn
      launch_type         = "FARGATE"
      task_count          = 1

      network_configuration {
        subnets          = [for s in aws_subnet.public : s.id]
        security_groups  = [aws_security_group.task.id]
        assign_public_ip = true
      }
    }

    # Retries the RunTask API call, not a task that ran and failed.
    retry_policy {
      maximum_event_age_in_seconds = 3600
      maximum_retry_attempts       = 2
    }

    dead_letter_config {
      arn = aws_sqs_queue.scheduler_dlq.arn
    }
  }
}

data "aws_iam_policy_document" "scheduler_dlq" {
  statement {
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.scheduler_dlq.arn]
    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_sqs_queue_policy" "scheduler_dlq" {
  queue_url = aws_sqs_queue.scheduler_dlq.id
  policy    = data.aws_iam_policy_document.scheduler_dlq.json
}
