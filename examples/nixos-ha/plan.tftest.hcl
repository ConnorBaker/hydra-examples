mock_provider "aws" {
  mock_data "aws_availability_zones" {
    defaults = { names = ["us-east-2a", "us-east-2b", "us-east-2c"] }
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
}

variables {
  static_fleet    = null
  ssh_public_key  = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAII3HyM8AJ1OFj0dHKk7aE93WlAsKTPOGn5kAhyxnoR8b fixture"
  nixos_ami_id    = "ami-00000000000000001"
  hydra_hostname  = "hydra.example.invalid"
  certificate_arn = "arn:aws:acm:us-east-2:123456789012:certificate/00000000-0000-0000-0000-000000000000"
}

run "nixos_ha" {
  command = plan

  assert {
    condition = (
      output.deployment.execution == "10.42.0.20" &&
      !can(output.deployment.static_fleet) && !can(output.deployment.shared_evaluation) &&
      length(output.deployment.nodes) == 6 &&
      length(module.network.private_route_table_ids) == 3 &&
      module.https_ingress.target_count == 2 &&
      output.deployment.writer == "writer.hydra.internal" &&
      module.binary_cache.protection.versioning == "Enabled" &&
      module.binary_cache.protection.block_public_policy
    )
    error_message = "Expected a private three-AZ Patroni fleet, two ALB targets, and a protected S3 cache."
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
      output.deployment.execution == null && output.deployment.shared_evaluation == true &&
      length(output.deployment.nodes) == 11 &&
      module.https_ingress.target_count == 0 &&
      output.deployment.nodes.worker1.slot == "worker-a" &&
      output.deployment.nodes.worker2.slot == "worker-b" &&
      output.deployment.nodes.evaluator1.az != output.deployment.nodes.evaluator2.az &&
      output.deployment.nodes.evaluator1.az != output.deployment.nodes.evaluator3.az &&
      output.deployment.nodes.evaluator2.az != output.deployment.nodes.evaluator4.az &&
      output.deployment.nodes.evaluator3.lane == "a" && output.deployment.nodes.evaluator3.ip == "10.42.1.52" &&
      output.deployment.nodes.evaluator4.lane == "b" && output.deployment.nodes.evaluator4.ip == "10.42.2.53" &&
      output.deployment.nodes.control1.ip == "10.42.0.40" &&
      output.deployment.nodes.worker1.ip == "10.42.0.60" &&
      output.deployment.nodes.db3.ip == "10.42.2.30"
    )
    error_message = "Expected isolated grouped machines, control-only ALB targets and stable AZ-spread routes."
  }
}

run "static_services" {
  command = plan
  variables {
    name              = "hydra-preview"
    shared_evaluation = true
    static_fleet = {
      control   = { count = 3, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 4, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 2, instance_type = "c7i.2xlarge", disk_gib = 200 }
    }
  }
  assert {
    condition = (
      output.deployment.execution == null && output.deployment.shared_evaluation == true &&
      length(output.deployment.nodes) == 12 &&
      module.https_ingress.target_count == 0 &&
      output.deployment.nodes.control1.az != output.deployment.nodes.control2.az &&
      output.deployment.nodes.control3.role == "control" &&
      output.deployment.nodes.evaluator1.az != output.deployment.nodes.evaluator3.az &&
      output.deployment.nodes.evaluator2.az != output.deployment.nodes.evaluator4.az &&
      output.deployment.nodes.worker2.slot == "worker-b" &&
      output.deployment.nodes.control3.az != output.deployment.nodes.control1.az &&
      output.deployment.nodes.control3.az != output.deployment.nodes.control2.az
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
      output.deployment.execution == null && !can(output.deployment.shared_evaluation) &&
      length(output.deployment.nodes) == 22 &&
      module.https_ingress.target_count == 0 &&
      output.deployment.nodes.worker1.slot == "worker-a" &&
      output.deployment.nodes.worker2.slot == "worker-b" &&
      output.deployment.nodes.evaluator1.az != output.deployment.nodes.evaluator2.az &&
      output.deployment.nodes.evaluator1.az != output.deployment.nodes.evaluator3.az &&
      output.deployment.nodes.evaluator2.az != output.deployment.nodes.evaluator4.az &&
      output.deployment.nodes.control1.ip == "10.42.0.40" &&
      output.deployment.nodes.worker1.ip == "10.42.0.60" &&
      output.deployment.nodes.db3.ip == "10.42.2.30"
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
      output.deployment.execution == null &&
      length(output.deployment.nodes) == 11 &&
      module.https_ingress.target_count == 2 &&
      output.deployment.nodes.worker1.slot == "worker-a" &&
      output.deployment.nodes.worker2.slot == "worker-b" &&
      output.deployment.nodes.evaluator1.az != output.deployment.nodes.evaluator2.az &&
      output.deployment.nodes.evaluator1.az != output.deployment.nodes.evaluator3.az &&
      output.deployment.nodes.evaluator2.az != output.deployment.nodes.evaluator4.az &&
      output.deployment.nodes.control1.ip == "10.42.0.40" &&
      output.deployment.nodes.worker1.ip == "10.42.0.60" &&
      output.deployment.nodes.db3.ip == "10.42.2.30"
    )
    error_message = "Expected isolated grouped machines, control-only ALB targets and stable AZ-spread routes."
  }
}

run "reject_shared_evaluation_on_fixed" {
  command = plan
  variables {
    shared_evaluation = true
  }
  expect_failures = [output.deployment]
}

run "reject_history_on_fixed" {
  command = plan
  variables {
    fleet_history = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }
  expect_failures = [output.deployment]
}
