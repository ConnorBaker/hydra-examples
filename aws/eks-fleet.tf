locals {
  fleet_workers = local.fleet ? {
    "worker-a" = {
      minimum        = var.fleet_keep_on_demand_warm ? 1 : 0
      subnet_ids     = [local.private_subnet["0"]]
      capacity_type  = "ON_DEMAND"
      instance_types = [var.execution_instance_type]
    }
    "worker-b" = {
      minimum        = 0
      subnet_ids     = values(local.private_subnet)
      capacity_type  = var.fleet_burst_capacity_type
      instance_types = var.fleet_burst_instance_types
    }
  } : {}
  fleet_roles = local.fleet ? {
    ebs        = { namespace = "kube-system", account = "ebs-csi-controller-sa" }
    autoscaler = { namespace = "kube-system", account = "hydra-node-autoscaler" }
    cache      = { namespace = "hydra-fleet", account = "hydra-cache-writer" }
  } : {}
}

resource "aws_launch_template" "fleet" {
  count       = local.fleet ? 1 : 0
  name_prefix = "${var.name}-nix-"

  # EKS merges AL2023 nodeadm data with this MIME part when it owns the AMI.
  user_data = base64encode(file("${path.module}/eks-fleet/node-init.mime"))

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  block_device_mappings {
    device_name = "/dev/xvda"
    ebs {
      volume_size           = var.execution_disk_gib
      volume_type           = "gp3"
      encrypted             = true
      delete_on_termination = true
    }
  }
}

data "aws_ec2_instance_type" "fleet_burst" {
  for_each      = local.fleet ? toset(var.fleet_burst_instance_types) : []
  instance_type = each.key
}

resource "aws_eks_node_group" "builder" {
  for_each        = local.fleet_workers
  cluster_name    = aws_eks_cluster.hydra[0].name
  node_group_name = "${var.name}-${each.key}"
  node_role_arn   = aws_iam_role.eks_node[0].arn
  subnet_ids      = each.value.subnet_ids
  ami_type        = "AL2023_x86_64_STANDARD"
  instance_types  = each.value.instance_types
  capacity_type   = each.value.capacity_type
  labels          = { "hydra.io/builder" = each.key }

  taint {
    key    = "hydra.io/builder"
    value  = each.key
    effect = "NO_SCHEDULE"
  }

  launch_template {
    id      = aws_launch_template.fleet[0].id
    version = tostring(aws_launch_template.fleet[0].latest_version)
  }

  scaling_config {
    desired_size = each.value.minimum
    min_size     = each.value.minimum
    max_size     = 1
  }

  lifecycle {
    ignore_changes = [scaling_config[0].desired_size]

    precondition {
      condition = each.key != "worker-b" || (
        alltrue([for instance in data.aws_ec2_instance_type.fleet_burst : contains(instance.supported_architectures, "x86_64")]) &&
        length(distinct([for instance in data.aws_ec2_instance_type.fleet_burst : [instance.default_vcpus, instance.memory_size]])) == 1
      )
      error_message = "Burst instance types must support x86_64 and have matching vCPU and memory sizes for Cluster Autoscaler."
    }
  }

  depends_on = [aws_iam_role_policy_attachment.eks_node]
}

locals {
  builder_asg_tags = merge([
    for worker, settings in local.fleet_workers : {
      for key, value in {
        "HydraBuilderGroup"                                              = "true"
        "k8s.io/cluster-autoscaler/enabled"                              = "true"
        "k8s.io/cluster-autoscaler/${var.name}"                          = "owned"
        "k8s.io/cluster-autoscaler/node-template/label/hydra.io/builder" = worker
        "k8s.io/cluster-autoscaler/node-template/taint/hydra.io/builder" = "${worker}:NoSchedule"
      } : "${worker}/${key}" => { worker = worker, key = key, value = value }
    }
  ]...)
}

resource "aws_autoscaling_group_tag" "builder" {
  for_each               = local.builder_asg_tags
  autoscaling_group_name = aws_eks_node_group.builder[each.value.worker].resources[0].autoscaling_groups[0].name
  tag {
    key                 = each.value.key
    value               = each.value.value
    propagate_at_launch = false
  }
}

resource "aws_iam_role" "fleet" {
  for_each = local.fleet_roles
  name     = "${var.name}-${each.key}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "pods.eks.amazonaws.com" }
      Action    = ["sts:AssumeRole", "sts:TagSession"]
      Condition = {
        StringEquals = {
          "aws:RequestTag/eks-cluster-name"           = var.name
          "aws:RequestTag/kubernetes-namespace"       = each.value.namespace
          "aws:RequestTag/kubernetes-service-account" = each.value.account
        }
      }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "ebs" {
  count      = local.fleet ? 1 : 0
  role       = aws_iam_role.fleet["ebs"].name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/AmazonEBSCSIDriverEKSClusterScopedPolicy"
}

resource "aws_iam_role_policy" "autoscaler" {
  count = local.fleet ? 1 : 0
  name  = "node-autoscaling"
  role  = aws_iam_role.fleet["autoscaler"].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "autoscaling:DescribeAutoScalingGroups",
          "autoscaling:DescribeAutoScalingInstances",
          "autoscaling:DescribeLaunchConfigurations",
          "autoscaling:DescribeScalingActivities",
          "autoscaling:DescribeTags",
          "ec2:DescribeImages",
          "ec2:DescribeInstanceTypes",
          "ec2:DescribeLaunchTemplateVersions",
          "ec2:GetInstanceTypesFromInstanceRequirements",
          "eks:DescribeNodegroup"
        ]
        Resource = "*"
      },
      {
        Effect   = "Allow"
        Action   = ["autoscaling:SetDesiredCapacity", "autoscaling:TerminateInstanceInAutoScalingGroup"]
        Resource = "*"
        Condition = {
          StringEquals = {
            "aws:ResourceTag/HydraBuilderGroup"                     = "true"
            "aws:ResourceTag/k8s.io/cluster-autoscaler/enabled"     = "true"
            "aws:ResourceTag/k8s.io/cluster-autoscaler/${var.name}" = "owned"
          }
        }
      }
    ]
  })
}

resource "aws_eks_addon" "pod_identity" {
  count        = local.fleet ? 1 : 0
  cluster_name = aws_eks_cluster.hydra[0].name
  addon_name   = "eks-pod-identity-agent"
}

resource "aws_eks_addon" "ebs" {
  count        = local.fleet ? 1 : 0
  cluster_name = aws_eks_cluster.hydra[0].name
  addon_name   = "aws-ebs-csi-driver"

  pod_identity_association {
    role_arn        = aws_iam_role.fleet["ebs"].arn
    service_account = local.fleet_roles["ebs"].account
  }

  depends_on = [aws_eks_addon.pod_identity, aws_iam_role_policy_attachment.ebs, aws_eks_node_group.hydra]
}

resource "aws_eks_pod_identity_association" "autoscaler" {
  count           = local.fleet ? 1 : 0
  cluster_name    = aws_eks_cluster.hydra[0].name
  namespace       = local.fleet_roles["autoscaler"].namespace
  service_account = local.fleet_roles["autoscaler"].account
  role_arn        = aws_iam_role.fleet["autoscaler"].arn

  depends_on = [aws_eks_addon.pod_identity, aws_iam_role_policy.autoscaler]
}

resource "aws_eks_addon" "fleet_cni" {
  count                       = local.fleet ? 1 : 0
  cluster_name                = aws_eks_cluster.hydra[0].name
  addon_name                  = "vpc-cni"
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "OVERWRITE"
  configuration_values        = jsonencode({ enableNetworkPolicy = "true" })
}
