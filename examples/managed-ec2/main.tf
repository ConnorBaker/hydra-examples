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

# Shared host pool, networking, cache and ingress are in fleet.tf.
locals {
  profile                 = "managed-ec2"
  database_instance_type  = null # No database hosts.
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
  value = merge(local.application, { writer = module.postgres.writer, warm_workers = var.warm_workers },
  var.hydra_project == "demo" ? {} : { workload_project = var.hydra_project })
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
