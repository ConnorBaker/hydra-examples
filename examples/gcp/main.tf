terraform {
  required_version = ">= 1.10.0"
  required_providers {
    google = {
      source  = "registry.terraform.io/hashicorp/google"
      version = "7.46.2"
    }
  }
}

variable "mode" {
  type     = string
  nullable = false
  validation {
    condition     = contains(["vm", "kubernetes"], var.mode)
    error_message = "Select vm or kubernetes for a fresh installation."
  }
}

variable "site" {
  type = object({
    project              = string
    zone                 = string
    name                 = string
    network              = string
    subnetwork           = string
    admin_cidr           = string
    node_service_account = optional(string)
  })
  validation {
    condition = var.site.network != "default" && length(var.site.name) <= 40 && alltrue([
      for name in [var.site.project, var.site.name, var.site.network, var.site.subnetwork] :
      can(regex("^[a-z]([a-z0-9-]*[a-z0-9])?$", name))
    ]) && can(regex("^[a-z]+-[a-z]+[0-9]+-[a-z]$", var.site.zone))
    error_message = "Supply project ID, name (≤40 characters), non-default VPC and subnet names, and a single zone."
  }
  validation {
    condition = try(endswith(var.site.admin_cidr, "/32") && anytrue([
      for net in ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"] : cidrcontains(net, var.site.admin_cidr)
    ]), false)
    error_message = "Use the trusted administrator's RFC1918 IPv4 /32."
  }
}

provider "google" {
  project = var.site.project
  region  = replace(var.site.zone, "/-[a-z]$/", "")
}

locals {
  tags = { for role in ["controller", "worker"] : role => "${var.site.name}-${role}" }
  ingress = {
    ssh        = { from = null, to = values(local.tags), ports = ["22"] }
    worker     = { from = [local.tags.controller], to = [local.tags.worker], ports = ["18060", "18070"] }
    controller = { from = [local.tags.worker], to = [local.tags.controller], ports = ["18075"] }
  }
}

resource "google_compute_firewall" "allow" {
  for_each      = { for name, rule in local.ingress : name => rule if var.mode == "vm" }
  name          = "${var.site.name}-to-${each.key}"
  network       = var.site.network
  direction     = "INGRESS"
  priority      = 0
  source_ranges = each.key == "ssh" ? [var.site.admin_cidr] : null
  source_tags   = each.value.from
  target_tags   = each.value.to
  allow {
    protocol = "tcp"
    ports    = each.value.ports
  }
}

# Take precedence over broad internal and SSH allows in the VPC.
resource "google_compute_firewall" "deny" {
  count         = var.mode == "vm" ? 1 : 0
  name          = "${var.site.name}-deny-other-ingress"
  network       = var.site.network
  direction     = "INGRESS"
  priority      = 1
  source_ranges = ["0.0.0.0/0"]
  target_tags   = values(local.tags)
  deny { protocol = "all" }
}

# GCP also permits non-RFC1918 primary ranges. Hydra's two-host
# initializer does not, so check the actual subnet before creating VMs.
data "google_compute_subnetwork" "vm" {
  count = var.mode == "vm" ? 1 : 0
  name  = var.site.subnetwork
  lifecycle {
    postcondition {
      condition = anytrue([
        for block in ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"] : cidrcontains(block, self.ip_cidr_range)
      ]) && !cidrcontains(self.ip_cidr_range, var.site.admin_cidr) && endswith(self.network, "/networks/${var.site.network}")
      error_message = "Select an RFC1918 VM subnet in the named VPC, separate from the admin address."
    }
  }
}

resource "google_compute_instance" "host" {
  for_each     = var.mode == "vm" ? local.tags : {}
  depends_on   = [google_compute_firewall.deny]
  name         = each.value
  tags         = [each.value]
  zone         = var.site.zone
  machine_type = "e2-standard-2"
  metadata     = { enable-oslogin = "TRUE" }
  boot_disk {
    initialize_params {
      image = "projects/ubuntu-os-cloud/global/images/family/ubuntu-2404-lts-amd64"
      size  = 50
    }
  }
  network_interface {
    network    = var.site.network
    subnetwork = data.google_compute_subnetwork.vm[0].self_link
    stack_type = "IPV4_ONLY"
  }
}

resource "google_container_cluster" "hydra" {
  count               = var.mode == "kubernetes" ? 1 : 0
  name                = var.site.name
  location            = var.site.zone
  network             = var.site.network
  subnetwork          = var.site.subnetwork
  deletion_protection = false
  initial_node_count  = 2
  datapath_provider   = "ADVANCED_DATAPATH" # Dataplane V2 enforces NetworkPolicy.
  ip_allocation_policy {
    stack_type               = "IPV4"
    cluster_ipv4_cidr_block  = "10.88.0.0/20"
    services_ipv4_cidr_block = "10.88.16.0/24"
  }
  private_cluster_config {
    enable_private_nodes    = true
    enable_private_endpoint = true
    master_ipv4_cidr_block  = "172.16.0.0/28"
  }
  control_plane_endpoints_config {
    dns_endpoint_config { allow_external_traffic = false }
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
  node_config {
    machine_type    = "e2-standard-2"
    image_type      = "COS_CONTAINERD"
    service_account = var.site.node_service_account
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]
    workload_metadata_config { mode = "GKE_METADATA" }
  }
  lifecycle {
    precondition {
      condition     = try(endswith(var.site.node_service_account, "@${var.site.project}.iam.gserviceaccount.com"), false)
      error_message = "Use a dedicated node service account from this project."
    }
  }
}

output "hosts" {
  value = { for role, host in google_compute_instance.host : role => host.network_interface[0].network_ip }
}

output "cluster" { value = one(google_container_cluster.hydra[*].name) }
