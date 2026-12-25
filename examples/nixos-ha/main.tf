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
  description = "For fresh grouped installations choose 2, 4, 6 or 8 evaluator listeners (4 recommended), equally divided between two journals. Explicit null retains the legacy fixed layout. Do not change layouts in place."
  type        = any
  validation {
    condition = var.static_fleet == null ? true : try(
      toset(keys(var.static_fleet)) == toset(["control", "evaluator", "worker"]) &&
      alltrue([for pool in values(var.static_fleet) : (
        toset(keys(pool)) == toset(["count", "disk_gib", "instance_type"]) &&
        pool.count == tonumber(pool.count) && pool.disk_gib == tonumber(pool.disk_gib)
    )]), false)
    error_message = "Set count, disk_gib and instance_type for exactly control, evaluator and worker."
  }
}

variable "shared_evaluation" {
  description = "For fresh grouped deployments only. Share one journal for initial evaluations and reserve the second for authorized successors. Never change this on an existing installation."
  type        = bool
  default     = false
  nullable    = false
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

variable "execution_instance_type" {
  type    = string
  default = "m7i.xlarge"
}

variable "service_instance_type" {
  type    = string
  default = "m7i.large"
}

variable "execution_disk_gib" {
  type    = number
  default = 100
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
  source                  = "../../modules/terraform/nixos-ec2"
  name                    = var.name
  vpc_id                  = module.network.vpc_id
  private_subnet_ids      = module.network.private_subnet_ids
  ssh_public_key          = var.ssh_public_key
  nixos_ami_id            = var.nixos_ami_id
  nixos_ami_name          = var.nixos_ami_name
  execution_instance_type = var.execution_instance_type
  service_instance_type   = var.service_instance_type
  execution_disk_gib      = var.execution_disk_gib
  cache_writer_policy     = module.binary_cache.writer_policy
  profile                 = "nixos-ha"
  zones                   = module.network.zones
  vpc_cidr                = module.network.vpc_cidr
  static_fleet            = var.static_fleet
}

module "https_ingress" {
  source             = "../../modules/terraform/https-ingress"
  name               = var.name
  vpc_id             = module.network.vpc_id
  private_subnet_ids = values(module.network.private_subnet_ids)
  security_group_id  = module.hosts.security_group_ids["alb"]
  hydra_hostname     = var.hydra_hostname
  certificate_arn    = var.certificate_arn
  targets            = var.static_fleet == null || var.fleet_history != null ? module.hosts.frontend_instance_ids : {}
  gateway_port       = var.static_fleet == null ? 8080 : 8082
  health_path        = var.static_fleet == null ? "/api/v1/jobsets" : "/api/v1/ready"
}

output "deployment" {
  value = merge({
    name           = var.name
    profile        = "nixos-ha"
    region         = var.region
    cache_bucket   = module.binary_cache.bucket
    writer         = "writer.hydra.internal"
    execution      = var.static_fleet == null ? "10.42.0.20" : null
    ssh_public_key = trimspace(var.ssh_public_key)
    nodes          = module.hosts.nodes
    }, var.static_fleet == null ? {} : { static_fleet = var.static_fleet },
    var.shared_evaluation ? { shared_evaluation = true } : {},
  var.static_fleet == null ? {} : { ami = module.hosts.ami })
  precondition {
    condition     = !var.shared_evaluation || var.static_fleet != null
    error_message = "Shared evaluation requires a fresh grouped deployment."
  }
  precondition {
    condition     = var.fleet_history == null || var.static_fleet != null
    error_message = "A fixed deployment has no grouped history."
  }
}

output "alb_dns_name" {
  value = module.https_ingress.dns_name
}

output "hydra_hostname" {
  value = var.hydra_hostname
}
