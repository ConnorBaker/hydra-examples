resource "aws_backup_vault" "fleet" {
  count = local.fleet ? 1 : 0
  name  = "${var.name}-state"
}

resource "aws_backup_plan" "fleet" {
  count = local.fleet ? 1 : 0
  name  = "${var.name}-state"

  rule {
    rule_name         = "daily-ebs"
    target_vault_name = aws_backup_vault.fleet[0].name
    schedule          = "cron(0 5 * * ? *)"
    start_window      = 60
    completion_window = 240

    lifecycle {
      delete_after = 14
    }
  }
}

resource "aws_iam_role" "fleet_backup" {
  count = local.fleet ? 1 : 0
  name  = "${var.name}-backup"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "backup.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "fleet_backup" {
  count      = local.fleet ? 1 : 0
  role       = aws_iam_role.fleet_backup[0].name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/service-role/AWSBackupServiceRolePolicyForBackup"
}

resource "aws_backup_selection" "fleet" {
  count        = local.fleet ? 1 : 0
  name         = "hydra-state-volumes"
  iam_role_arn = aws_iam_role.fleet_backup[0].arn
  plan_id      = aws_backup_plan.fleet[0].id
  resources    = ["arn:${data.aws_partition.current.partition}:ec2:${var.region}:*:volume/*"]

  condition {
    string_equals {
      key   = "aws:ResourceTag/HydraFleetState"
      value = var.name
    }
  }

  depends_on = [aws_iam_role_policy_attachment.fleet_backup]
}
