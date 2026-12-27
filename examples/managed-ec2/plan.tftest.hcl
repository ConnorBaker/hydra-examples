mock_provider "aws" {
  mock_data "aws_availability_zones" {
    defaults = { names = ["us-east-2a", "us-east-2b"] }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"Service\":\"ec2.amazonaws.com\"},\"Action\":\"sts:AssumeRole\"}]}" }
  }
  mock_resource "aws_lb" {
    defaults = { arn = "arn:aws:elasticloadbalancing:us-east-2:123456789012:loadbalancer/app/mock/0000000000000000" }
  }
  mock_resource "aws_lb_target_group" {
    defaults = { arn = "arn:aws:elasticloadbalancing:us-east-2:123456789012:targetgroup/mock/0000000000000000" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/mock" }
  }
  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:us-east-2:123456789012:function:mock" }
  }
  mock_resource "aws_route53_record" {
    defaults = { fqdn = "hydra.example.invalid." }
  }
  mock_resource "aws_sqs_queue" {
    defaults = { arn = "arn:aws:sqs:us-east-2:123456789012:mock" }
  }
  mock_resource "aws_db_instance" {
    defaults = {
      master_user_secret = [{
        secret_arn    = "arn:aws:secretsmanager:us-east-2:123456789012:secret:mock"
        secret_status = "active"
        kms_key_id    = "arn:aws:kms:us-east-2:123456789012:key/00000000-0000-0000-0000-000000000000"
      }]
    }
  }
}

variables {
  static_fleet    = jsondecode(file("example.tfvars.json")).static_fleet
  ssh_public_key  = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAII3HyM8AJ1OFj0dHKk7aE93WlAsKTPOGn5kAhyxnoR8b fixture"
  nixos_ami_id    = "ami-00000000000000001"
  hydra_hostname  = "hydra.example.invalid"
  certificate_arn = "arn:aws:acm:us-east-2:123456789012:certificate/00000000-0000-0000-0000-000000000000"
}

run "managed_ec2" {
  command = plan
  variables {
    shared_evaluation = true
    fleet_history     = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }

  override_resource {
    target = aws_sqs_queue.dead_letter
    values = { arn = "arn:aws:sqs:us-east-2:123456789012:dead-letter" }
  }

  assert {
    condition = (
      !contains(keys(output.deployment), "execution") &&
      output.deployment.warm_workers == 1 &&
      output.deployment.static_fleet == var.static_fleet && output.deployment.shared_evaluation &&
      length(output.deployment.nodes) == 9 &&
      length(module.network.private_route_table_ids) == 2 &&
      module.postgres.multi_az &&
      module.https_ingress.target_count == 3 &&
      module.binary_cache.protection.block_public_policy &&
      aws_lambda_event_source_mapping.triggers.enabled &&
      aws_lambda_event_source_mapping.triggers.batch_size == 3 &&
      aws_lambda_function.delivery.handler == "grouped.handler" &&
      toset(keys(aws_lambda_function.delivery.environment[0].variables)) == toset(["JOBSETS", "FLEET_HISTORY"]) &&
      aws_lambda_function.delivery.environment[0].variables["JOBSETS"] == "https://hydra.example.invalid/api/v1/jobsets/demo" &&
      aws_lambda_function.delivery.environment[0].variables["FLEET_HISTORY"] == var.fleet_history &&
      contains(aws_lambda_event_source_mapping.triggers.function_response_types, "ReportBatchItemFailures") &&
      aws_sqs_queue.triggers.visibility_timeout_seconds >= 6 * aws_lambda_function.delivery.timeout
    )
    error_message = "Expected Multi-AZ RDS, three control targets, protected S3 cache, and retryable SQS/Lambda delivery."
  }
  assert {
    condition = (
      jsondecode(aws_sqs_queue.triggers.redrive_policy).maxReceiveCount == 5 &&
      jsondecode(aws_sqs_queue.triggers.redrive_policy).deadLetterTargetArn == aws_sqs_queue.dead_letter.arn &&
      aws_sqs_queue.triggers.arn != aws_sqs_queue.dead_letter.arn &&
      jsondecode(aws_sqs_queue_redrive_allow_policy.dead_letter.redrive_allow_policy).redrivePermission == "byQueue" &&
      jsondecode(aws_sqs_queue_redrive_allow_policy.dead_letter.redrive_allow_policy).sourceQueueArns == [aws_sqs_queue.triggers.arn] &&
      aws_sqs_queue.dead_letter.message_retention_seconds > aws_sqs_queue.triggers.message_retention_seconds
    )
    error_message = "Expect the delivery queue alone to redrive to the longer-lived DLQ after five failed receives."
  }
}

