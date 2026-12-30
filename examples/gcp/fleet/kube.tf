locals {
  pool_pattern     = "^[a-z][a-z0-9-]{0,29}[a-z0-9]$"
  builder_types    = ["e2-standard-4", "e2-standard-8"]
  cluster_name     = one(google_container_cluster.fleet[*].name)
  cluster_endpoint = local.kube ? "https://${google_container_cluster.fleet[0].private_cluster_config[0].private_endpoint}" : null
  service_groups   = local.kube ? { for i, zone in local.zones : "service${i + 1}" => zone } : {}
  repository       = local.kube ? "${local.region}-docker.pkg.dev/${var.site.project}/${google_artifact_registry_repository.kube[0].repository_id}/hydra" : null
  kube_scopes      = ["https://www.googleapis.com/auth/cloud-platform"]
}

resource "google_service_account" "kube_node" {
  count      = local.kube ? 1 : 0
  account_id = "${local.name}-node"
}

resource "google_project_iam_member" "kube_node" {
  count   = local.kube ? 1 : 0
  project = var.site.project
  role    = "roles/container.defaultNodeServiceAccount"
  member  = google_service_account.kube_node[0].member
}

resource "google_artifact_registry_repository" "kube" {
  count         = local.kube ? 1 : 0
  location      = local.region
  repository_id = local.name
  format        = "DOCKER"
  docker_config { immutable_tags = true }
}

resource "google_artifact_registry_repository_iam_member" "kube_pull" {
  count      = local.kube ? 1 : 0
  location   = local.region
  repository = google_artifact_registry_repository.kube[0].repository_id
  role       = "roles/artifactregistry.reader"
  member     = google_service_account.kube_node[0].member
}

resource "google_container_cluster" "fleet" {
  count                    = local.kube ? 1 : 0
  depends_on               = [google_project_iam_member.kube_node]
  name                     = local.name
  location                 = local.region
  node_locations           = local.zones
  deletion_protection      = false
  network                  = var.site.network
  subnetwork               = data.google_compute_subnetwork.fleet.self_link
  networking_mode          = "VPC_NATIVE"
  datapath_provider        = "ADVANCED_DATAPATH" # Dataplane V2 enforces NetworkPolicy.
  enable_l4_ilb_subsetting = true
  ip_allocation_policy {
    stack_type              = "IPV4"
    cluster_ipv4_cidr_block = "10.244.0.0/20"
  }
  private_cluster_config {
    enable_private_nodes    = true
    enable_private_endpoint = true
  }
  control_plane_endpoints_config {
    dns_endpoint_config { allow_external_traffic = false }
    ip_endpoints_config { enabled = true }
  }
  master_authorized_networks_config {
    private_endpoint_enforcement_enabled = true
    gcp_public_cidrs_access_enabled      = false
    cidr_blocks { cidr_block = var.site.admin_cidr }
  }
  anonymous_authentication_config { mode = "LIMITED" }
  master_auth {
    client_certificate_config { issue_client_certificate = false }
  }
  workload_identity_config { workload_pool = "${var.site.project}.svc.id.goog" }
  addons_config {
    horizontal_pod_autoscaling { disabled = false }
  }
  monitoring_config { enable_components = ["SYSTEM_COMPONENTS"] }
  release_channel { channel = "REGULAR" }

  # The pinned provider creates a temporary pool. Don't use the default Compute
  # identity even at bootstrap, or try to reconcile this pool after its removal.
  remove_default_node_pool = true
  initial_node_count       = 1
  node_config {
    service_account = google_service_account.kube_node[0].email
    oauth_scopes    = local.kube_scopes
    workload_metadata_config { mode = "GKE_METADATA" }
  }
  lifecycle {
    ignore_changes = [node_config]
    precondition {
      condition = alltrue([for block in [var.site.admin_cidr, var.site.subnet_cidr, var.site.client_cidr] :
      !cidrcontains("10.244.0.0/20", block) && !cidrcontains(block, "10.244.0.0/20")])
      error_message = "Reserve the private Pod range 10.244.0.0/20 for the cluster only."
    }
  }
}

resource "google_container_node_pool" "kube" {
  for_each = merge(
    { for name, zone in local.service_groups : name => { zones = [zone], builder = null, spot = false } },
    { for name, pool in local.pools : name => { zones = local.pool_zones[name], builder = pool, spot = pool.capacity_type == "SPOT" } }
  )
  depends_on     = [google_artifact_registry_repository_iam_member.kube_pull]
  name           = each.key
  cluster        = google_container_cluster.fleet[0].name
  location       = local.region
  node_locations = each.value.zones
  network_config { enable_private_nodes = true }

  # Initial counts are per zone, autoscaling limits are totals. GKE does not
  # necessarily add nodes below min without pending Pods. Round up at startup.
  max_pods_per_node  = each.value.builder == null ? 110 : 32 # /24 services, /26 builders
  node_count         = each.value.builder == null ? 1 : null
  initial_node_count = each.value.builder == null ? null : ceil(each.value.builder.min_nodes / length(each.value.zones))
  lifecycle {
    ignore_changes = [initial_node_count]
    precondition {
      condition     = each.value.builder == null ? true : ceil(each.value.builder.min_nodes / length(each.value.zones)) * length(each.value.zones) <= each.value.builder.max_nodes
      error_message = "GKE initializes selected zones equally. For an odd min_nodes across two zones, leave room for one more node at startup."
    }
  }
  dynamic "autoscaling" {
    for_each = each.value.builder[*]
    content {
      total_min_node_count = autoscaling.value.min_nodes
      total_max_node_count = autoscaling.value.max_nodes
      location_policy      = each.value.spot && autoscaling.value.min_nodes == 0 ? "ANY" : "BALANCED"
    }
  }
  management {
    auto_repair  = true
    auto_upgrade = true
  }
  node_config {
    machine_type    = each.value.builder == null ? "e2-standard-32" : local.shapes[each.key].instance_type
    image_type      = "COS_CONTAINERD"
    service_account = google_service_account.kube_node[0].email
    oauth_scopes    = local.kube_scopes
    spot            = each.value.spot
    labels          = each.value.builder == null ? { "hydra.io/service" = each.key } : { "hydra.io/builder" = each.key }
    boot_disk { size_gb = each.value.builder == null ? 128 : local.shapes[each.key].disk_gib }
    workload_metadata_config { mode = "GKE_METADATA" }
    dynamic "taint" {
      for_each = each.value.builder[*]
      content {
        key    = "hydra.io/builder"
        value  = each.key
        effect = "NO_SCHEDULE"
      }
    }
  }
}
