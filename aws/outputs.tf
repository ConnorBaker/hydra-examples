output "deployment" {
  description = "Non-secret input for the NixOS and EKS deployment tools."
  value = {
    name           = var.name
    profile        = var.deployment
    region         = var.region
    cache_bucket   = module.binary_cache.bucket
    writer         = local.fleet ? null : local.patroni ? "writer.hydra.internal" : module.postgres[0].writer
    execution      = local.fleet ? null : local.hosts.execution.address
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
  value = local.patroni || local.fleet ? null : module.postgres[0].admin_secret_arn
}

output "alb_dns_name" {
  value = local.eks ? null : module.https_ingress[0].dns_name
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

output "eks_fleet" {
  value = local.fleet ? {
    cluster      = aws_eks_cluster.hydra[0].name
    version      = var.eks_version
    endpoint     = aws_eks_cluster.hydra[0].endpoint
    zones        = values(local.zones)
    region       = var.region
    repository   = aws_ecr_repository.hydra[0].repository_url
    cache_bucket = module.binary_cache.bucket
    worker_group = { for name, group in aws_eks_node_group.builder : name => group.node_group_name }
    worker_capacity = {
      for name, worker in local.fleet_workers : name => {
        min_size      = worker.minimum
        capacity_type = worker.capacity_type
      }
    }
  } : null
}
