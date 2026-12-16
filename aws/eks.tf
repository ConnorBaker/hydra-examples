data "aws_iam_policy_document" "eks_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["eks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "eks" {
  count              = local.eks ? 1 : 0
  name               = "${var.name}-eks"
  assume_role_policy = data.aws_iam_policy_document.eks_assume.json
}

resource "aws_iam_role_policy_attachment" "eks" {
  count      = local.eks ? 1 : 0
  role       = aws_iam_role.eks[0].name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/AmazonEKSClusterPolicy"
}

resource "aws_eks_cluster" "hydra" {
  count    = local.eks ? 1 : 0
  name     = var.name
  role_arn = aws_iam_role.eks[0].arn
  version  = var.eks_version

  access_config {
    authentication_mode                         = "API"
    bootstrap_cluster_creator_admin_permissions = false
  }

  vpc_config {
    subnet_ids              = values(local.private_subnet)
    endpoint_private_access = true
    endpoint_public_access  = length(var.eks_admin_cidrs) > 0
    public_access_cidrs     = length(var.eks_admin_cidrs) > 0 ? var.eks_admin_cidrs : null
  }

  lifecycle {
    precondition {
      condition     = var.eks_admin_principal_arn != null
      error_message = "Set eks_admin_principal_arn to a permanent IAM principal."
    }
    precondition {
      condition     = !local.fleet || var.eks_version == "1.37"
      error_message = "The eks-fleet companion Cluster Autoscaler chart is pinned to Kubernetes 1.37."
    }
  }

  depends_on = [aws_iam_role_policy_attachment.eks]
}

resource "aws_eks_access_entry" "operator" {
  count         = local.eks ? 1 : 0
  cluster_name  = aws_eks_cluster.hydra[0].name
  principal_arn = var.eks_admin_principal_arn
}

resource "aws_eks_access_policy_association" "operator" {
  count         = local.eks ? 1 : 0
  cluster_name  = aws_eks_access_entry.operator[0].cluster_name
  principal_arn = aws_eks_access_entry.operator[0].principal_arn
  policy_arn    = "arn:${data.aws_partition.current.partition}:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"

  access_scope {
    type = "cluster"
  }
}

resource "aws_iam_role" "eks_node" {
  count              = local.eks ? 1 : 0
  name               = "${var.name}-eks-node"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_role_policy_attachment" "eks_node" {
  for_each = local.eks ? {
    worker = "AmazonEKSWorkerNodePolicy"
    vpc    = "AmazonEKS_CNI_Policy"
    pull   = "AmazonEC2ContainerRegistryPullOnly"
  } : {}
  role       = aws_iam_role.eks_node[0].name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/${each.value}"
}

resource "aws_eks_node_group" "hydra" {
  for_each        = local.eks ? local.zones : {}
  cluster_name    = aws_eks_cluster.hydra[0].name
  node_group_name = "${var.name}-${each.key}"
  node_role_arn   = aws_iam_role.eks_node[0].arn
  subnet_ids      = [local.private_subnet[each.key]]
  ami_type        = "AL2023_x86_64_STANDARD"
  instance_types  = [var.service_instance_type]

  dynamic "launch_template" {
    for_each = local.fleet ? [1] : []
    content {
      id      = aws_launch_template.fleet[0].id
      version = tostring(aws_launch_template.fleet[0].latest_version)
    }
  }

  scaling_config {
    desired_size = 1
    min_size     = 1
    max_size     = local.fleet ? 1 : 2
  }

  depends_on = [aws_iam_role_policy_attachment.eks_node, aws_route_table_association.private]
}

resource "aws_vpc_security_group_ingress_rule" "eks_backend" {
  for_each = var.deployment == "eks" ? {
    db     = { group = "database", port = 5432 }
    eval   = { group = "execution", port = 20060 }
    worker = { group = "execution", port = 20070 }
  } : {}
  security_group_id            = aws_security_group.role[each.value.group].id
  referenced_security_group_id = aws_eks_cluster.hydra[0].vpc_config[0].cluster_security_group_id
  ip_protocol                  = "tcp"
  from_port                    = each.value.port
  to_port                      = each.value.port
}

resource "aws_ecr_repository" "hydra" {
  count                = local.eks ? 1 : 0
  name                 = var.name
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }
}
