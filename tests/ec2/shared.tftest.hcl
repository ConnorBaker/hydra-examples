# Shared EC2 root contracts; discovered by tofu test from either recipe.
mock_provider "aws" {
  mock_data "aws_availability_zones" {
    defaults = { names = ["us-east-2a", "us-east-2b", "us-east-2c"] }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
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
