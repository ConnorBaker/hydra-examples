output "deployment" {
  description = "Non-secret input for the NixOS and EKS deployment tools."
  value = {
    name           = var.name
    profile        = var.deployment
    region         = var.region
    writer         = local.patroni ? "writer.hydra.internal" : aws_db_instance.hydra[0].address
    execution      = local.hosts.execution.address
    ssh_public_key = trimspace(var.ssh_public_key)
    nodes = {
      for name, host in local.hosts : name => {
        role        = host.role
        ip          = host.address
        instance_id = aws_instance.nixos[name].id
        root_volume = aws_instance.nixos[name].root_block_device[0].volume_id
      }
    }
  }
}

output "rds_admin_secret_arn" {
  value = local.patroni ? null : aws_db_instance.hydra[0].master_user_secret[0].secret_arn
}

output "alb_dns_name" {
  value = local.eks ? null : aws_lb.hydra[0].dns_name
}

output "hydra_hostname" {
  value = local.eks ? null : var.hydra_hostname
}

output "eks_cluster" {
  value = local.eks ? aws_eks_cluster.hydra[0].name : null
}

output "ecr_repository" {
  value = local.eks ? aws_ecr_repository.hydra[0].repository_url : null
}

output "trigger_queue_url" {
  value = local.delivery ? aws_sqs_queue.triggers[0].url : null
}

output "trigger_dlq_url" {
  value = local.delivery ? aws_sqs_queue.dead_letter[0].url : null
}
