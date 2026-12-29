mock_provider "aws" {
  mock_data "aws_ec2_instance_type" {
    defaults = { default_vcpus = 8, memory_size = 16384, supported_architectures = ["x86_64"] }
  }
  mock_data "aws_availability_zones" {
    defaults = { names = ["us-east-2a", "us-east-2b"] }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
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

variables {
  eks_admin_principal_arn = "arn:aws:iam::123456789012:role/operator"
}

run "eks_fleet" {
  command = plan
  override_resource {
    target = module.network.aws_subnet.private["0"]
    values = { id = "subnet-00000000000000001" }
  }
  override_resource {
    target = module.network.aws_subnet.private["1"]
    values = { id = "subnet-00000000000000002" }
  }

  assert {
    condition = alltrue([for service, role in { eks = aws_iam_role.eks, ec2 = aws_iam_role.eks_node } :
      jsondecode(role.assume_role_policy) == {
        Version   = "2012-10-17"
        Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "${service}.amazonaws.com" } }]
      }
    ])
    error_message = "Only EKS may assume the cluster role and only EC2 may assume the node role."
  }
  # Inspect the serialized grants, not the locals that construct them.
  assert {
    condition = alltrue([for role in ["alb", "autoscaler"] : alltrue([
      for action in flatten(jsondecode(aws_iam_role_policy.pod[role].policy).Statement[*].Action) : !can(regex("[?*]", action))
    ])])
    error_message = "Controller policies must name explicit actions."
  }
  assert {
    condition = [for s in jsondecode(aws_iam_role_policy.pod["autoscaler"].policy).Statement : s
      if !alltrue([for action in s.Action : can(regex(":(Describe|Get)", action))])] == [{
        Effect = "Allow", Resource = "*", Action = ["autoscaling:SetDesiredCapacity", "autoscaling:TerminateInstanceInAutoScalingGroup"]
        Condition = { StringEquals = {
          "aws:ResourceTag/HydraBuilderGroup"                     = "true"
          "aws:ResourceTag/k8s.io/cluster-autoscaler/enabled"     = "true"
          "aws:ResourceTag/k8s.io/cluster-autoscaler/${var.name}" = "owned"
        } }
    }]
    error_message = "Autoscaler writes must require all three builder tags."
  }
  assert {
    condition = alltrue([for action in ["ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress"] :
      [for s in jsondecode(aws_iam_role_policy.pod["alb"].policy).Statement : [s.Resource, try(s.Condition, null)]
        if s.Effect == "Allow" && contains(s.Action, action)] == [
        ["arn:aws:ec2:us-east-2:*:security-group/${aws_eks_cluster.hydra.vpc_config[0].cluster_security_group_id}", null],
        ["*", { StringEquals = { "aws:ResourceTag/elbv2.k8s.aws/cluster" = var.name } }]
      ]
    ])
    error_message = "ALB ingress writes require the cluster security group or the matching cluster tag."
  }
  assert {
    condition = (
      length(aws_route53_zone.hydra) == 0 && output.eks_fleet.route53_zone_id == null &&
      output.eks_fleet.hostname == null && output.eks_fleet.certificate_arn == null
    )
    error_message = "Omitting both ingress settings must not select a hosted zone."
  }
  assert {
    condition = (
      !output.eks_fleet.shared_evaluation &&
      module.postgres.multi_az && output.eks_fleet.control_cpu_targets == null && length(aws_eks_addon.metrics) == 0 &&
      length(aws_eks_node_group.service) == 2 &&
      alltrue([for g in aws_eks_node_group.service : g.instance_types[0] == "c7i.2xlarge" && g.scaling_config[0].desired_size == 1]) &&
      aws_eks_node_group.builder["worker-a"].scaling_config[0].min_size == 1 &&
      aws_eks_node_group.builder["worker-b"].scaling_config[0].min_size == 0 &&
      aws_eks_node_group.builder["worker-a"].capacity_type == "ON_DEMAND" &&
      aws_eks_node_group.builder["worker-b"].capacity_type == "SPOT" &&
      alltrue([for g in aws_eks_node_group.builder : g.launch_template[0].id == aws_launch_template.builder.id]) &&
      module.binary_cache.protection.versioning == "Enabled" &&
      module.binary_cache.protection.block_public_policy &&
      length(aws_eks_pod_identity_association.pod) == 4
    )
    error_message = "Expected paired evaluation by default, Multi-AZ RDS, 2 service node groups, builder launch template, 4 Pod Identity roles, and private S3 cache."
  }
}

