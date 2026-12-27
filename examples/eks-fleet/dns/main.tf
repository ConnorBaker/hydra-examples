# Apply separately, after the controller has published the Ingress target.
terraform {
  required_version = ">= 1.7.0"
  required_providers {
    aws = {
      source  = "registry.terraform.io/hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

variable "fleet" {
  description = "Ingress-enabled identity from the selected cluster root's eks_fleet output."
  type = object({
    cluster         = string
    endpoint        = string
    region          = string
    vpc_id          = string
    vpc_cidr        = string
    alb_role_arn    = string
    hostname        = string
    certificate_arn = string
    route53_zone_id = string
  })
  nullable = false
  validation {
    condition = (
      can(regex("^[a-z][a-z0-9-]{1,19}[a-z0-9]$", var.fleet.cluster)) &&
      can(regex("^https://[A-Za-z0-9.-]+$", var.fleet.endpoint)) &&
      can(regex("^[a-z0-9-]+$", var.fleet.region)) &&
      can(regex("^vpc-[0-9a-f]+$", var.fleet.vpc_id)) &&
      can(cidrnetmask(var.fleet.vpc_cidr)) && can(regex("/(1[6-9]|2[0-8])$", var.fleet.vpc_cidr)) &&
      can(regex("^arn:[a-z0-9-]+:iam::[0-9]{12}:role/${var.fleet.cluster}-alb$", var.fleet.alb_role_arn))
    )
    error_message = "Expected the EKS cluster, endpoint, region, VPC, IPv4 VPC CIDR and matching controller role."
  }
  validation {
    condition = (
      can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", var.fleet.hostname)) &&
      can(regex("^Z[A-Z0-9]+$", var.fleet.route53_zone_id)) &&
      can(regex("^arn:[a-z0-9-]+:acm:[a-z0-9-]+:[0-9]{12}:certificate/[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$", var.fleet.certificate_arn))
    )
    error_message = "Disabled or incomplete ingress: do not apply the DNS root."
  }
}

variable "ingress" {
  description = "Observed hydra-fleet/gateway Ingress identity and single hostname."
  type = object({
    uid      = string
    dns_name = string
  })
  nullable = false
  validation {
    condition     = can(regex("^[a-z0-9-]+$", var.ingress.uid)) && can(regex("^[A-Za-z0-9-]+([.][A-Za-z0-9-]+)+$", var.ingress.dns_name))
    error_message = "Expected a live Ingress UID and ALB hostname."
  }
}

# Take the account from the infrastructure's role, not the ambient AWS profile.
locals {
  role       = split(":", var.fleet.alb_role_arn)
  partition  = local.role[1]
  account_id = local.role[4]
  scope      = "${var.fleet.region}:${local.account_id}"
}

provider "aws" {
  region              = var.fleet.region
  allowed_account_ids = [local.account_id]
}

data "aws_eks_cluster" "fleet" {
  name = var.fleet.cluster

  lifecycle {
    postcondition {
      condition = (
        self.arn == "arn:${local.partition}:eks:${local.scope}:cluster/${var.fleet.cluster}" &&
        self.status == "ACTIVE" && self.endpoint == var.fleet.endpoint &&
        self.vpc_config[0].vpc_id == var.fleet.vpc_id &&
        startswith(var.fleet.certificate_arn, "arn:${local.partition}:acm:${local.scope}:certificate/")
      )
      error_message = "Wrong AWS account, region, cluster, endpoint, VPC or certificate scope."
    }
  }
}

# Look up an exact private apex and VPC association, then require the original
# zone ID. An ID-only lookup would not establish the association.
data "aws_route53_zone" "fleet" {
  name         = var.fleet.hostname
  private_zone = true
  vpc_id       = data.aws_eks_cluster.fleet.vpc_config[0].vpc_id
  tags = {
    Project    = var.fleet.cluster
    Deployment = "eks-fleet"
  }

  lifecycle {
    postcondition {
      condition     = self.zone_id == var.fleet.route53_zone_id
      error_message = "Not the private hosted zone created for this fleet."
    }
  }
}

locals {
  controller_tags = {
    "elbv2.k8s.aws/cluster" = data.aws_eks_cluster.fleet.name
    "ingress.k8s.aws/stack" = "hydra-fleet/gateway"
  }
}

data "aws_lbs" "gateway" {
  tags = local.controller_tags
}

data "aws_lb" "gateway" {
  arn = one(data.aws_lbs.gateway.arns)

  lifecycle {
    precondition {
      condition     = length(data.aws_lbs.gateway.arns) == 1
      error_message = "Expected exactly one load balancer with both controller tags."
    }
    postcondition {
      condition = (
        startswith(self.arn, "arn:${local.partition}:elasticloadbalancing:${local.scope}:loadbalancer/app/") &&
        alltrue([for k, v in local.controller_tags : lookup(self.tags, k, null) == v]) &&
        self.internal && self.load_balancer_type == "application" && self.vpc_id == var.fleet.vpc_id &&
        self.dns_name == var.ingress.dns_name && can(regex("^Z[A-Z0-9]+$", self.zone_id)) &&
        self.zone_id != var.fleet.route53_zone_id
      )
      error_message = "Foreign, public, stale or replaced ALB. Recheck the Ingress and controller."
    }
  }
}

resource "aws_route53_record" "gateway" {
  zone_id         = data.aws_route53_zone.fleet.zone_id
  name            = var.fleet.hostname
  type            = "A"
  allow_overwrite = false

  alias {
    name                   = data.aws_lb.gateway.dns_name
    zone_id                = data.aws_lb.gateway.zone_id
    evaluate_target_health = true
  }

  lifecycle {
    # Only lift for a reviewed, alias-only teardown (see README).
    prevent_destroy = true
  }
}

output "binding" {
  value = {
    fleet   = var.fleet
    ingress = var.ingress
    alb_arn = data.aws_lb.gateway.arn
  }
}
