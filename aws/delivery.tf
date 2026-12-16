resource "aws_sqs_queue" "dead_letter" {
  count                     = local.delivery ? 1 : 0
  name                      = "${var.name}-trigger-dlq"
  sqs_managed_sse_enabled   = true
  message_retention_seconds = 1209600
}

resource "aws_sqs_queue" "triggers" {
  count                      = local.delivery ? 1 : 0
  name                       = "${var.name}-triggers"
  sqs_managed_sse_enabled    = true
  visibility_timeout_seconds = 180
  message_retention_seconds  = 345600
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dead_letter[0].arn
    maxReceiveCount     = 5
  })
}

resource "aws_sqs_queue_redrive_allow_policy" "dead_letter" {
  count     = local.delivery ? 1 : 0
  queue_url = aws_sqs_queue.dead_letter[0].url
  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.triggers[0].arn]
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
  count              = local.delivery ? 1 : 0
  name               = "${var.name}-trigger"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_cloudwatch_log_group" "delivery" {
  count             = local.delivery ? 1 : 0
  name              = "/aws/lambda/${var.name}-trigger"
  retention_in_days = 14
}

resource "aws_iam_role_policy" "delivery" {
  count = local.delivery ? 1 : 0
  name  = "trigger"
  role  = aws_iam_role.delivery[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
        Resource = [aws_sqs_queue.triggers[0].arn]
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = ["${aws_cloudwatch_log_group.delivery[0].arn}:*"]
      },
      {
        Effect = "Allow"
        Action = [
          "ec2:CreateNetworkInterface",
          "ec2:DescribeNetworkInterfaces",
          "ec2:DescribeSubnets",
          "ec2:DeleteNetworkInterface",
          "ec2:AssignPrivateIpAddresses",
          "ec2:UnassignPrivateIpAddresses"
        ]
        Resource = "*"
      }
    ]
  })
}

data "archive_file" "delivery" {
  count       = local.delivery ? 1 : 0
  type        = "zip"
  source_file = "${path.module}/lambda/trigger.py"
  output_path = "${path.module}/.hydra-trigger.zip"
}

resource "aws_lambda_function" "delivery" {
  count            = local.delivery ? 1 : 0
  function_name    = "${var.name}-trigger"
  role             = aws_iam_role.delivery[0].arn
  runtime          = "python3.13"
  handler          = "trigger.handler"
  filename         = data.archive_file.delivery[0].output_path
  source_code_hash = data.archive_file.delivery[0].output_base64sha256
  timeout          = 30

  environment {
    variables = {
      TRIGGER_URL = "https://${trimsuffix(aws_route53_record.hydra[0].fqdn, ".")}/api/v1/jobsets/demo/hello/trigger"
    }
  }

  vpc_config {
    security_group_ids = [aws_security_group.role["delivery"].id]
    subnet_ids         = values(local.private_subnet)
  }

  depends_on = [aws_iam_role_policy.delivery, aws_lb_listener.https]
}

resource "aws_lambda_event_source_mapping" "triggers" {
  count                   = local.delivery ? 1 : 0
  event_source_arn        = aws_sqs_queue.triggers[0].arn
  function_name           = aws_lambda_function.delivery[0].arn
  batch_size              = 3
  function_response_types = ["ReportBatchItemFailures"]

  scaling_config {
    maximum_concurrency = 4
  }
}
