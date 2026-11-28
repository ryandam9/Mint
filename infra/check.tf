# Missed-report check: runs after the report is due and alerts if no email was
# accepted on a session day. See infra/lambda/check_delivery.py.

data "archive_file" "check" {
  type        = "zip"
  source_file = "${path.module}/lambda/check_delivery.py"
  output_path = "${path.module}/.build/check_delivery.zip"
}

resource "aws_cloudwatch_log_group" "check" {
  name              = "/aws/lambda/mint-check-delivery"
  retention_in_days = 30
}

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "check" {
  name               = "mint-check-delivery"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "check" {
  statement {
    sid     = "ReadRunRecords"
    actions = ["s3:GetObject"]
    resources = [
      "${aws_s3_bucket.data.arn}/runs/*",
      "${aws_s3_bucket.data.arn}/ref/calendar.json",
    ]
  }

  # Without s3:ListBucket a missing key returns AccessDenied, not NoSuchKey;
  # the handler relies on NoSuchKey for "no record".
  statement {
    sid       = "ListForMissingKeys"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.data.arn]
  }

  statement {
    sid       = "Alert"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.alerts.arn]
  }

  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.check.arn}:*"]
  }
}

resource "aws_iam_role_policy" "check" {
  name   = "mint-check-delivery"
  role   = aws_iam_role.check.id
  policy = data.aws_iam_policy_document.check.json
}

resource "aws_lambda_function" "check" {
  function_name    = "mint-check-delivery"
  role             = aws_iam_role.check.arn
  runtime          = "python3.12"
  handler          = "check_delivery.handler"
  filename         = data.archive_file.check.output_path
  source_code_hash = data.archive_file.check.output_base64sha256
  memory_size      = 128
  timeout          = 30

  environment {
    variables = {
      MINT_BUCKET          = aws_s3_bucket.data.id
      MINT_ALERT_TOPIC_ARN = aws_sns_topic.alerts.arn
    }
  }

  depends_on = [aws_cloudwatch_log_group.check]
}

# Scheduler -> Lambda
data "aws_iam_policy_document" "check_scheduler" {
  statement {
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_function.check.arn]
  }
}

resource "aws_iam_role" "check_scheduler" {
  name               = "mint-check-scheduler"
  assume_role_policy = data.aws_iam_policy_document.scheduler_assume.json
}

resource "aws_iam_role_policy" "check_scheduler" {
  name   = "invoke-mint-check"
  role   = aws_iam_role.check_scheduler.id
  policy = data.aws_iam_policy_document.check_scheduler.json
}

resource "aws_scheduler_schedule" "check" {
  name        = "mint-check"
  group_name  = "default"
  description = "Alert if no report was accepted for the day's session"

  flexible_time_window {
    mode = "OFF"
  }

  schedule_expression          = "cron(30 22 * * ? *)"
  schedule_expression_timezone = local.timezone

  target {
    arn      = aws_lambda_function.check.arn
    role_arn = aws_iam_role.check_scheduler.arn
    input    = jsonencode({})
  }
}
