terraform {
  required_version = ">= 1.7.0"
  required_providers {
    aws = {
      source  = "registry.terraform.io/hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = {
      Project    = var.name
      Deployment = "eks-fleet"
    }
  }
}

variable "region" {
  type    = string
  default = "us-east-2"
}

variable "name" {
  type    = string
  default = "hydra-eks-fleet"
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,19}[a-z0-9]$", var.name))
    error_message = "Use 3–21 lowercase letters, digits and hyphens, starting with a letter."
  }
}

variable "eks_admin_principal_arn" {
  type = string
}

variable "eks_admin_cidrs" {
  type    = list(string)
  default = []
  validation {
    condition     = alltrue([for cidr in var.eks_admin_cidrs : can(cidrhost(cidr, 0)) && !endswith(cidr, "/0")])
    error_message = "Supply restricted operator CIDRs."
  }
}

variable "eks_version" {
  type    = string
  default = "1.37"
  validation {
    condition     = var.eks_version == "1.37"
    error_message = "The companion Cluster Autoscaler chart is pinned to Kubernetes 1.37."
  }
}

variable "service_instance_type" {
  type    = string
  default = "m7i.large"
}

variable "execution_instance_type" {
  type    = string
  default = "m7i.xlarge"
}

variable "execution_disk_gib" {
  type    = number
  default = 100
}

variable "db_instance_class" {
  type    = string
  default = "db.m7g.large"
}

variable "fleet_keep_on_demand_warm" {
  type    = bool
  default = true
}

variable "fleet_burst_capacity_type" {
  type    = string
  default = "SPOT"
  validation {
    condition     = contains(["SPOT", "ON_DEMAND"], var.fleet_burst_capacity_type)
    error_message = "Choose SPOT or ON_DEMAND."
  }
}

variable "fleet_burst_instance_types" {
  type    = list(string)
  default = ["m7i.xlarge", "m7a.xlarge", "m6i.xlarge"]
  validation {
    condition     = length(var.fleet_burst_instance_types) > 0 && length(distinct(var.fleet_burst_instance_types)) == length(var.fleet_burst_instance_types)
    error_message = "Supply unique burst instance types."
  }
}

variable "hydra_hostname" {
  type    = string
  default = null
  validation {
    condition     = var.hydra_hostname == null || can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", var.hydra_hostname))
    error_message = "Supply a valid lowercase FQDN for hydra_hostname."
  }
}

variable "certificate_arn" {
  type    = string
  default = null
}

data "aws_partition" "current" {}

data "aws_iam_policy_document" "eks_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["eks.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "ec2_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

module "network" {
  source                  = "../../modules/terraform/network"
  name                    = var.name
  availability_zone_count = 2
  private_subnet_tags = {
    "kubernetes.io/role/internal-elb"   = "1"
    "kubernetes.io/cluster/${var.name}" = "shared"
  }
}

module "binary_cache" {
  source          = "../../modules/terraform/binary-cache"
  name            = var.name
  region          = var.region
  vpc_id          = module.network.vpc_id
  route_table_ids = module.network.private_route_table_ids
}

resource "aws_security_group" "database" {
  name        = "${var.name}-database"
  description = "Hydra RDS PostgreSQL traffic"
  vpc_id      = module.network.vpc_id
}

resource "aws_vpc_security_group_ingress_rule" "eks_db" {
  security_group_id            = aws_security_group.database.id
  referenced_security_group_id = aws_eks_cluster.hydra.vpc_config[0].cluster_security_group_id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
}

module "postgres" {
  source             = "../../modules/terraform/postgres"
  name               = var.name
  instance_class     = var.db_instance_class
  private_subnet_ids = values(module.network.private_subnet_ids)
  security_group_id  = aws_security_group.database.id
}

resource "aws_iam_role" "eks" {
  name               = "${var.name}-eks"
  assume_role_policy = data.aws_iam_policy_document.eks_assume.json
}

resource "aws_iam_role_policy_attachment" "eks" {
  role       = aws_iam_role.eks.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/AmazonEKSClusterPolicy"
}

resource "aws_eks_cluster" "hydra" {
  name     = var.name
  role_arn = aws_iam_role.eks.arn
  version  = var.eks_version

  access_config {
    authentication_mode                         = "API"
    bootstrap_cluster_creator_admin_permissions = false
  }

  vpc_config {
    subnet_ids              = values(module.network.private_subnet_ids)
    endpoint_private_access = true
    endpoint_public_access  = length(var.eks_admin_cidrs) > 0
    public_access_cidrs     = length(var.eks_admin_cidrs) > 0 ? var.eks_admin_cidrs : null
  }

  depends_on = [aws_iam_role_policy_attachment.eks]
}