run "eks_fleet_cold_builders" {
  command = plan
  variables { fleet_keep_on_demand_warm = false }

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
    hydra_hostname  = "hydra.example.internal"
    certificate_arn = "arn:aws:acm:us-east-2:123456789012:certificate/11111111-2222-3333-4444-555555555555"
  }

  assert {
    condition = (
      length(aws_route53_zone.hydra) == 1 &&
      aws_route53_zone.hydra[0].name == "hydra.example.internal" &&
      output.eks_fleet.hostname == "hydra.example.internal" &&
      output.eks_fleet.certificate_arn == var.certificate_arn && output.eks_fleet.vpc_cidr == "10.42.0.0/16"
    )
    error_message = "Expected private Route 53 hosted zone and ingress outputs when hostname and certificate are set."
  }
}

run "eks_fleet_unpaired_ingress_rejected" {
  command = plan
  variables { hydra_hostname = "hydra.example.internal" }
  expect_failures = [output.eks_fleet]
}

run "eks_fleet_certificate_only_rejected" {
  command = plan
  variables {
    certificate_arn = "arn:aws:acm:us-east-2:123456789012:certificate/11111111-2222-3333-4444-555555555555"
  }
  expect_failures = [output.eks_fleet]
}

run "eks_fleet_empty_certificate_rejected" {
  command = plan
  variables {
    hydra_hostname  = "hydra.example.internal"
    certificate_arn = ""
  }
  expect_failures = [var.certificate_arn]
}

run "eks_fleet_malformed_certificate_rejected" {
  command = plan
  variables {
    hydra_hostname  = "hydra.example.internal"
    certificate_arn = "arn:aws:acm:us-east-2:123456789012:certificate/deadbeef"
  }
  expect_failures = [var.certificate_arn]
}

run "eks_fleet_wrong_certificate_region_rejected" {
  command = plan
  variables {
    hydra_hostname  = "hydra.example.internal"
    certificate_arn = "arn:aws:acm:us-west-2:123456789012:certificate/11111111-2222-3333-4444-555555555555"
  }
  expect_failures = [output.eks_fleet]
}

run "eks_fleet_wrong_certificate_account_rejected" {
  command = plan
  variables {
    eks_admin_principal_arn = "arn:aws:iam::210987654321:role/operator"
    hydra_hostname          = "hydra.example.internal"
    certificate_arn         = "arn:aws:acm:us-east-2:210987654321:certificate/11111111-2222-3333-4444-555555555555"
  }
  expect_failures = [output.eks_fleet]
}

run "eks_fleet_wrong_certificate_partition_rejected" {
  command = plan
  variables {
    hydra_hostname  = "hydra.example.internal"
    certificate_arn = "arn:aws-cn:acm:us-east-2:123456789012:certificate/11111111-2222-3333-4444-555555555555"
  }
  expect_failures = [output.eks_fleet]
}

run "undersized_service_rejected" {
  command = plan
  variables { service_instance_type = "m7i.large" }
  override_data {
    target = data.aws_ec2_instance_type.service
    values = { default_vcpus = 2, memory_size = 8192, supported_architectures = ["x86_64"] }
  }
  expect_failures = [data.aws_ec2_instance_type.service]
}

run "eight_slot_pools" {
  command = plan
  variables { builder_pools = jsondecode(file("load.tfvars.json")).builder_pools }
  assert {
    condition = (
      length(aws_eks_node_group.builder) == 2 &&
      length(aws_autoscaling_group_tag.builder) == 10 &&
      alltrue([for name, g in aws_eks_node_group.builder : (
        g.scaling_config[0].desired_size == 0 && g.scaling_config[0].max_size == 4 &&
        g.labels["hydra.io/builder"] == name &&
        one(g.taint).value == name && one(g.taint).effect == "NO_SCHEDULE" &&
        aws_autoscaling_group_tag.builder["${name}/k8s.io/cluster-autoscaler/node-template/label/hydra.io/builder"].tag[0].value == name &&
        aws_autoscaling_group_tag.builder["${name}/k8s.io/cluster-autoscaler/node-template/taint/hydra.io/builder"].tag[0].value == "${name}:NoSchedule" &&
        output.eks_fleet.builder_pools[name].worker_slots == 4 && output.eks_fleet.worker_capacity[name].warm_workers == 0
      )]) &&
      alltrue([for budget in output.builder_budget : budget.max_nodes == 4 && budget.idle_nodes == 0 && budget.max_root_gib == 4 * var.execution_disk_gib])
    )
    error_message = "Eight placements must share two scale-from-zero node groups with consistent limits, labels, taints and autoscaler templates."
  }
}

