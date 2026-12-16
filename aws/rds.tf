resource "aws_db_subnet_group" "hydra" {
  count      = local.patroni || local.fleet ? 0 : 1
  name       = var.name
  subnet_ids = values(local.private_subnet)
}

resource "aws_db_instance" "hydra" {
  count                       = local.patroni || local.fleet ? 0 : 1
  identifier                  = var.name
  engine                      = "postgres"
  engine_version              = "17"
  instance_class              = var.db_instance_class
  db_subnet_group_name        = aws_db_subnet_group.hydra[0].name
  vpc_security_group_ids      = [aws_security_group.role["database"].id]
  publicly_accessible         = false
  multi_az                    = true
  allocated_storage           = 30
  max_allocated_storage       = 100
  storage_type                = "gp3"
  storage_encrypted           = true
  username                    = "hydra_admin"
  manage_master_user_password = true
  backup_retention_period     = 7
  copy_tags_to_snapshot       = true
  skip_final_snapshot         = false
  final_snapshot_identifier   = "${var.name}-final"
}
