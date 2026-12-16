variable "name" {
  description = "Database instance identifier."
  type        = string
}

variable "instance_class" {
  description = "RDS instance class."
  type        = string
}

variable "private_subnet_ids" {
  description = "Subnets for the Multi-AZ database."
  type        = list(string)
}

variable "security_group_id" {
  description = "Database security group."
  type        = string
}

output "writer" {
  description = "RDS writer DNS name."
  value       = aws_db_instance.hydra.address
}

output "admin_secret_arn" {
  description = "Secrets Manager ARN for initial database administration."
  value       = aws_db_instance.hydra.master_user_secret[0].secret_arn
}

output "multi_az" {
  description = "Whether the database uses Multi-AZ failover."
  value       = aws_db_instance.hydra.multi_az
}
