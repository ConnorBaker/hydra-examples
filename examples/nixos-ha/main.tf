terraform {
  required_version = ">= 1.7.0"
  required_providers {
    aws = {
      source  = "registry.terraform.io/hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

# Shared host pool, networking, cache and ingress are in fleet.tf.
locals {
  profile                 = "nixos-ha"
  database_instance_type  = var.service_instance_type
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

output "deployment" {
  value = merge(local.application, { writer = "writer.hydra.internal" },
  var.receiver_ipv4 == null ? {} : { receiver_ipv4 = var.receiver_ipv4 })
  precondition {
    condition     = var.receiver_ipv4 == null ? true : !contains([for node in module.hosts.nodes : node.ip], var.receiver_ipv4)
    error_message = "The independent receiver must not share an address with any fleet or database host."
  }
}
