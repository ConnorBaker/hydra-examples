variables {
  fleet = {
    cluster         = "fixture"
    region          = "us-east-2"
    endpoint        = "https://fixture.example.invalid"
    vpc_id          = "vpc-12345678"
    vpc_cidr        = "10.42.0.0/16"
    alb_role_arn    = "arn:aws:iam::123456789012:role/fixture-alb"
    hostname        = "hydra.example.internal"
    certificate_arn = "arn:aws:acm:us-east-2:123456789012:certificate/11111111-2222-3333-4444-555555555555"
    route53_zone_id = "ZPRIVATE"
  }
  ingress = { uid = "uid-1", dns_name = "internal-fixture.us-east-2.elb.amazonaws.com" }
}

mock_provider "aws" {
  mock_data "aws_eks_cluster" {
    defaults = {
      arn        = "arn:aws:eks:us-east-2:123456789012:cluster/fixture"
      endpoint   = "https://fixture.example.invalid"
      status     = "ACTIVE"
      vpc_config = [{ vpc_id = "vpc-12345678", cluster_security_group_id = "sg-12345678", control_plane_egress_mode = "AWS_DEFAULT", endpoint_private_access = true, endpoint_public_access = false, public_access_cidrs = [], subnet_ids = ["subnet-12345678", "subnet-87654321"], security_group_ids = [] }]
    }
  }
  mock_data "aws_route53_zone" {
    defaults = { zone_id = "ZPRIVATE" }
  }
  mock_data "aws_lbs" {
    defaults = { arns = ["arn:aws:elasticloadbalancing:us-east-2:123456789012:loadbalancer/app/gateway/1234567812345678"] }
  }
  mock_data "aws_lb" {
    defaults = {
      internal = true, vpc_id = "vpc-12345678", load_balancer_type = "application"
      dns_name = "internal-fixture.us-east-2.elb.amazonaws.com", zone_id = "ZALB"
      tags     = { "elbv2.k8s.aws/cluster" = "fixture", "ingress.k8s.aws/stack" = "hydra-fleet/gateway" }
    }
  }
}

run "private_gateway_alias" {
  command = plan
  assert {
    condition = (
      data.aws_eks_cluster.fleet.name == "fixture" &&
      data.aws_route53_zone.fleet.name == var.fleet.hostname && data.aws_route53_zone.fleet.private_zone &&
      data.aws_route53_zone.fleet.vpc_id == var.fleet.vpc_id &&
      data.aws_route53_zone.fleet.tags["Project"] == "fixture" && data.aws_route53_zone.fleet.tags["Deployment"] == "eks-fleet" &&
      data.aws_lbs.gateway.tags["elbv2.k8s.aws/cluster"] == "fixture" &&
      data.aws_lbs.gateway.tags["ingress.k8s.aws/stack"] == "hydra-fleet/gateway" &&
      output.binding.fleet.vpc_cidr == var.fleet.vpc_cidr &&
      output.binding.alb_arn == one(data.aws_lbs.gateway.arns) && output.binding.ingress.uid == "uid-1"
    )
    error_message = "Expected exact private zone and controller selectors and an auditable binding."
  }
  assert {
    condition = (
      aws_route53_record.gateway.zone_id == "ZPRIVATE" && aws_route53_record.gateway.name == "hydra.example.internal" &&
      aws_route53_record.gateway.type == "A" && !aws_route53_record.gateway.allow_overwrite &&
      one(aws_route53_record.gateway.alias).name == var.ingress.dns_name &&
      one(aws_route53_record.gateway.alias).zone_id == "ZALB" && one(aws_route53_record.gateway.alias).evaluate_target_health
    )
    error_message = "Expected only the private A alias, with the ALB canonical zone, target health and no adoption."
  }
}

