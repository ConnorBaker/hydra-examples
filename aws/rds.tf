module "postgres" {
  count              = local.patroni || local.fleet ? 0 : 1
  source             = "./modules/postgres"
  name               = var.name
  instance_class     = var.db_instance_class
  private_subnet_ids = values(local.private_subnet)
  security_group_id  = aws_security_group.role["database"].id
}
