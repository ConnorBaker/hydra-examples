variable "deployment" {
  description = "Topology to provision. Use a separate state/workspace for each deployment."
  type        = string
  validation {
    condition     = contains(["nixos-ha", "eks", "eks-fleet", "managed"], var.deployment)
    error_message = "Choose nixos-ha, eks, eks-fleet or managed."
  }
}

variable "region" {
  type    = string
  default = "us-east-2"
}

variable "name" {
  description = "Short resource prefix. Use a distinct name in each workspace."
  type        = string
  default     = "hydra-example"
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,19}[a-z0-9]$", var.name))
    error_message = "Use 3–21 lowercase letters, digits and hyphens, starting with a letter."
  }
}

variable "ssh_public_key" {
  description = "OpenSSH public key for the NixOS root login via Session Manager."
  type        = string
  default     = ""
}

variable "nixos_ami_id" {
  description = "Optional x86_64 ext4 NixOS AMI override, such as a private baked AMI."
  type        = string
  default     = null
}

variable "nixos_ami_name" {
  description = "Official NixOS AMI name filter used when nixos_ami_id is unset."
  type        = string
  default     = "nixos/26.11*"
}

variable "execution_instance_type" {
  type    = string
  default = "m7i.xlarge"
}

variable "fleet_keep_on_demand_warm" {
  description = "Keep one On-Demand builder ready. Disable to scale both builder groups down to zero."
  type        = bool
  default     = true
}

variable "fleet_burst_capacity_type" {
  description = "Capacity type of the elastic EKS builder group."
  type        = string
  default     = "SPOT"

  validation {
    condition     = contains(["SPOT", "ON_DEMAND"], var.fleet_burst_capacity_type)
    error_message = "Choose SPOT or ON_DEMAND for the burst builder group."
  }
}

variable "fleet_burst_instance_types" {
  description = "Interchangeable x86-64 burst instance types with the same vCPU and memory sizes."
  type        = list(string)
  default     = ["m7i.xlarge", "m7a.xlarge", "m6i.xlarge"]

  validation {
    condition     = length(var.fleet_burst_instance_types) > 0 && length(distinct(var.fleet_burst_instance_types)) == length(var.fleet_burst_instance_types)
    error_message = "Supply at least one instance type and avoid duplicates."
  }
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
  description = "Private ALB DNS name covered by the ACM certificate, required for EC2 frontend profiles."
  type        = string
  default     = null
}

variable "certificate_arn" {
  description = "Issued, publicly trusted ACM certificate in the deployment region, required for EC2 frontend profiles."
  type        = string
  default     = null
}

variable "eks_admin_principal_arn" {
  description = "IAM role or user ARN to administer EKS. Use the IAM role ARN for SSO or assumed roles."
  type        = string
  default     = null
}

variable "eks_admin_cidrs" {
  description = "Operator CIDRs for the public Kubernetes API endpoint. Leave empty for private-only."
  type        = list(string)
  default     = []
  validation {
    condition = alltrue([
      for cidr in var.eks_admin_cidrs : can(cidrhost(cidr, 0)) && !endswith(cidr, "/0")
    ])
    error_message = "Supply restricted operator CIDRs."
  }
}

variable "eks_version" {
  type    = string
  default = "1.37"
}

variable "db_instance_class" {
  type    = string
  default = "db.m7g.large"
}
