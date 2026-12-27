terraform {
  required_version = ">= 1.7.0"
  required_providers {
    aws = {
      source  = "registry.terraform.io/hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = {
      Project    = var.name
      Deployment = "nixos-ha"
    }
  }
}

variable "region" {
  type    = string
  default = "us-east-2"
}

variable "name" {
  type    = string
  default = "hydra-nixos-ha"
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,19}[a-z0-9]$", var.name))
    error_message = "Use 3–21 lowercase letters, digits and hyphens, starting with a letter."
  }
}

variable "ssh_public_key" {
  type = string
}

variable "nixos_ami_id" {
  type    = string
  default = null
}

variable "nixos_ami_name" {
  type    = string
  default = "nixos/26.11*"
}

variable "static_fleet" {
  description = "Fresh grouped installs only. Choose 2, 4, 6 or 8 evaluator listeners (4 recommended), equally divided between two journals. Use new state; never change layouts in place."
  # Check the original value before any object conversion can drop extra
  # fields or silently turn quoted counts into numbers.
  type = any
  validation {
    condition = try(
      toset(keys(var.static_fleet)) == toset(["control", "evaluator", "worker"]) &&
      alltrue([for pool in values(var.static_fleet) : (
        toset(keys(pool)) == toset(["count", "disk_gib", "instance_type"]) &&
        pool.count != null && pool.count == tonumber(pool.count) &&
        pool.disk_gib != null && pool.disk_gib == tonumber(pool.disk_gib)
      )]),
      false
    )
    error_message = "Null and fixed layouts are unsupported. Set count, disk_gib and instance_type for exactly control, evaluator and worker in a fresh grouped deployment."
  }
}

variable "shared_evaluation" {
  description = "For fresh grouped deployments only. Share one journal for initial evaluations and reserve the second for authorized successors. Never change this on an existing installation."
  type        = bool
  default     = false
  nullable    = false
}

variable "receiver_ipv4" {
  description = "Optional private IPv4 of one independently provisioned cold receiver. Patroni HBA only; no host, ingress or database grants."
  type        = string
  default     = null
  validation {
    # The network's three private /24s, excluding AWS's first four and last
    # addresses and the virtual IP reserved by the upstream Patroni module.
    condition = var.receiver_ipv4 == null || (
      can(regex("^10[.]42[.][012][.]([4-9]|[1-9][0-9]|1[0-9]{2}|2[0-4][0-9]|25[0-4])$", var.receiver_ipv4)) &&
      var.receiver_ipv4 != "10.42.0.99"
    )
    error_message = "Choose a canonical private receiver address in 10.42.{0,1,2}.4–254, excluding 10.42.0.99."
  }
}

variable "fleet_history" {
  description = "Verified wireHistory. Keep null until admissions and the canary have been checked."
  type        = string
  default     = null
  validation {
    condition     = var.fleet_history == null || can(regex("^[0-9a-f]{64}$", var.fleet_history))
    error_message = "Expected the 64-digit lowercase executor history."
  }
}

variable "service_instance_type" {
  description = "Instance type for the three Patroni database hosts. Application nodes use static_fleet sizing."
  type        = string
  default     = "m7i.large"
}

variable "hydra_hostname" {
  type = string
}

variable "certificate_arn" {
  type = string
}

module "network" {
  source                  = "../../modules/terraform/network"
  name                    = var.name
  availability_zone_count = 3
}

module "binary_cache" {
  source          = "../../modules/terraform/binary-cache"
  name            = var.name
  region          = var.region
  vpc_id          = module.network.vpc_id
  route_table_ids = module.network.private_route_table_ids
}

module "hosts" {
  source                = "../../modules/terraform/nixos-ec2"
  name                  = var.name
  vpc_id                = module.network.vpc_id
  private_subnet_ids    = module.network.private_subnet_ids
  ssh_public_key        = var.ssh_public_key
  nixos_ami_id          = var.nixos_ami_id
  nixos_ami_name        = var.nixos_ami_name
  service_instance_type = var.service_instance_type
  cache_writer_policy   = module.binary_cache.writer_policy
  profile               = "nixos-ha"
  zones                 = module.network.zones
  vpc_cidr              = module.network.vpc_cidr
  static_fleet          = var.static_fleet
}

module "https_ingress" {
  source             = "../../modules/terraform/https-ingress"
  name               = var.name
  vpc_id             = module.network.vpc_id
  private_subnet_ids = values(module.network.private_subnet_ids)
  security_group_id  = module.hosts.security_group_ids["alb"]
  hydra_hostname     = var.hydra_hostname
  certificate_arn    = var.certificate_arn
  targets            = var.fleet_history == null ? {} : module.hosts.control_instance_ids
  gateway_port       = 8082
  health_path        = "/api/v1/ready"
}

output "deployment" {
  value = merge(
    {
      name           = var.name
      profile        = "nixos-ha"
      region         = var.region
      cache_bucket   = module.binary_cache.bucket
      writer         = "writer.hydra.internal"
      ssh_public_key = trimspace(var.ssh_public_key)
      nodes          = module.hosts.nodes
      ami            = module.hosts.ami
      static_fleet   = var.static_fleet
    },
    var.shared_evaluation ? { shared_evaluation = true } : {},
    var.receiver_ipv4 == null ? {} : { receiver_ipv4 = var.receiver_ipv4 }
  )
  precondition {
    condition     = var.receiver_ipv4 == null ? true : !contains([for node in module.hosts.nodes : node.ip], var.receiver_ipv4)
    error_message = "The independent receiver must not share an address with any fleet or database host."
  }
}

output "alb_dns_name" {
  value = module.https_ingress.dns_name
}

output "hydra_hostname" {
  value = var.hydra_hostname
}