run "capacity_is_not_membership" {
  command = plan
  variables {
    builder_pools = {
      steady = { id = 7, capacity_type = "ON_DEMAND", instance_types = ["m7i.xlarge"], min_nodes = 2, max_nodes = 3, worker_slots = 4, warm_workers = 1 }
      burst  = { id = 1, capacity_type = "SPOT", instance_types = ["m6i.large"], zone_indexes = [1], min_nodes = 0, max_nodes = 2, worker_slots = 2, warm_workers = 1 }
    }
  }
  assert {
    condition = (
      output.eks_fleet.builder_pools.steady.id == 7 &&
      output.eks_fleet.worker_capacity.steady.warm_workers == 1 &&
      output.eks_fleet.worker_capacity.steady.worker_slots == 4 &&
      aws_eks_node_group.builder["steady"].scaling_config[0].max_size == 3 &&
      aws_eks_node_group.builder["steady"].scaling_config[0].min_size == 2 &&
      output.builder_budget.ON_DEMAND.idle_nodes == 2 && output.builder_budget.SPOT.idle_nodes == 1 &&
      length(aws_eks_node_group.builder["burst"].subnet_ids) == 1
    )
    error_message = "Preserve independent capacity, zones, membership and per-pool idle targets."
  }
}

run "reject_duplicate_pool_ids" {
  command = plan
  variables {
    builder_pools = {
      steady = merge(jsondecode(file("example.tfvars.json")).builder_pools.steady, { max_nodes = 1, worker_slots = 1 })
      burst  = merge(jsondecode(file("example.tfvars.json")).builder_pools.burst, { id = 1, instance_types = ["m6i.large"] })
    }
  }
  expect_failures = [var.builder_pools]
}

run "reject_stranded_cold_slots" {
  command = plan
  variables {
    builder_pools = {
      steady = merge(jsondecode(file("example.tfvars.json")).builder_pools.steady, { worker_slots = 3, warm_workers = 2 })
    }
  }
  expect_failures = [var.builder_pools]
}

run "reject_incompatible_builder_shapes" {
  command = plan
  variables {
    builder_pools = {
      steady = merge(jsondecode(file("example.tfvars.json")).builder_pools.steady, { id = 9, instance_types = ["m7i.xlarge", "m6i.large"] })
    }
  }
  override_data {
    target = data.aws_ec2_instance_type.builder["m6i.large"]
    values = { default_vcpus = 2, memory_size = 8192, supported_architectures = ["x86_64"] }
  }
  expect_failures = [aws_eks_node_group.builder]
}

run "reject_builder_architecture" {
  command = plan
  variables { execution_instance_type = "fixture.large" }
  override_data {
    target = data.aws_ec2_instance_type.builder["fixture.large"]
    values = { default_vcpus = 2, memory_size = 4096, supported_architectures = ["arm64"] }
  }
  expect_failures = [aws_eks_node_group.builder]
}

run "reject_builder_cpu" {
  command = plan
  variables { execution_instance_type = "fixture.large" }
  override_data {
    target = data.aws_ec2_instance_type.builder["fixture.large"]
    values = { default_vcpus = 1, memory_size = 4096, supported_architectures = ["x86_64"] }
  }
  expect_failures = [aws_eks_node_group.builder]
}

run "reject_builder_memory" {
  command = plan
  variables { execution_instance_type = "fixture.large" }
  override_data {
    target = data.aws_ec2_instance_type.builder["fixture.large"]
    values = { default_vcpus = 2, memory_size = 4095, supported_architectures = ["x86_64"] }
  }
  expect_failures = [aws_eks_node_group.builder]
}

# Unlike the singleton below, this meets the logical worker minimum.
run "reject_single_node_ceiling" {
  command = plan
  variables {
    builder_pools = {
      steady = merge(jsondecode(file("example.tfvars.json")).builder_pools.steady, { max_nodes = 1 })
    }
  }
  expect_failures = [var.builder_pools]
}

# The scheduler accepts a single placement. The deployed fleet still needs two.
run "reject_singleton_deployment" {
  command = plan
  variables {
    builder_pools = {
      steady = merge(jsondecode(file("example.tfvars.json")).builder_pools.steady, { max_nodes = 1, worker_slots = 1 })
    }
  }
  expect_failures = [var.builder_pools]
}

