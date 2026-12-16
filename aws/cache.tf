module "binary_cache" {
  source          = "./modules/binary-cache"
  name            = var.name
  region          = var.region
  vpc_id          = module.network.vpc_id
  route_table_ids = module.network.private_route_table_ids
}

resource "aws_iam_role_policy" "cache_writer" {
  name   = "nix-cache"
  role   = local.fleet ? aws_iam_role.fleet["cache"].name : aws_iam_role.execution[0].name
  policy = module.binary_cache.writer_policy
}

resource "aws_eks_pod_identity_association" "fleet_cache" {
  count           = local.fleet ? 1 : 0
  cluster_name    = aws_eks_cluster.hydra[0].name
  namespace       = local.fleet_roles["cache"].namespace
  service_account = local.fleet_roles["cache"].account
  role_arn        = aws_iam_role.fleet["cache"].arn

  depends_on = [aws_eks_addon.pod_identity, aws_iam_role_policy.cache_writer]
}
