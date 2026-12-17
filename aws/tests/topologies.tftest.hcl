mock_provider "aws" {
  mock_data "aws_ec2_instance_type" {
    defaults = {
      default_vcpus           = 4
      memory_size             = 16384
      supported_architectures = ["x86_64"]
    }
  }

  mock_data "aws_availability_zones" {
    defaults = {
      names = ["us-east-2a", "us-east-2b", "us-east-2c"]
    }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"Service\":\"ec2.amazonaws.com\"},\"Action\":\"sts:AssumeRole\"}]}"
    }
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
  mock_resource "aws_eks_node_group" {
    defaults = {
      resources = [{ autoscaling_groups = [{ name = "mock-builder-asg" }], remote_access_security_group_id = "" }]
    }
  }
  mock_resource "aws_launch_template" {
    defaults = { id = "lt-00000000000000001", latest_version = 1 }
  }
}

variables {
  ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAII3HyM8AJ1OFj0dHKk7aE93WlAsKTPOGn5kAhyxnoR8b fixture"
  nixos_ami_id   = "ami-00000000000000001"
}

run "nixos_ha" {
  command = plan
  variables {
    deployment      = "nixos-ha"
    hydra_hostname  = "hydra.example.invalid"
    certificate_arn = "arn:aws:acm:us-east-2:123456789012:certificate/00000000-0000-0000-0000-000000000000"
  }

  assert {
    condition = (
      length(aws_instance.nixos) == 6 &&
      length(module.network.private_route_table_ids) == 3 &&
      module.https_ingress[0].target_count == 2 &&
      length(module.postgres) == 0 &&
      output.deployment.writer == "writer.hydra.internal" &&
      module.binary_cache.protection.versioning == "Enabled" &&
      aws_iam_role_policy.cache_writer.role == aws_iam_role.execution[0].name &&
      aws_instance.nixos["execution"].iam_instance_profile == aws_iam_instance_profile.execution[0].name &&
      aws_instance.nixos["front1"].iam_instance_profile == aws_iam_instance_profile.nixos[0].name
    )
    error_message = "Expected the private three-AZ Patroni fleet and two ALB targets."
  }
}

run "eks" {
  command = plan
  variables {
    deployment              = "eks"
    eks_admin_principal_arn = "arn:aws:iam::123456789012:role/operator"
  }

  assert {
    condition = (
      length(aws_instance.nixos) == 1 &&
      length(aws_eks_node_group.hydra) == 2 &&
      length(module.https_ingress) == 0 &&
      module.postgres[0].multi_az &&
      module.binary_cache.protection.block_public_policy &&
      aws_iam_role_policy.cache_writer.role == aws_iam_role.execution[0].name &&
      aws_eks_cluster.hydra[0].vpc_config[0].endpoint_private_access &&
      !aws_eks_cluster.hydra[0].vpc_config[0].endpoint_public_access
    )
    error_message = "Expected EKS node groups in two AZs, a private Kubernetes API, and Multi-AZ RDS."
  }
}

run "managed" {
  command = plan
  variables {
    deployment      = "managed"
    hydra_hostname  = "hydra.example.invalid"
    certificate_arn = "arn:aws:acm:us-east-2:123456789012:certificate/00000000-0000-0000-0000-000000000000"
  }

  assert {
    condition = (
      length(aws_instance.nixos) == 3 &&
      length(aws_eks_cluster.hydra) == 0 &&
      module.postgres[0].multi_az &&
      module.binary_cache.protection.block_public_policy &&
      aws_iam_role_policy.cache_writer.role == aws_iam_role.execution[0].name &&
      contains(aws_lambda_event_source_mapping.triggers[0].function_response_types, "ReportBatchItemFailures") &&
      aws_sqs_queue.triggers[0].visibility_timeout_seconds >= 6 * aws_lambda_function.delivery[0].timeout
    )
    error_message = "Expected a Multi-AZ database and retryable SQS delivery with per-message failures."
  }
}

run "eks_fleet" {
  command = plan
  variables {
    deployment              = "eks-fleet"
    eks_admin_principal_arn = "arn:aws:iam::123456789012:role/operator"
  }

  override_resource {
    target = module.network.aws_subnet.private["0"]
    values = { id = "subnet-00000000000000001" }
  }

  override_resource {
    target = module.network.aws_subnet.private["1"]
    values = { id = "subnet-00000000000000002" }
  }

  assert {
    condition = (
      length(aws_instance.nixos) == 0 &&
      length(module.postgres) == 0 &&
      length(aws_eks_node_group.hydra) == 2 &&
      aws_eks_node_group.builder["worker-a"].scaling_config[0].min_size == 1 &&
      aws_eks_node_group.builder["worker-b"].scaling_config[0].min_size == 0 &&
      aws_eks_node_group.builder["worker-a"].capacity_type == "ON_DEMAND" &&
      aws_eks_node_group.builder["worker-b"].capacity_type == "SPOT" &&
      length(aws_eks_node_group.builder["worker-b"].instance_types) == 3 &&
      length(aws_eks_node_group.builder["worker-b"].subnet_ids) == 2 &&
      alltrue([for node in aws_eks_node_group.builder : node.scaling_config[0].max_size == 1]) &&
      module.binary_cache.protection.block_public_policy &&
      module.binary_cache.protection.versioning == "Enabled" &&
      aws_iam_role_policy.cache_writer.role == aws_iam_role.fleet["cache"].name
    )
    error_message = "Expected an in-cluster fleet with cold EC2 capacity and a private versioned cache."
  }
}

run "eks_fleet_cold_builders" {
  command = plan
  variables {
    deployment                = "eks-fleet"
    eks_admin_principal_arn   = "arn:aws:iam::123456789012:role/operator"
    fleet_keep_on_demand_warm = false
  }

  assert {
    condition = (
      alltrue([for group in aws_eks_node_group.builder : group.scaling_config[0].desired_size == 0]) &&
      alltrue([for group in aws_eks_node_group.builder : group.scaling_config[0].min_size == 0]) &&
      alltrue([for worker in output.eks_fleet.worker_capacity : worker.min_size == 0]) &&
      alltrue([for group in aws_eks_node_group.hydra : group.scaling_config[0].min_size == 1])
    )
    error_message = "Expected both builder groups to start at zero with a persistent service node in each zone."
  }
}
