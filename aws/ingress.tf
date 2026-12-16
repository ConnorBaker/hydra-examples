module "https_ingress" {
  count              = local.eks ? 0 : 1
  source             = "./modules/https-ingress"
  name               = var.name
  vpc_id             = module.network.vpc_id
  private_subnet_ids = values(local.private_subnet)
  security_group_id  = aws_security_group.role["alb"].id
  hydra_hostname     = var.hydra_hostname
  certificate_arn    = var.certificate_arn
  targets = {
    for name, host in local.hosts : name => aws_instance.nixos[name].id
    if host.role == "frontend"
  }
}
