# The XML API permits plain HTTP unless this project policy is enforced.
data "google_project_organization_policy" "store_tls" {
  project    = var.site.project
  constraint = "constraints/storage.secureHttpTransport"
}

resource "google_storage_bucket" "cache" {
  name                        = "hydra-${local.name}-cache"
  location                    = upper(local.region)
  public_access_prevention    = "enforced"
  uniform_bucket_level_access = true
  force_destroy               = false

  # Preserve replaced and deleted generations for 30 days.
  versioning { enabled = true }
  soft_delete_policy { retention_duration_seconds = 30 * 24 * 60 * 60 }

  ip_filter {
    mode                           = "Enabled"
    allow_cross_org_vpcs           = false
    allow_all_service_agent_access = false
    vpc_network_sources {
      network = "projects/${var.site.project}/global/networks/${var.site.network}"
      allowed_ip_cidr_ranges = concat(
        [var.site.subnet_cidr, var.site.admin_cidr],
        local.kube ? google_container_cluster.fleet[*].ip_allocation_policy[0].cluster_ipv4_cidr_block : ["${var.site.receiver_ipv4}/32"]
      )
    }
  }

  lifecycle {
    precondition {
      condition     = try(data.google_project_organization_policy.store_tls.boolean_policy[0].enforced, false)
      error_message = "Require an explicit project policy enforcing constraints/storage.secureHttpTransport."
    }
  }
}

resource "google_service_account" "writer" {
  account_id = "cache-${local.name}-writer"
}

resource "google_service_account" "reader" {
  account_id = "cache-${local.name}-reader"
}

locals {
  store_grants = {
    writer = { account = google_service_account.writer, role = google_project_iam_custom_role.publisher.name }
    reader = { account = google_service_account.reader, role = "roles/storage.objectViewer" }
  }
  cache = {
    bucket  = google_storage_bucket.cache.name
    account = var.site.project
    writer  = google_service_account.writer.email
    reader  = google_service_account.reader.email
    tenant  = ""
  }
}

# GCS replacement requires objects.delete; do not grant restore, bucket
# administration or project-wide access to the publisher.
resource "google_project_iam_custom_role" "publisher" {
  role_id     = "${local.name}Publisher"
  title       = "${local.name} Nix publisher"
  permissions = ["storage.objects.get", "storage.objects.list", "storage.objects.create", "storage.objects.update", "storage.objects.delete"]
}

resource "google_storage_bucket_iam_member" "cache" {
  for_each = local.store_grants
  bucket   = google_storage_bucket.cache.name
  role     = each.value.role
  member   = "serviceAccount:${each.value.account.email}"
}

resource "google_service_account_iam_member" "cache" {
  for_each           = local.kube ? local.store_grants : {}
  service_account_id = each.value.account.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "serviceAccount:${google_container_cluster.fleet[0].workload_identity_config[0].workload_pool}[hydra-fleet/hydra-cache-${each.key}]"
}
