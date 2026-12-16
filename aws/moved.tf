# Resource addresses from the original single-root examples.

moved {
  from = aws_vpc.hydra
  to   = module.network.aws_vpc.hydra
}

moved {
  from = aws_internet_gateway.hydra
  to   = module.network.aws_internet_gateway.hydra
}

moved {
  from = aws_subnet.public
  to   = module.network.aws_subnet.public
}

moved {
  from = aws_subnet.private
  to   = module.network.aws_subnet.private
}

moved {
  from = aws_route_table.public
  to   = module.network.aws_route_table.public
}

moved {
  from = aws_route_table_association.public
  to   = module.network.aws_route_table_association.public
}

moved {
  from = aws_eip.nat
  to   = module.network.aws_eip.nat
}

moved {
  from = aws_nat_gateway.az
  to   = module.network.aws_nat_gateway.az
}

moved {
  from = aws_route_table.private
  to   = module.network.aws_route_table.private
}

moved {
  from = aws_route_table_association.private
  to   = module.network.aws_route_table_association.private
}

moved {
  from = aws_db_subnet_group.hydra[0]
  to   = module.postgres[0].aws_db_subnet_group.hydra
}

moved {
  from = aws_db_instance.hydra[0]
  to   = module.postgres[0].aws_db_instance.hydra
}

moved {
  from = aws_lb.hydra[0]
  to   = module.https_ingress[0].aws_lb.hydra
}

moved {
  from = aws_lb_target_group.hydra[0]
  to   = module.https_ingress[0].aws_lb_target_group.hydra
}

moved {
  from = aws_lb_target_group_attachment.frontend
  to   = module.https_ingress[0].aws_lb_target_group_attachment.frontend
}

moved {
  from = aws_lb_listener.https[0]
  to   = module.https_ingress[0].aws_lb_listener.https
}

moved {
  from = aws_route53_zone.hydra[0]
  to   = module.https_ingress[0].aws_route53_zone.hydra
}

moved {
  from = aws_route53_record.hydra[0]
  to   = module.https_ingress[0].aws_route53_record.hydra
}

moved {
  from = aws_s3_bucket.fleet_cache[0]
  to   = module.binary_cache.aws_s3_bucket.cache
}

moved {
  from = aws_s3_bucket_policy.fleet_cache[0]
  to   = module.binary_cache.aws_s3_bucket_policy.cache
}

moved {
  from = aws_s3_bucket_public_access_block.fleet_cache[0]
  to   = module.binary_cache.aws_s3_bucket_public_access_block.cache
}

moved {
  from = aws_s3_bucket_versioning.fleet_cache[0]
  to   = module.binary_cache.aws_s3_bucket_versioning.cache
}

moved {
  from = aws_s3_bucket_server_side_encryption_configuration.fleet_cache[0]
  to   = module.binary_cache.aws_s3_bucket_server_side_encryption_configuration.cache
}

moved {
  from = aws_vpc_endpoint.fleet_s3[0]
  to   = module.binary_cache.aws_vpc_endpoint.s3
}

moved {
  from = aws_iam_role_policy.fleet_cache[0]
  to   = aws_iam_role_policy.cache_writer
}