run "static_direct" {
  command = plan
  variables {
    name = "hydra-preview"
    static_fleet = {
      control   = { count = 2, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 2, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 2, instance_type = "c7i.2xlarge", disk_gib = 200 }
    }
  }
  assert {
    condition = (
      !can(output.deployment.shared_evaluation) &&
      module.https_ingress.target_count == 0 &&
      output.deployment.nodes.evaluator1.lane == "a" && output.deployment.nodes.evaluator1.ip == "10.42.0.50" &&
      output.deployment.nodes.evaluator2.lane == "b" && output.deployment.nodes.evaluator2.ip == "10.42.1.51"
    )
    error_message = "Two direct listeners must preserve their original names, lanes and private addresses."
  }
}

run "static_small" {
  command = plan
  variables {
    name              = "hydra-preview"
    shared_evaluation = true
    static_fleet = {
      control   = { count = 2, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 4, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 2, instance_type = "c7i.2xlarge", disk_gib = 200 }
    }
  }
  assert {
    condition = (
      !contains(keys(output.deployment), "execution") && output.deployment.shared_evaluation == true &&
      length(output.deployment.nodes) == 8 &&
      module.https_ingress.target_count == 0 &&
      output.deployment.nodes.worker1.slot == "worker-a" &&
      output.deployment.nodes.worker2.slot == "worker-b" &&
      output.deployment.nodes.evaluator1.az != output.deployment.nodes.evaluator2.az &&
      output.deployment.nodes.evaluator1.az != output.deployment.nodes.evaluator3.az &&
      output.deployment.nodes.evaluator2.az != output.deployment.nodes.evaluator4.az &&
      output.deployment.nodes.evaluator3.lane == "a" && output.deployment.nodes.evaluator3.ip == "10.42.1.52" &&
      output.deployment.nodes.evaluator4.lane == "b" && output.deployment.nodes.evaluator4.ip == "10.42.0.53" &&
      output.deployment.nodes.control1.ip == "10.42.0.40" &&
      output.deployment.nodes.worker1.ip == "10.42.0.60" &&
      aws_lambda_function.delivery.handler == "grouped.handler" &&
      aws_lambda_function.delivery.environment[0].variables["JOBSETS"] == "https://hydra.example.invalid/api/v1/jobsets/demo" &&
      module.postgres.multi_az && !aws_lambda_event_source_mapping.triggers.enabled
    )
    error_message = "Expected isolated grouped machines, control-only ALB targets and stable AZ-spread routes."
  }
}

run "static_services" {
  command = plan
  variables {
    name              = "hydra-preview"
    shared_evaluation = jsondecode(file("example.tfvars.json")).shared_evaluation
    warm_workers      = jsondecode(file("example.tfvars.json")).warm_workers
  }
  assert {
    condition = (
      var.static_fleet.control.count == 3 && var.static_fleet.evaluator.count == 4 && var.static_fleet.worker.count == 2 &&
      sum([for role in var.static_fleet : role.disk_gib * role.count]) == 776 &&
      !contains(keys(output.deployment), "execution") && output.deployment.shared_evaluation == true &&
      length(output.deployment.nodes) == 9 &&
      module.https_ingress.target_count == 0 &&
      output.deployment.nodes.control1.az != output.deployment.nodes.control2.az &&
      output.deployment.nodes.control3.role == "control" &&
      output.deployment.nodes.evaluator1.az != output.deployment.nodes.evaluator3.az &&
      output.deployment.nodes.evaluator2.az != output.deployment.nodes.evaluator4.az &&
      output.deployment.nodes.worker2.slot == "worker-b" &&
      output.deployment.warm_workers == 1 && !aws_lambda_event_source_mapping.triggers.enabled &&
      aws_lambda_function.delivery.environment[0].variables["FLEET_HISTORY"] == "inactive"
    )
    error_message = "Expected an isolated third controller and replicated journal listeners with ingress disabled."
  }
}

