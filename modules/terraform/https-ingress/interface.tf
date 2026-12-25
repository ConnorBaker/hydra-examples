variable "name" {
  description = "Load balancer and target group name."
  type        = string
}

variable "vpc_id" {
  description = "VPC for the load balancer and private DNS zone."
  type        = string
}

variable "private_subnet_ids" {
  description = "Subnets for the internal load balancer."
  type        = list(string)
}

variable "security_group_id" {
  description = "Load balancer security group."
  type        = string
}

variable "hydra_hostname" {
  description = "Private Hydra hostname covered by the listener certificate."
  type        = string
  nullable    = false
}

variable "certificate_arn" {
  description = "ACM certificate used by the HTTPS listener."
  type        = string
  nullable    = false
}

variable "gateway_port" {
  description = "Only the grouped guard or the legacy gateway port."
  type        = number
  default     = 8080
}

variable "health_path" {
  description = "Gateway readiness path for the selected deployment."
  type        = string
  default     = "/api/v1/jobsets"
}

variable "targets" {
  description = "Gateway instance IDs keyed by stable logical name."
  type        = map(string)
}

output "dns_name" {
  description = "Internal load balancer DNS name."
  value       = aws_lb.hydra.dns_name
}

output "hostname" {
  description = "Private hostname served by the HTTPS listener."
  value       = trimsuffix(aws_route53_record.hydra.fqdn, ".")
  depends_on  = [aws_lb_listener.https]
}

output "target_count" {
  description = "Number of registered Hydra gateways."
  value       = length(aws_lb_target_group_attachment.frontend)
}