run "disabled_ingress_is_not_a_delete_switch" {
  command = plan
  variables {
    fleet = {
      cluster  = "fixture", region = "us-east-2", endpoint = "https://fixture.example.invalid"
      vpc_id   = "vpc-12345678", vpc_cidr = "10.42.0.0/16", alb_role_arn = "arn:aws:iam::123456789012:role/fixture-alb"
      hostname = null, certificate_arn = null, route53_zone_id = null
    }
  }
  expect_failures = [var.fleet]
}

run "not_a_vpc_cidr" {
  command = plan
  variables {
    fleet = {
      cluster         = "fixture", region = "us-east-2", endpoint = "https://fixture.example.invalid"
      vpc_id          = "vpc-12345678", vpc_cidr = "0.0.0.0/0", alb_role_arn = "arn:aws:iam::123456789012:role/fixture-alb"
      hostname        = "hydra.example.internal", route53_zone_id = "ZPRIVATE"
      certificate_arn = "arn:aws:acm:us-east-2:123456789012:certificate/11111111-2222-3333-4444-555555555555"
    }
  }
  expect_failures = [var.fleet]
}

run "malformed_certificate" {
  command = plan
  variables {
    fleet = {
      cluster         = "fixture", region = "us-east-2", endpoint = "https://fixture.example.invalid"
      vpc_id          = "vpc-12345678", vpc_cidr = "10.42.0.0/16", alb_role_arn = "arn:aws:iam::123456789012:role/fixture-alb"
      hostname        = "hydra.example.internal", route53_zone_id = "ZPRIVATE"
      certificate_arn = "arn:aws:acm:us-east-2:123456789012:certificate/deadbeef"
    }
  }
  expect_failures = [var.fleet]
}

run "wrong_certificate_region" {
  command = plan
  variables {
    fleet = {
      cluster         = "fixture", region = "us-east-2", endpoint = "https://fixture.example.invalid"
      vpc_id          = "vpc-12345678", vpc_cidr = "10.42.0.0/16", alb_role_arn = "arn:aws:iam::123456789012:role/fixture-alb"
      hostname        = "hydra.example.internal", route53_zone_id = "ZPRIVATE"
      certificate_arn = "arn:aws:acm:us-west-2:123456789012:certificate/11111111-2222-3333-4444-555555555555"
    }
  }
  expect_failures = [data.aws_eks_cluster.fleet]
}

run "wrong_certificate_account" {
  command = plan
  variables {
    fleet = {
      cluster         = "fixture", region = "us-east-2", endpoint = "https://fixture.example.invalid"
      vpc_id          = "vpc-12345678", vpc_cidr = "10.42.0.0/16", alb_role_arn = "arn:aws:iam::123456789012:role/fixture-alb"
      hostname        = "hydra.example.internal", route53_zone_id = "ZPRIVATE"
      certificate_arn = "arn:aws:acm:us-east-2:210987654321:certificate/11111111-2222-3333-4444-555555555555"
    }
  }
  expect_failures = [data.aws_eks_cluster.fleet]
}

run "foreign_account" {
  command = plan
  override_data {
    target = data.aws_eks_cluster.fleet
    values = {
      arn    = "arn:aws:eks:us-east-2:210987654321:cluster/fixture", endpoint = "https://fixture.example.invalid"
      status = "ACTIVE", vpc_config = [{ vpc_id = "vpc-12345678", cluster_security_group_id = "sg-12345678", control_plane_egress_mode = "AWS_DEFAULT", endpoint_private_access = true, endpoint_public_access = false, public_access_cidrs = [], subnet_ids = ["subnet-12345678", "subnet-87654321"], security_group_ids = [] }]
    }
  }
  expect_failures = [data.aws_eks_cluster.fleet]
}