run "static_large" {
  command = plan
  variables {
    name = "hydra-preview"
    static_fleet = {
      control   = { count = 3, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 4, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 12, instance_type = "c7i.2xlarge", disk_gib = 200 }
    }
  }
  assert {
    condition = (
      !contains(keys(output.deployment), "execution") && !can(output.deployment.shared_evaluation) &&
      length(output.deployment.nodes) == 19 &&
      module.https_ingress.target_count == 0 &&
      output.deployment.nodes.worker1.slot == "worker-a" &&
      output.deployment.nodes.worker2.slot == "worker-b" &&
      output.deployment.nodes.evaluator1.az != output.deployment.nodes.evaluator2.az &&
      output.deployment.nodes.evaluator1.az != output.deployment.nodes.evaluator3.az &&
      output.deployment.nodes.evaluator2.az != output.deployment.nodes.evaluator4.az &&
      output.deployment.nodes.control1.ip == "10.42.0.40" &&
      output.deployment.nodes.worker1.ip == "10.42.0.60" &&
      aws_lambda_function.delivery.handler == "grouped.handler" &&
      aws_lambda_function.delivery.environment[0].variables["JOBSETS"] == "https://hydra.example.invalid/api/v1/jobsets/demo" &&
      module.postgres.multi_az && !aws_lambda_event_source_mapping.triggers.enabled
    )
    error_message = "Expected isolated grouped machines, control-only ALB targets and stable AZ-spread routes."
  }
}

run "static_unknown_role" {
  command = plan
  variables {
    name = "hydra-preview"
    static_fleet = {
      control   = { count = 2, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 2, instance_type = "r7i.large", disk_gib = 64 }
      builder   = { count = 2, instance_type = "c7i.2xlarge", disk_gib = 200 }
    }
  }
  expect_failures = [var.static_fleet]
}

run "activated_group" {
  command = plan
  variables {
    fleet_history = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    name          = "hydra-preview"
    static_fleet = {
      control   = { count = 2, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 4, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 2, instance_type = "c7i.2xlarge", disk_gib = 200 }
    }
  }
  assert {
    condition = (
      !contains(keys(output.deployment), "execution") &&
      length(output.deployment.nodes) == 8 &&
      module.https_ingress.target_count == 2 &&
      output.deployment.nodes.worker1.slot == "worker-a" &&
      output.deployment.nodes.worker2.slot == "worker-b" &&
      output.deployment.nodes.evaluator1.az != output.deployment.nodes.evaluator2.az &&
      output.deployment.nodes.evaluator1.az != output.deployment.nodes.evaluator3.az &&
      output.deployment.nodes.evaluator2.az != output.deployment.nodes.evaluator4.az &&
      output.deployment.nodes.control1.ip == "10.42.0.40" &&
      output.deployment.nodes.worker1.ip == "10.42.0.60" &&
      aws_lambda_function.delivery.handler == "grouped.handler" &&
      aws_lambda_function.delivery.environment[0].variables["JOBSETS"] == "https://hydra.example.invalid/api/v1/jobsets/demo" &&
      module.postgres.multi_az && aws_lambda_event_source_mapping.triggers.enabled &&
      aws_lambda_function.delivery.environment[0].variables["FLEET_HISTORY"] == var.fleet_history
    )
    error_message = "Expected isolated grouped machines, control-only ALB targets and stable AZ-spread routes."
  }
}

run "reject_null_layout" {
  command = plan
  variables {
    static_fleet = null
  }
  expect_failures = [var.static_fleet]
}

run "reject_disabled_layout" {
  command = plan
  variables {
    static_fleet = false
  }
  expect_failures = [var.static_fleet]
}

run "reject_fixed_roles" {
  command = plan
  variables {
    static_fleet = {
      frontend  = { count = 2, instance_type = "m7i.large", disk_gib = 40 }
      execution = { count = 1, instance_type = "m7i.xlarge", disk_gib = 100 }
    }
  }
  expect_failures = [var.static_fleet]
}

run "reject_coerced_count" {
  command = plan
  variables {
    static_fleet = {
      control   = { count = 3, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 4, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = "2", instance_type = "c7i.2xlarge", disk_gib = 200 }
    }
  }
  expect_failures = [var.static_fleet]
}

run "reject_shared_evaluation_on_fixed" {
  command = plan
  variables {
    static_fleet      = null
    shared_evaluation = true
  }
  expect_failures = [var.static_fleet]
}

run "reject_history_on_fixed" {
  command = plan
  variables {
    static_fleet  = null
    fleet_history = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }
  expect_failures = [var.static_fleet]
}

run "reject_invalid_history" {
  command = plan
  variables {
    fleet_history = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
  }
  expect_failures = [var.fleet_history]
}

run "reject_floor_above_ceiling" {
  command = plan
  variables {
    warm_workers = 3
    static_fleet = {
      control   = { count = 2, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 2, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 2, instance_type = "c7i.2xlarge", disk_gib = 200 }
    }
  }
  expect_failures = [output.deployment]
}
