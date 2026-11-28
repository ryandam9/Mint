data "aws_iam_policy_document" "ecs_tasks_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

# ------------------------------------------------------------ execution role
# Used by the ECS agent: pulls the image, writes logs, injects SSM secrets.

resource "aws_iam_role" "execution" {
  name               = "mint-task-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

data "aws_kms_alias" "ssm" {
  name = "alias/aws/ssm"
}

data "aws_iam_policy_document" "execution_secrets" {
  statement {
    sid       = "ReadMintParameters"
    actions   = ["ssm:GetParameters"]
    resources = ["arn:aws:ssm:${var.region}:${local.account_id}:parameter/mint/*"]
  }

  statement {
    sid       = "DecryptWithAwsManagedSsmKey"
    actions   = ["kms:Decrypt"]
    resources = [data.aws_kms_alias.ssm.target_key_arn]
  }
}

resource "aws_iam_role_policy" "execution_secrets" {
  name   = "read-mint-parameters"
  role   = aws_iam_role.execution.id
  policy = data.aws_iam_policy_document.execution_secrets.json
}

# ----------------------------------------------------------------- task role
# The identity the pipeline itself uses.

resource "aws_iam_role" "task" {
  name               = "mint-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

data "aws_iam_policy_document" "task" {
  statement {
    sid       = "ReadWriteData"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.data.arn}/*"]
  }

  # Lock release / --force-unlock (runs/*) and the run's own snapshot pruning
  # (snapshots/*). Versioning keeps deleted objects recoverable for 30 days.
  statement {
    sid     = "DeleteRunLocksAndOldSnapshots"
    actions = ["s3:DeleteObject"]
    resources = [
      "${aws_s3_bucket.data.arn}/runs/*",
      "${aws_s3_bucket.data.arn}/snapshots/*",
    ]
  }

  statement {
    sid       = "ListData"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.data.arn]
  }

  statement {
    sid     = "SendReport"
    actions = ["ses:SendEmail", "ses:SendRawEmail"]
    # In the SES sandbox, SendEmail is also authorised against the recipient
    # identity, so both are listed.
    resources = [
      aws_sesv2_email_identity.sender.arn,
      aws_sesv2_email_identity.recipient.arn,
    ]
  }
}

resource "aws_iam_role_policy" "task" {
  name   = "mint-data-and-email"
  role   = aws_iam_role.task.id
  policy = data.aws_iam_policy_document.task.json
}

# ------------------------------------------------------------ scheduler role
# Assumed by EventBridge Scheduler to launch the task.

data "aws_iam_policy_document" "scheduler_assume" {
  statement {
    actions = ["sts:AssumeRole"]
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

resource "aws_iam_role" "scheduler" {
  name               = "mint-scheduler"
  assume_role_policy = data.aws_iam_policy_document.scheduler_assume.json
}

data "aws_iam_policy_document" "scheduler" {
  statement {
    sid     = "RunTheTask"
    actions = ["ecs:RunTask"]
    # Family wildcard so a new revision does not need the policy reissued.
    resources = ["arn:aws:ecs:${var.region}:${local.account_id}:task-definition/${local.task_family}:*"]
    condition {
      test     = "ArnLike"
      variable = "ecs:cluster"
      values   = [aws_ecs_cluster.mint.arn]
    }
  }

  statement {
    sid     = "PassTheTaskRoles"
    actions = ["iam:PassRole"]
    resources = [
      aws_iam_role.execution.arn,
      aws_iam_role.task.arn,
    ]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["ecs-tasks.amazonaws.com"]
    }
  }

  # Scheduler delivers failed invocations to the DLQ with this role.
  statement {
    sid       = "SendToDlq"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.scheduler_dlq.arn]
  }
}

resource "aws_iam_role_policy" "scheduler" {
  name   = "run-mint-task"
  role   = aws_iam_role.scheduler.id
  policy = data.aws_iam_policy_document.scheduler.json
}