run "reused_cluster_name" {
  command = plan
  override_data {
    target = data.aws_eks_cluster.fleet
    values = {
      arn    = "arn:aws:eks:us-east-2:123456789012:cluster/fixture", endpoint = "https://replacement.example.invalid"
      status = "ACTIVE", vpc_config = [{ vpc_id = "vpc-12345678", cluster_security_group_id = "sg-12345678", control_plane_egress_mode = "AWS_DEFAULT", endpoint_private_access = true, endpoint_public_access = false, public_access_cidrs = [], subnet_ids = ["subnet-12345678", "subnet-87654321"], security_group_ids = [] }]
    }
  }
  expect_failures = [data.aws_eks_cluster.fleet]
}

run "wrong_private_zone" {
  command = plan
  override_data {
    target = data.aws_route53_zone.fleet
    values = { zone_id = "ZOTHER" }
  }
  expect_failures = [data.aws_route53_zone.fleet]
}

run "no_matching_alb" {
  command = plan
  override_data {
    target = data.aws_lbs.gateway
    values = { arns = [] }
  }
  expect_failures = [data.aws_lb.gateway]
}

run "ambiguous_controller_tags" {
  command = plan
  override_data {
    target = data.aws_lbs.gateway
    values = { arns = [
      "arn:aws:elasticloadbalancing:us-east-2:123456789012:loadbalancer/app/gateway/1234567812345678",
      "arn:aws:elasticloadbalancing:us-east-2:123456789012:loadbalancer/app/gateway/8765432187654321"
    ] }
  }
  expect_failures = [data.aws_lb.gateway]
}

run "wrong_region" {
  command = plan
  override_data {
    target = data.aws_lbs.gateway
    values = { arns = ["arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/gateway/1234567812345678"] }
  }
  expect_failures = [data.aws_lb.gateway]
}

run "stale_ingress_target" {
  command = plan
  variables {
    ingress = { uid = "uid-1", dns_name = "internal-replaced.us-east-2.elb.amazonaws.com" }
  }
  expect_failures = [data.aws_lb.gateway]
}

run "wrong_vpc" {
  command = plan
  override_data {
    target = data.aws_lb.gateway
    values = {
      internal = true, vpc_id = "vpc-87654321", load_balancer_type = "application"
      dns_name = "internal-fixture.us-east-2.elb.amazonaws.com", zone_id = "ZALB"
      tags     = { "elbv2.k8s.aws/cluster" = "fixture", "ingress.k8s.aws/stack" = "hydra-fleet/gateway" }
    }
  }
  expect_failures = [data.aws_lb.gateway]
}

run "public_alb" {
  command = plan
  override_data {
    target = data.aws_lb.gateway
    values = {
      internal = false, vpc_id = "vpc-12345678", load_balancer_type = "application"
      dns_name = "internal-fixture.us-east-2.elb.amazonaws.com", zone_id = "ZALB"
      tags     = { "elbv2.k8s.aws/cluster" = "fixture", "ingress.k8s.aws/stack" = "hydra-fleet/gateway" }
    }
  }
  expect_failures = [data.aws_lb.gateway]
}

run "retagged_after_discovery" {
  command = plan
  override_data {
    target = data.aws_lb.gateway
    values = {
      internal = true, vpc_id = "vpc-12345678", load_balancer_type = "application"
      dns_name = "internal-fixture.us-east-2.elb.amazonaws.com", zone_id = "ZALB"
      tags     = { "elbv2.k8s.aws/cluster" = "fixture", "ingress.k8s.aws/stack" = "other/gateway" }
    }
  }
  expect_failures = [data.aws_lb.gateway]
}

run "private_zone_is_not_the_target_zone" {
  command = plan
  override_data {
    target = data.aws_lb.gateway
    values = {
      internal = true, vpc_id = "vpc-12345678", load_balancer_type = "application"
      dns_name = "internal-fixture.us-east-2.elb.amazonaws.com", zone_id = "ZPRIVATE"
      tags     = { "elbv2.k8s.aws/cluster" = "fixture", "ingress.k8s.aws/stack" = "hydra-fleet/gateway" }
    }
  }
  expect_failures = [data.aws_lb.gateway]
}
