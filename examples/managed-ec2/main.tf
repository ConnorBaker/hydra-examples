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

provider "aws" {
  region = var.region
  default_tags {
    tags = {
      Project    = var.name
      Deployment = "managed-ec2"
    }
  }
}

variable "region" {
  type    = string
  default = "us-east-2"
}

variable "name" {
  type    = string
  default = "hydra-managed"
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

variable "db_instance_class" {
  type    = string
  default = "db.m7g.large"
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
  availability_zone_count = 2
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
  security_groups         = toset(["execution", "database", "frontend", "alb", "delivery"])
  hosts = {
    execution = { role = "execution", az = "0", address = "10.42.0.20" }
    front1    = { role = "frontend", az = "0", address = "10.42.0.21" }
    front2    = { role = "frontend", az = "1", address = "10.42.1.21" }
  }
  traffic = {
    execution_database = { from = "execution", to = "database", port = 5432 }
    frontend_db        = { from = "frontend", to = "database", port = 5432 }
    frontend_eval      = { from = "frontend", to = "execution", port = 20060 }
    frontend_worker    = { from = "frontend", to = "execution", port = 20070 }
    alb_http           = { from = "alb", to = "frontend", port = 8080 }
    admin_https        = { from = "frontend", to = "alb", port = 443 }
    lambda_https       = { from = "delivery", to = "alb", port = 443 }
  }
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

module "https_ingress" {
  source             = "../../modules/terraform/https-ingress"
  name               = var.name
  vpc_id             = module.network.vpc_id
  private_subnet_ids = values(module.network.private_subnet_ids)
  security_group_id  = module.hosts.security_group_ids["alb"]
  hydra_hostname     = var.hydra_hostname
  certificate_arn    = var.certificate_arn
  targets            = module.hosts.frontend_instance_ids
}

output "deployment" {
  value = {
    name           = var.name
    profile        = "managed-ec2"
    region         = var.region
    cache_bucket   = module.binary_cache.bucket
    writer         = module.postgres.writer
    execution      = "10.42.0.20"
    ssh_public_key = trimspace(var.ssh_public_key)
    nodes          = module.hosts.nodes
  }
}

output "rds_admin_secret_arn" {
  value = module.postgres.admin_secret_arn
}

output "alb_dns_name" {
  value = module.https_ingress.dns_name
}

output "hydra_hostname" {
  value = var.hydra_hostname
}

output "trigger_queue_url" {
  value = aws_sqs_queue.triggers.url
}

output "trigger_dlq_url" {
  value = aws_sqs_queue.dead_letter.url
}