resource "aws_eks_access_entry" "operator" {
  cluster_name  = aws_eks_cluster.hydra.name
  principal_arn = var.eks_admin_principal_arn
}

resource "aws_eks_access_policy_association" "operator" {
  cluster_name  = aws_eks_access_entry.operator.cluster_name
  principal_arn = aws_eks_access_entry.operator.principal_arn
  policy_arn    = "arn:${data.aws_partition.current.partition}:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"
  access_scope {
    type = "cluster"
  }
}

resource "aws_ecr_repository" "hydra" {
  name                 = var.name
  image_tag_mutability = "IMMUTABLE"
  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_iam_role" "eks_node" {
  name               = "${var.name}-eks-node"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_role_policy_attachment" "eks_node" {
  for_each = {
    worker = "AmazonEKSWorkerNodePolicy"
    vpc    = "AmazonEKS_CNI_Policy"
    pull   = "AmazonEC2ContainerRegistryPullOnly"
  }
  role       = aws_iam_role.eks_node.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/${each.value}"
}

# Service nodes host the replicated control plane and Iets evaluators (local Nix daemon).
resource "aws_launch_template" "service" {
  name_prefix = "${var.name}-nix-"
  user_data   = base64encode(file("${path.module}/node-init.mime"))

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

# Builder nodes run Hydra's stock sandboxed local-store worker Pods and need no host Nix daemon.
resource "aws_launch_template" "builder" {
  name_prefix = "${var.name}-builder-"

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

resource "aws_eks_node_group" "service" {
  for_each        = module.network.zones
  cluster_name    = aws_eks_cluster.hydra.name
  node_group_name = "${var.name}-${each.key}"
  node_role_arn   = aws_iam_role.eks_node.arn
  subnet_ids      = [module.network.private_subnet_ids[each.key]]
  ami_type        = "AL2023_x86_64_STANDARD"
  instance_types  = [var.service_instance_type]

  launch_template {
    id      = aws_launch_template.service.id
    version = tostring(aws_launch_template.service.latest_version)
  }

  scaling_config {
    desired_size = 1
    min_size     = 1
    max_size     = 2
  }

  depends_on = [aws_iam_role_policy_attachment.eks_node]
}

locals {
  workers = {
    "worker-a" = {
      minimum        = var.fleet_keep_on_demand_warm ? 1 : 0
      subnet_ids     = values(module.network.private_subnet_ids)
      capacity_type  = "ON_DEMAND"
      instance_types = [var.execution_instance_type]
    }
    "worker-b" = {
      minimum        = 0
      subnet_ids     = values(module.network.private_subnet_ids)
      capacity_type  = var.fleet_burst_capacity_type
      instance_types = var.fleet_burst_instance_types
    }
  }
  pod_roles = {
    autoscaler   = { namespace = "kube-system", account = "hydra-node-autoscaler" }
    alb          = { namespace = "kube-system", account = "aws-load-balancer-controller" }
    cache        = { namespace = "hydra-fleet", account = "hydra-cache-writer" }
    cache_reader = { namespace = "hydra-fleet", account = "hydra-cache-reader" }
  }
  builder_asg_tags = merge([
    for worker, _ in local.workers : {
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

data "aws_ec2_instance_type" "burst" {
  for_each      = toset(var.fleet_burst_instance_types)
  instance_type = each.key
}

resource "aws_eks_node_group" "builder" {
  for_each        = local.workers
  cluster_name    = aws_eks_cluster.hydra.name
  node_group_name = "${var.name}-${each.key}"
  node_role_arn   = aws_iam_role.eks_node.arn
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
    id      = aws_launch_template.builder.id
    version = tostring(aws_launch_template.builder.latest_version)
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
        alltrue([for i in data.aws_ec2_instance_type.burst : contains(i.supported_architectures, "x86_64")]) &&
        length(distinct([for i in data.aws_ec2_instance_type.burst : [i.default_vcpus, i.memory_size]])) == 1
      )
      error_message = "Burst instance types must support x86_64 and have matching vCPU and memory sizes."
    }
  }

  depends_on = [aws_iam_role_policy_attachment.eks_node]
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

resource "aws_iam_role" "pod" {
  for_each = local.pod_roles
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

resource "aws_iam_role_policy" "pod" {
  for_each = {
    cache        = module.binary_cache.writer_policy
    cache_reader = module.binary_cache.reader_policy
    autoscaler = jsonencode({
      Version = "2012-10-17"
      Statement = [
        {
          Effect = "Allow"
          Action = [
            "autoscaling:DescribeAutoScalingGroups", "autoscaling:DescribeAutoScalingInstances",
            "autoscaling:DescribeLaunchConfigurations", "autoscaling:DescribeScalingActivities",
            "autoscaling:DescribeTags", "ec2:DescribeImages", "ec2:DescribeInstanceTypes",
            "ec2:DescribeLaunchTemplateVersions", "ec2:GetInstanceTypesFromInstanceRequirements",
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
    alb = jsonencode({
      Version = "2012-10-17"
      Statement = [
        {
          Effect    = "Allow"
          Action    = ["iam:CreateServiceLinkedRole"]
          Resource  = "*"
          Condition = { StringEquals = { "iam:AWSServiceName" = "elasticloadbalancing.amazonaws.com" } }
        },
        {
          Effect = "Allow"
          Action = [
            "acm:DescribeCertificate", "acm:ListCertificates",
            "ec2:DescribeAccountAttributes", "ec2:DescribeAddresses", "ec2:DescribeAvailabilityZones",
            "ec2:DescribeCoipPools", "ec2:DescribeInstances", "ec2:DescribeInternetGateways",
            "ec2:DescribeIpamPools", "ec2:DescribeNetworkInterfaces", "ec2:DescribeRouteTables",
            "ec2:DescribeSecurityGroupRules", "ec2:DescribeSecurityGroups", "ec2:DescribeSubnets",
            "ec2:DescribeTags", "ec2:DescribeVpcPeeringConnections", "ec2:DescribeVpcs",
            "ec2:GetCoipPoolUsage", "ec2:GetSecurityGroupsForVpc", "ec2:ValidateSecurityGroupQuotasForInterface",
            "elasticloadbalancing:DescribeCapacityReservation", "elasticloadbalancing:DescribeListenerAttributes",
            "elasticloadbalancing:DescribeListenerCertificates", "elasticloadbalancing:DescribeListeners",
            "elasticloadbalancing:DescribeLoadBalancerAttributes", "elasticloadbalancing:DescribeLoadBalancers",
            "elasticloadbalancing:DescribeRules", "elasticloadbalancing:DescribeSSLPolicies",
            "elasticloadbalancing:DescribeTags", "elasticloadbalancing:DescribeTargetGroupAttributes",
            "elasticloadbalancing:DescribeTargetGroups", "elasticloadbalancing:DescribeTargetHealth",
            "elasticloadbalancing:DescribeTrustStores"
          ]
          Resource = "*"
        },
        {
          Effect   = "Allow"
          Action   = ["ec2:CreateSecurityGroup"]
          Resource = "arn:${data.aws_partition.current.partition}:ec2:${var.region}:*:vpc/${module.network.vpc_id}"
        },
        {
          Effect    = "Allow"
          Action    = ["ec2:CreateSecurityGroup"]
          Resource  = "arn:${data.aws_partition.current.partition}:ec2:${var.region}:*:security-group/*"
          Condition = { StringEquals = { "aws:RequestTag/elbv2.k8s.aws/cluster" = var.name } }
        },
        {
          Effect   = "Allow"
          Action   = ["ec2:CreateTags"]
          Resource = "arn:${data.aws_partition.current.partition}:ec2:${var.region}:*:security-group/*"
          Condition = {
            StringEquals = {
              "ec2:CreateAction"                     = "CreateSecurityGroup"
              "aws:RequestTag/elbv2.k8s.aws/cluster" = var.name
            }
          }
        },
        {
          Effect   = "Allow"
          Action   = ["ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress"]
          Resource = "arn:${data.aws_partition.current.partition}:ec2:${var.region}:*:security-group/${aws_eks_cluster.hydra.vpc_config[0].cluster_security_group_id}"
        },
        {
          Effect = "Allow"
          Action = [
            "ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress",
            "ec2:DeleteSecurityGroup", "ec2:CreateTags", "ec2:DeleteTags",
            "elasticloadbalancing:AddTags", "elasticloadbalancing:RemoveTags",
            "elasticloadbalancing:ModifyListener", "elasticloadbalancing:ModifyListenerAttributes",
            "elasticloadbalancing:ModifyRule", "elasticloadbalancing:SetRulePriorities",
            "elasticloadbalancing:DeleteLoadBalancer", "elasticloadbalancing:ModifyLoadBalancerAttributes",
            "elasticloadbalancing:SetIpAddressType", "elasticloadbalancing:SetSecurityGroups", "elasticloadbalancing:SetSubnets",
            "elasticloadbalancing:DeleteTargetGroup", "elasticloadbalancing:ModifyTargetGroup",
            "elasticloadbalancing:ModifyTargetGroupAttributes",
            "elasticloadbalancing:RegisterTargets", "elasticloadbalancing:DeregisterTargets"
          ]
          Resource  = "*"
          Condition = { StringEquals = { "aws:ResourceTag/elbv2.k8s.aws/cluster" = var.name } }
        },
        {
          Effect = "Allow"
          Action = [
            "elasticloadbalancing:CreateListener", "elasticloadbalancing:DeleteListener",
            "elasticloadbalancing:CreateRule", "elasticloadbalancing:DeleteRule"
          ]
          Resource = "*"
        },
        {
          Effect = "Allow"
          Action = ["elasticloadbalancing:AddTags", "elasticloadbalancing:RemoveTags"]
          Resource = [
            "arn:${data.aws_partition.current.partition}:elasticloadbalancing:${var.region}:*:listener/app/*/*/*",
            "arn:${data.aws_partition.current.partition}:elasticloadbalancing:${var.region}:*:listener-rule/app/*/*/*/*"
          ]
        },
        {
          Effect = "Allow"
          Action = [
            "elasticloadbalancing:CreateLoadBalancer", "elasticloadbalancing:CreateTargetGroup",
            "elasticloadbalancing:AddTags"
          ]
          Resource  = "*"
          Condition = { StringEquals = { "aws:RequestTag/elbv2.k8s.aws/cluster" = var.name } }
        }
      ]
    })
  }
  name   = each.key
  role   = aws_iam_role.pod[each.key].name
  policy = each.value
}

resource "aws_eks_addon" "pod_identity" {
  cluster_name                = aws_eks_cluster.hydra.name
  addon_name                  = "eks-pod-identity-agent"
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "OVERWRITE"
  depends_on                  = [aws_eks_node_group.service]
}

resource "aws_eks_pod_identity_association" "pod" {
  for_each        = local.pod_roles
  cluster_name    = aws_eks_cluster.hydra.name
  namespace       = each.value.namespace
  service_account = each.value.account
  role_arn        = aws_iam_role.pod[each.key].arn
  depends_on      = [aws_eks_addon.pod_identity, aws_iam_role_policy.pod]
}

resource "aws_eks_addon" "cni" {
  cluster_name                = aws_eks_cluster.hydra.name
  addon_name                  = "vpc-cni"
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "OVERWRITE"
  configuration_values        = jsonencode({ enableNetworkPolicy = "true" })
}

resource "aws_route53_zone" "hydra" {
  count = var.hydra_hostname != null ? 1 : 0
  name  = var.hydra_hostname

  vpc {
    vpc_id = module.network.vpc_id
  }

  lifecycle {
    precondition {
      condition     = (var.hydra_hostname == null) == (var.certificate_arn == null)
      error_message = "Set both hydra_hostname and certificate_arn together, or leave both null."
    }
  }
}

check "ingress_inputs" {
  assert {
    condition     = (var.hydra_hostname == null) == (var.certificate_arn == null)
    error_message = "Set both hydra_hostname and certificate_arn together, or leave both null."
  }
}

output "eks_fleet" {
  value = {
    cluster              = aws_eks_cluster.hydra.name
    version              = var.eks_version
    endpoint             = aws_eks_cluster.hydra.endpoint
    vpc_id               = module.network.vpc_id
    vpc_cidr             = module.network.vpc_cidr
    zones                = values(module.network.zones)
    region               = var.region
    repository           = aws_ecr_repository.hydra.repository_url
    cache_bucket         = module.binary_cache.bucket
    writer               = module.postgres.writer
    rds_admin_secret_arn = module.postgres.admin_secret_arn
    alb_role_arn         = aws_iam_role.pod["alb"].arn
    hostname             = var.hydra_hostname
    certificate_arn      = var.certificate_arn
    route53_zone_id      = try(aws_route53_zone.hydra[0].zone_id, null)
    worker_group         = { for name, g in aws_eks_node_group.builder : name => g.node_group_name }
    worker_capacity = {
      for name, w in local.workers : name => {
        min_size      = w.minimum
        capacity_type = w.capacity_type
      }
    }
  }
}
