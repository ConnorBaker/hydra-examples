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
  static_fleet    = jsondecode(file("example.tfvars.json")).static_fleet
  ssh_public_key  = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAII3HyM8AJ1OFj0dHKk7aE93WlAsKTPOGn5kAhyxnoR8b fixture"
  nixos_ami_id    = "ami-00000000000000001"
  hydra_hostname  = "hydra.example.invalid"
  certificate_arn = "arn:aws:acm:us-east-2:123456789012:certificate/00000000-0000-0000-0000-000000000000"
}

run "nixos_ha" {
  command = plan
  variables {
    shared_evaluation = true
    fleet_history     = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }

  assert {
    condition = (
      !contains(keys(output.deployment), "receiver_ipv4") &&
      !contains(keys(output.deployment), "execution") &&
      output.deployment.static_fleet == var.static_fleet && output.deployment.shared_evaluation &&
      length(output.deployment.nodes) == 12 &&
      length(module.network.private_route_table_ids) == 3 &&
      module.https_ingress.target_count == 3 &&
      output.deployment.writer == "writer.hydra.internal" &&
      module.binary_cache.protection.versioning == "Enabled" &&
      module.binary_cache.protection.block_public_policy
    )
    error_message = "Expected a private three-AZ Patroni fleet, three control targets, and a protected S3 cache."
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
    shared_evaluation = jsondecode(file("example.tfvars.json")).shared_evaluation
  }
  assert {
    condition = (
      var.static_fleet.control.count == 3 && var.static_fleet.evaluator.count == 4 && var.static_fleet.worker.count == 2 &&
      sum([for role in var.static_fleet : role.disk_gib * role.count]) == 776 &&
      !contains(keys(output.deployment), "receiver_ipv4") &&
      !contains(keys(output.deployment), "execution") && output.deployment.shared_evaluation == true &&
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

run "static_receiver" {
  command = plan
  variables {
    name              = "hydra-preview"
    shared_evaluation = true
    receiver_ipv4     = "10.42.1.200"
  }
  assert {
    condition = (
      output.deployment.receiver_ipv4 == var.receiver_ipv4 &&
      output.deployment.shared_evaluation && output.deployment.static_fleet == var.static_fleet &&
      length(output.deployment.nodes) == 12 &&
      alltrue([for node in output.deployment.nodes : node.role != "receiver" && node.ip != var.receiver_ipv4]) &&
      module.https_ingress.target_count == 0
    )
    error_message = "A receiver is a database client only, not a new fleet host or ingress target."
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
      !contains(keys(output.deployment), "execution") &&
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

run "reject_receiver_public_ip" {
  command = plan
  variables {
    receiver_ipv4 = "203.0.113.20"
  }
  expect_failures = [var.receiver_ipv4]
}

run "reject_receiver_outside_private_subnets" {
  command = plan
  variables {
    receiver_ipv4 = "10.42.3.20"
  }
  expect_failures = [var.receiver_ipv4]
}

run "reject_receiver_noncanonical" {
  command = plan
  variables {
    receiver_ipv4 = "10.42.1.020"
  }
  expect_failures = [var.receiver_ipv4]
}

run "reject_receiver_reserved" {
  command = plan
  variables {
    receiver_ipv4 = "10.42.2.3"
  }
  expect_failures = [var.receiver_ipv4]
}

run "reject_receiver_broadcast" {
  command = plan
  variables {
    receiver_ipv4 = "10.42.0.255"
  }
  expect_failures = [var.receiver_ipv4]
}

run "reject_receiver_virtual_ip" {
  command = plan
  variables {
    receiver_ipv4 = "10.42.0.99"
  }
  expect_failures = [var.receiver_ipv4]
}

run "reject_receiver_control" {
  command = plan
  variables {
    receiver_ipv4 = "10.42.0.40"
  }
  expect_failures = [output.deployment]
}

run "reject_receiver_database" {
  command = plan
  variables {
    receiver_ipv4 = "10.42.2.30"
  }
  expect_failures = [output.deployment]
}
