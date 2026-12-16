locals {
  fleet          = var.deployment == "eks-fleet"
  eks            = var.deployment == "eks" || local.fleet
  patroni        = var.deployment == "nixos-ha"
  delivery       = var.deployment == "managed"
  zones          = { for i, zone in slice(data.aws_availability_zones.available.names, 0, local.patroni ? 3 : 2) : tostring(i) => zone }
  private_subnet = { for i, zone in local.zones : i => aws_subnet.private[i].id }
}

data "aws_availability_zones" "available" {
  state = "available"

  filter {
    name   = "opt-in-status"
    values = ["opt-in-not-required"]
  }
}

resource "aws_vpc" "hydra" {
  cidr_block           = "10.42.0.0/16"
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = { Name = var.name }
}

resource "aws_internet_gateway" "hydra" {
  vpc_id = aws_vpc.hydra.id
}

resource "aws_subnet" "public" {
  for_each          = local.zones
  vpc_id            = aws_vpc.hydra.id
  availability_zone = each.value
  cidr_block        = cidrsubnet(aws_vpc.hydra.cidr_block, 8, 100 + tonumber(each.key))
}

resource "aws_subnet" "private" {
  for_each          = local.zones
  vpc_id            = aws_vpc.hydra.id
  availability_zone = each.value
  cidr_block        = cidrsubnet(aws_vpc.hydra.cidr_block, 8, tonumber(each.key))
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.hydra.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.hydra.id
  }
}

resource "aws_route_table_association" "public" {
  for_each       = local.zones
  subnet_id      = aws_subnet.public[each.key].id
  route_table_id = aws_route_table.public.id
}

resource "aws_eip" "nat" {
  for_each = local.zones
  domain   = "vpc"
}

resource "aws_nat_gateway" "az" {
  for_each      = local.zones
  subnet_id     = aws_subnet.public[each.key].id
  allocation_id = aws_eip.nat[each.key].id
  depends_on    = [aws_internet_gateway.hydra]
}

resource "aws_route_table" "private" {
  for_each = local.zones
  vpc_id   = aws_vpc.hydra.id

  route {
    cidr_block     = "0.0.0.0/0"
    nat_gateway_id = aws_nat_gateway.az[each.key].id
  }
}

resource "aws_route_table_association" "private" {
  for_each       = local.zones
  subnet_id      = aws_subnet.private[each.key].id
  route_table_id = aws_route_table.private[each.key].id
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
  vpc_id      = aws_vpc.hydra.id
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
