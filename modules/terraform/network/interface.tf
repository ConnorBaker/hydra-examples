terraform {
  required_version = ">= 1.7.0"
  required_providers {
    aws = {
      source  = "registry.terraform.io/hashicorp/aws"
      version = ">= 6.0"
    }
  }
}

variable "name" {
  description = "Resource name prefix."
  type        = string
}

variable "availability_zone_count" {
  description = "Number of availability zones with public/private subnets and per-zone NAT."
  type        = number
}

variable "private_subnet_tags" {
  description = "Optional tags applied to private subnets (for example EKS internal load balancer discovery)."
  type        = map(string)
  default     = {}
}

output "vpc_id" {
  description = "ID of the VPC."
  value       = aws_vpc.hydra.id
}

output "vpc_cidr" {
  description = "CIDR block of the VPC."
  value       = aws_vpc.hydra.cidr_block
}

output "zones" {
  description = "Availability zone names keyed by subnet index."
  value       = local.zones
}

output "private_subnet_ids" {
  description = "Private subnets keyed by index, with their routes installed."
  value       = { for index, subnet in aws_subnet.private : index => subnet.id }
  depends_on  = [aws_route_table_association.private]
}

output "private_route_table_ids" {
  description = "Private route table IDs for gateway endpoints."
  value       = [for route_table in aws_route_table.private : route_table.id]
}