run "elastic_controls" {
  command = plan
  variables {
    service_instance_type = jsondecode(file("example.tfvars.json")).service_instance_type
    control_cpu_targets   = jsondecode(file("example.tfvars.json")).control_cpu_targets
    manage_metrics_server = jsondecode(file("example.tfvars.json")).manage_metrics_server
    shared_evaluation     = jsondecode(file("example.tfvars.json")).shared_evaluation
    builder_pools         = jsondecode(file("example.tfvars.json")).builder_pools
  }
  override_data {
    target = data.aws_ec2_instance_type.service
    values = { default_vcpus = 16, memory_size = 32768, supported_architectures = ["x86_64"] }
  }
  assert {
    condition = (
      length(aws_eks_addon.metrics) == 1 && aws_eks_addon.metrics[0].addon_name == "metrics-server" &&
      aws_eks_addon.metrics[0].resolve_conflicts_on_create == "NONE" &&
      aws_eks_addon.metrics[0].resolve_conflicts_on_update == "NONE" &&
      aws_eks_node_group.builder["steady"].capacity_type == "ON_DEMAND" &&
      aws_eks_node_group.builder["burst"].capacity_type == "SPOT" &&
      length(aws_eks_node_group.builder) == 2 &&
      alltrue([for g in aws_eks_node_group.builder : g.scaling_config[0].min_size == 0 && g.scaling_config[0].max_size == 2])
    )
    error_message = "The fresh example needs metrics without taking over an existing server, and two cold pools capped at two nodes each."
  }
  assert {
    condition = (
      output.eks_fleet.shared_evaluation &&
      output.eks_fleet.listener_cpu_targets == null &&
      output.eks_fleet.control_cpu_targets == tomap({ gateway = 65, highs = 70, coordinator = 75 }) &&
      alltrue([for p in values(output.eks_fleet.worker_capacity) : p.worker_slots == 2 && p.warm_workers == 0]) &&
      alltrue([for budget in output.builder_budget : budget.idle_nodes == 0 && budget.max_root_gib == 200])
    )
    error_message = "Export shared evaluation and only the three requested control targets for the fresh example."
  }
  assert {
    condition = (
      length(output.eks_fleet.service_groups) == 2 &&
      toset(values(output.eks_fleet.service_groups)) == toset(["us-east-2a", "us-east-2b"])
    )
    error_message = "Place the two service groups in separate availability zones."
  }
  assert {
    condition = length(aws_eks_node_group.service) == 2 && alltrue([
      for g in aws_eks_node_group.service : g.instance_types[0] == "c7i.4xlarge" && g.scaling_config[0].min_size == 1
    ])
    error_message = "Both service groups must accommodate all HPA ceilings after losing a zone."
  }
}

run "elastic_controls_too_small" {
  command = plan
  variables { control_cpu_targets = { gateway = 65, highs = 70, coordinator = 75 } }
  expect_failures = [data.aws_ec2_instance_type.service]
}

run "elastic_controls_bad_percentage" {
  command = plan
  variables { control_cpu_targets = { gateway = 39, highs = 60.5, coordinator = 91 } }
  override_data {
    target = data.aws_ec2_instance_type.service
    values = { default_vcpus = 16, memory_size = 32768, supported_architectures = ["x86_64"] }
  }
  expect_failures = [var.control_cpu_targets]
}

run "no_autoscaling_evaluators" {
  command = plan
  variables { control_cpu_targets = { gateway = 65, highs = 70, coordinator = 75, eval-a = 60 } }
  override_data {
    target = data.aws_ec2_instance_type.service
    values = { default_vcpus = 16, memory_size = 32768, supported_architectures = ["x86_64"] }
  }
  expect_failures = [var.control_cpu_targets]
}

run "elastic_listeners" {
  command = plan
  variables {
    service_instance_type = "c7i.4xlarge"
    listener_cpu_targets  = { eval-a = 55, eval-b = 70 }
    control_cpu_targets   = { gateway = 65, highs = 70, coordinator = 75 }
  }
  override_data {
    target = data.aws_ec2_instance_type.service
    values = { default_vcpus = 16, memory_size = 32768, supported_architectures = ["x86_64"] }
  }
  assert {
    condition = (
      length(aws_eks_addon.metrics) == 0 &&
      !output.eks_fleet.shared_evaluation &&
      output.eks_fleet.listener_cpu_targets == tomap(var.listener_cpu_targets) &&
      output.eks_fleet.control_cpu_targets == tomap(var.control_cpu_targets)
    )
    error_message = "Listener growth alone must not change routing or omit any requested CPU target."
  }
  assert {
    condition = (
      length(output.eks_fleet.service_groups) == 2 &&
      toset(values(output.eks_fleet.service_groups)) == toset(["us-east-2a", "us-east-2b"])
    )
    error_message = "Place the two service groups in separate availability zones."
  }
  assert {
    condition = length(aws_eks_node_group.service) == 2 && alltrue([
      for g in aws_eks_node_group.service : g.instance_types[0] == "c7i.4xlarge" && g.scaling_config[0].min_size == 1
    ])
    error_message = "Both service groups must accommodate all HPA ceilings after losing a zone."
  }
}

run "listener_growth_requires_controls" {
  command = plan
  variables { listener_cpu_targets = { eval-a = 55, eval-b = 70 } }
  expect_failures = [var.listener_cpu_targets]
}

run "fixed_metrics_refused" {
  command = plan
  variables { manage_metrics_server = true }
  expect_failures = [var.manage_metrics_server]
}
