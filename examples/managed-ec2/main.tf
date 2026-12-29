terraform {
  required_version = ">= 1.7.0"
  required_providers {
    aws = {
      source  = "registry.terraform.io/hashicorp/aws"
      version = "~> 6.0"
    }
    archive = {
      source  = "registry.terraform.io/hashicorp/archive"
      version = "~> 2.7"
    }
  }
}

# Shared inputs, networking, binary cache and TLS gateway are in fleet.tf.
locals {
  profile                 = "managed-ec2"
  availability_zone_count = 2
}

variable "name" {
  type    = string
  default = "hydra-managed"
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,19}[a-z0-9]$", var.name))
    error_message = "Use 3–21 lowercase letters, digits and hyphens, starting with a letter."
  }
}

variable "warm_workers" {
  description = "Minimum running grouped workers under operator control. Does not reduce initial provisioning or retained disks."
  type        = number
  default     = 1
  validation {
    condition     = var.warm_workers >= 0 && var.warm_workers <= 32 && floor(var.warm_workers) == var.warm_workers
    error_message = "Expected a nonnegative integer worker floor up to 32."
  }
}

variable "db_instance_class" {
  type    = string
  default = "db.m7g.large"
}

module "hosts" {
  source              = "../../modules/terraform/nixos-ec2"
  name                = var.name
  vpc_id              = module.network.vpc_id
  private_subnet_ids  = module.network.private_subnet_ids
  ssh_public_key      = var.ssh_public_key
  nixos_ami_id        = var.nixos_ami_id
  nixos_ami_name      = var.nixos_ami_name
  cache_writer_policy = module.binary_cache.writer_policy
  profile             = local.profile
  zones               = module.network.zones
  vpc_cidr            = module.network.vpc_cidr
  static_fleet        = var.static_fleet
}

resource "aws_vpc_security_group_egress_rule" "delivery" {
  security_group_id            = module.hosts.security_group_ids["delivery"]
  referenced_security_group_id = module.hosts.security_group_ids["alb"]
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
}

module "postgres" {
  source             = "../../modules/terraform/postgres"
  name               = var.name
  instance_class     = var.db_instance_class
  private_subnet_ids = values(module.network.private_subnet_ids)
  security_group_id  = module.hosts.security_group_ids["database"]
}

output "deployment" {
  value = merge({
    name           = var.name
    profile        = local.profile
    region         = var.region
    cache_bucket   = module.binary_cache.bucket
    writer         = module.postgres.writer
    ssh_public_key = trimspace(var.ssh_public_key)
    nodes          = module.hosts.nodes
    ami            = module.hosts.ami
    static_fleet   = var.static_fleet
    warm_workers   = var.warm_workers
  }, var.shared_evaluation ? { shared_evaluation = true } : {})
  precondition {
    condition     = var.warm_workers <= var.static_fleet.worker.count
    error_message = "Worker floor exceeds the installed worker count."
  }
}

output "rds_admin_secret_arn" {
  value = module.postgres.admin_secret_arn
}

output "trigger_queue_url" {
  value = aws_sqs_queue.triggers.url
}

output "trigger_dlq_url" {
  value = aws_sqs_queue.dead_letter.url
}
