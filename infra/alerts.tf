resource "aws_sns_topic" "alerts" {
  name = "mint-alerts"
}

# Confirm the subscription from the email AWS sends on first apply.
resource "aws_sns_topic_subscription" "alert_email" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

data "aws_iam_policy_document" "alerts_topic" {
  statement {
    sid       = "AllowEventBridgePublish"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.alerts.arn]
    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }

  statement {
    sid       = "AllowCloudWatchAlarmsPublish"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.alerts.arn]
    principals {
      type        = "Service"
      identifiers = ["cloudwatch.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_sns_topic_policy" "alerts" {
  arn    = aws_sns_topic.alerts.arn
  policy = data.aws_iam_policy_document.alerts_topic.json
}

# ------------------------------------------------------- task failure rules
# Two rules rather than one `$or` pattern, so each condition reads on its own:
#   1. a container exited non-zero
#   2. the task never started (no container, so no exit code)

locals {
  task_stopped_base = {
    source        = ["aws.ecs"]
    "detail-type" = ["ECS Task State Change"]
  }
  task_stopped_detail = {
    clusterArn = [aws_ecs_cluster.mint.arn]
    lastStatus = ["STOPPED"]
  }
}

resource "aws_cloudwatch_event_rule" "task_failed" {
  name        = "mint-task-failed"
  description = "A Mint container exited with a non-zero code"

  event_pattern = jsonencode(merge(local.task_stopped_base, {
    detail = merge(local.task_stopped_detail, {
      containers = { exitCode = [{ "anything-but" = 0 }] }
    })
  }))
}

resource "aws_cloudwatch_event_rule" "task_failed_to_start" {
  name        = "mint-task-failed-to-start"
  description = "A Mint task could not start (image pull, secret lookup, capacity)"

  event_pattern = jsonencode(merge(local.task_stopped_base, {
    detail = merge(local.task_stopped_detail, {
      stopCode = ["TaskFailedToStart"]
    })
  }))
}

resource "aws_cloudwatch_event_target" "task_failed" {
  for_each = {
    exit_code = aws_cloudwatch_event_rule.task_failed.name
    no_start  = aws_cloudwatch_event_rule.task_failed_to_start.name
  }

  rule      = each.value
  target_id = "alerts"
  arn       = aws_sns_topic.alerts.arn

  input_transformer {
    input_paths = {
      task   = "$.detail.taskArn"
      code   = "$.detail.containers[0].exitCode"
      stop   = "$.detail.stopCode"
      reason = "$.detail.stoppedReason"
    }
    input_template = "\"Mint task stopped abnormally. task=<task> exitCode=<code> stopCode=<stop> reason=<reason>\""
  }
}

# ----------------------------------------------------------- scheduler DLQ

resource "aws_cloudwatch_metric_alarm" "scheduler_dlq" {
  alarm_name          = "mint-scheduler-dlq-not-empty"
  alarm_description   = "Scheduler failed to launch the Mint task and gave up"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.scheduler_dlq.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}
