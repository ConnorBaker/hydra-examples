locals {
  # Exercise the same delivery limits in the offline controller-loss drill.
  trigger_queue = jsondecode(file("${path.module}/queue-policy.json"))
}

resource "aws_sqs_queue" "dead_letter" {
  name                      = "${var.name}-trigger-dlq"
  sqs_managed_sse_enabled   = true
  message_retention_seconds = 1209600
}

resource "aws_sqs_queue" "triggers" {
  name                       = "${var.name}-triggers"
  sqs_managed_sse_enabled    = true
  visibility_timeout_seconds = 180
  message_retention_seconds  = 345600
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dead_letter.arn
    maxReceiveCount     = local.trigger_queue.maxReceiveCount
  })
}

resource "aws_sqs_queue_redrive_allow_policy" "dead_letter" {
  queue_url = aws_sqs_queue.dead_letter.url
  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.triggers.arn]
  })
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

resource "aws_iam_role" "delivery" {
  name               = "${var.name}-trigger"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_cloudwatch_log_group" "delivery" {
  name              = "/aws/lambda/${var.name}-trigger"
  retention_in_days = 14
}

resource "aws_iam_role_policy" "delivery" {
  name = "trigger"
  role = aws_iam_role.delivery.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
        Resource = [aws_sqs_queue.triggers.arn]
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = ["${aws_cloudwatch_log_group.delivery.arn}:*"]
      },
      {
        Effect = "Allow"
        Action = [
          "ec2:CreateNetworkInterface", "ec2:DescribeNetworkInterfaces", "ec2:DescribeSubnets",
          "ec2:DeleteNetworkInterface", "ec2:AssignPrivateIpAddresses", "ec2:UnassignPrivateIpAddresses"
        ]
        Resource = "*"
      }
    ]
  })
}

data "archive_file" "delivery" {
  type = "zip"
  source {
    content  = file("${path.module}/lambda/trigger.py")
    filename = "trigger.py"
  }
  source {
    content  = file("${path.module}/grouped.py")
    filename = "grouped.py"
  }
  output_path = "${path.module}/.hydra-trigger.zip"
}

resource "aws_lambda_function" "delivery" {
  function_name    = "${var.name}-trigger"
  role             = aws_iam_role.delivery.arn
  runtime          = "python3.13"
  handler          = var.static_fleet == null ? "trigger.handler" : "grouped.handler"
  filename         = data.archive_file.delivery.output_path
  source_code_hash = data.archive_file.delivery.output_base64sha256
  timeout          = 30

  environment {
    variables = var.static_fleet == null ? tomap({
      TRIGGER_URL = "https://${module.https_ingress.hostname}/api/v1/jobsets/demo/hello/trigger"
      }) : tomap({
      JOBSETS       = "https://${module.https_ingress.hostname}/api/v1/jobsets/demo"
      FLEET_HISTORY = var.fleet_history == null ? "inactive" : var.fleet_history
    })
  }

  vpc_config {
    security_group_ids = [module.hosts.security_group_ids["delivery"]]
    subnet_ids         = values(module.network.private_subnet_ids)
  }

  depends_on = [aws_iam_role_policy.delivery]
}

resource "aws_lambda_event_source_mapping" "triggers" {
  # A new grouped deployment must pass a canary before consuming any queue.
  enabled                 = var.static_fleet == null || var.fleet_history != null
  event_source_arn        = aws_sqs_queue.triggers.arn
  function_name           = aws_lambda_function.delivery.arn
  batch_size              = local.trigger_queue.batchSize
  function_response_types = ["ReportBatchItemFailures"]
  scaling_config {
    maximum_concurrency = 4
  }
}
