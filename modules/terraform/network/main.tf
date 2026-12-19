locals {
  zones = { for index, zone in slice(data.aws_availability_zones.available.names, 0, var.availability_zone_count) : tostring(index) => zone }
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
  tags              = var.private_subnet_tags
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
