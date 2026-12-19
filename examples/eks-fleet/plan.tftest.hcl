mock_provider "aws" {
  mock_data "aws_ec2_instance_type" {
    defaults = { default_vcpus = 4, memory_size = 16384, supported_architectures = ["x86_64"] }
  }
  mock_data "aws_availability_zones" {
    defaults = { names = ["us-east-2a", "us-east-2b"] }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"Service\":\"ec2.amazonaws.com\"},\"Action\":\"sts:AssumeRole\"}]}" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/mock" }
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

run "eks_fleet" {
  command = plan
  variables {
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
      module.postgres.multi_az &&
      length(aws_eks_node_group.service) == 2 &&
      aws_eks_node_group.builder["worker-a"].scaling_config[0].min_size == 1 &&
      aws_eks_node_group.builder["worker-b"].scaling_config[0].min_size == 0 &&
      aws_eks_node_group.builder["worker-a"].capacity_type == "ON_DEMAND" &&
      aws_eks_node_group.builder["worker-b"].capacity_type == "SPOT" &&
      alltrue([for g in aws_eks_node_group.builder : g.launch_template[0].id == aws_launch_template.builder.id]) &&
      module.binary_cache.protection.versioning == "Enabled" &&
      module.binary_cache.protection.block_public_policy &&
      length(aws_eks_pod_identity_association.pod) == 4
    )
    error_message = "Expected Multi-AZ RDS, 2 service node groups, builder launch template, 4 Pod Identity roles, and private S3 cache."
  }
}

run "eks_fleet_cold_builders" {
  command = plan
  variables {
    eks_admin_principal_arn   = "arn:aws:iam::123456789012:role/operator"
    fleet_keep_on_demand_warm = false
  }

  assert {
    condition = (
      alltrue([for g in aws_eks_node_group.builder : g.scaling_config[0].min_size == 0 && g.scaling_config[0].desired_size == 0]) &&
      alltrue([for w in output.eks_fleet.worker_capacity : w.min_size == 0]) &&
      alltrue([for g in aws_eks_node_group.service : g.scaling_config[0].min_size == 1])
    )
    error_message = "Expected both builder groups to start at zero with persistent service nodes."
  }
}

run "eks_fleet_https_ingress" {
  command = plan
  variables {
    eks_admin_principal_arn = "arn:aws:iam::123456789012:role/operator"
    hydra_hostname          = "hydra.example.internal"
    certificate_arn         = "arn:aws:acm:us-east-2:123456789012:certificate/11111111-2222-3333-4444-555555555555"
  }

  assert {
    condition = (
      length(aws_route53_zone.hydra) == 1 &&
      aws_route53_zone.hydra[0].name == "hydra.example.internal" &&
      output.eks_fleet.hostname == "hydra.example.internal" &&
      output.eks_fleet.certificate_arn != null
    )
    error_message = "Expected private Route 53 hosted zone and ingress outputs when hostname and certificate are set."
  }
}

run "eks_fleet_unpaired_ingress_rejected" {
  command = plan
  variables {
    eks_admin_principal_arn = "arn:aws:iam::123456789012:role/operator"
    hydra_hostname          = "hydra.example.internal"
  }
  expect_failures = [aws_route53_zone.hydra, check.ingress_inputs]
}
