locals {
  fleet          = var.deployment == "eks-fleet"
  eks            = var.deployment == "eks" || local.fleet
  patroni        = var.deployment == "nixos-ha"
  delivery       = var.deployment == "managed"
  zones          = module.network.zones
  private_subnet = module.network.private_subnet_ids
}

module "network" {
  source                  = "./modules/network"
  name                    = var.name
  availability_zone_count = local.patroni ? 3 : 2
}

locals {
  security_groups = toset(local.fleet ? [] : concat(
    ["execution", "database"],
    local.eks ? [] : ["frontend", "alb"],
    local.delivery ? ["delivery"] : []
  ))
  traffic = local.fleet ? {} : merge(
    {
      execution_database = { from = "execution", to = "database", port = 5432 }
    },
    local.eks ? {} : {
      frontend_db     = { from = "frontend", to = "database", port = 5432 }
      frontend_eval   = { from = "frontend", to = "execution", port = 20060 }
      frontend_worker = { from = "frontend", to = "execution", port = 20070 }
      alb_http        = { from = "alb", to = "frontend", port = 8080 }
      admin_https     = { from = "frontend", to = "alb", port = 443 }
    },
    local.patroni ? {
      etcd_client     = { from = "database", to = "database", port = 2379 }
      etcd_peer       = { from = "database", to = "database", port = 2380 }
      postgres_peer   = { from = "database", to = "database", port = 5432 }
      patroni_peer    = { from = "database", to = "database", port = 8008 }
      patroni_front   = { from = "frontend", to = "database", port = 8008 }
      patroni_execute = { from = "execution", to = "database", port = 8008 }
    } : {},
    local.delivery ? {
      lambda_https = { from = "delivery", to = "alb", port = 443 }
    } : {}
  )
}

resource "aws_security_group" "role" {
  for_each    = local.security_groups
  name        = "${var.name}-${each.key}"
  description = "Hydra ${each.key} traffic"
  vpc_id      = module.network.vpc_id
}

resource "aws_vpc_security_group_egress_rule" "private" {
  for_each          = setsubtract(local.security_groups, ["alb", "delivery"])
  security_group_id = aws_security_group.role[each.key].id
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_vpc_security_group_ingress_rule" "role" {
  for_each                     = local.traffic
  security_group_id            = aws_security_group.role[each.value.to].id
  referenced_security_group_id = aws_security_group.role[each.value.from].id
  ip_protocol                  = "tcp"
  from_port                    = each.value.port
  to_port                      = each.value.port
}

resource "aws_vpc_security_group_egress_rule" "alb" {
  count                        = local.eks ? 0 : 1
  security_group_id            = aws_security_group.role["alb"].id
  referenced_security_group_id = aws_security_group.role["frontend"].id
  ip_protocol                  = "tcp"
  from_port                    = 8080
  to_port                      = 8080
}

resource "aws_vpc_security_group_egress_rule" "delivery" {
  count                        = local.delivery ? 1 : 0
  security_group_id            = aws_security_group.role["delivery"].id
  referenced_security_group_id = aws_security_group.role["alb"].id
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
}
