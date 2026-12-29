terraform {
  required_version = ">= 1.7.0"
  required_providers {
    aws = {
      source  = "registry.terraform.io/hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

# Shared inputs, networking, binary cache and TLS gateway are in fleet.tf.
locals {
  profile                 = "nixos-ha"
  availability_zone_count = 3
}

variable "name" {
  type    = string
  default = "hydra-nixos-ha"
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,19}[a-z0-9]$", var.name))
    error_message = "Use 3–21 lowercase letters, digits and hyphens, starting with a letter."
  }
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

variable "service_instance_type" {
  description = "Instance type for the three Patroni database hosts. Application nodes use static_fleet sizing."
  type        = string
  default     = "m7i.large"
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
  profile               = local.profile
  zones                 = module.network.zones
  vpc_cidr              = module.network.vpc_cidr
  static_fleet          = var.static_fleet
}

output "deployment" {
  value = merge(
    {
      name           = var.name
      profile        = local.profile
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
