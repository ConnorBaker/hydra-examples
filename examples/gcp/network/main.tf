terraform {
  required_version = ">= 1.11.0"
  required_providers {
    google = { source = "registry.terraform.io/hashicorp/google", version = "7.46.2" }
  }
}

variable "site" {
  description = "Public, closed fleet input. Preserve profile-specific fields for the fleet root."
  type        = any
  nullable    = false
  validation {
    condition = try(
      contains(["nixos-ha", "managed", "kubernetes"], var.site.profile) &&
      var.site.ingress == false && try(var.site.delivery, false) == false &&
      can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.site.project)) &&
      length(var.site.region) > 0 && alltrue([for z in var.site.zones : startswith(z, "${var.site.region}-")]) &&
      alltrue([for reserved in ["googleapis.com", "google.internal", "sql-psa.goog", "pkg.dev", "hydra.internal", "cluster.local"] :
      var.site.hostname != reserved && !endswith(var.site.hostname, ".${reserved}")]) &&
      var.site.network != "default" && length(var.site.network) > 0 && length(var.site.subnetwork) > 0 &&
      can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?([.][a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", var.site.hostname)), false
    )
    error_message = "Use a fresh closed Google fleet sample with explicit project, custom network and subnet names and a private hostname."
  }
  validation {
    condition     = var.site.profile == "nixos-ha" ? var.psa_cidr == null : try(endswith(var.psa_cidr, "/24"), false)
    error_message = "Use psa_cidr (/24) for managed and kubernetes only."
  }
}

variable "psa_cidr" {
  description = "Dedicated unused Cloud SQL /24; omit for nixos-ha."
  type        = string
  default     = null
}

variable "gateway_ip" {
  description = "Only after separate DNS approval: the independently verified internal VIP."
  type        = string
  default     = null
  validation {
    condition = var.gateway_ip == null ? true : try(
      local.kube ? (
        cidrhost("${var.gateway_ip}/32", 0) == var.gateway_ip && cidrcontains(var.site.subnet_cidr, var.gateway_ip) &&
        !contains([for n in [0, 1, -2, -1] : cidrhost(var.site.subnet_cidr, n)], var.gateway_ip)
      ) : var.gateway_ip == cidrhost(var.site.subnet_cidr, 10), false
    )
    error_message = "Use the reserved VM .10 VIP or the observed usable GKE IPv4 address in the node /24."
  }
}

provider "google" {
  project = var.site.project
  region  = var.site.region
}

locals {
  sql  = var.site.profile != "nixos-ha"
  kube = var.site.profile == "kubernetes"
  pods = "10.244.0.0/20"
  ranges = concat(
    [var.site.admin_cidr, var.site.client_cidr, var.site.subnet_cidr], var.psa_cidr[*],
    local.kube ? [local.pods] : ["${var.site.receiver_ipv4}/32"],
    [for ip in try(var.site.supervisors, []) : "${ip}/32"]
  )
}

resource "google_compute_network" "fleet" {
  name                    = var.site.network
  auto_create_subnetworks = false
  lifecycle {
    precondition {
      condition = try(
        endswith(var.site.admin_cidr, "/32") && endswith(var.site.subnet_cidr, "/24") &&
        alltrue([for r in local.ranges : cidrsubnet(r, 0, 0) == r &&
          anytrue([for block in ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"] : cidrcontains(block, r)]) &&
          length([for other in local.ranges : other if cidrcontains(r, other)]) == 1
        ]), false
      )
      error_message = "Use disjoint canonical RFC1918 ranges: nodes /24, admin /32, clients, VM receiver and supervisors, PSA and GKE Pods (10.244.0.0/20)."
    }
  }
}

resource "google_compute_subnetwork" "nodes" {
  name                     = var.site.subnetwork
  region                   = var.site.region
  network                  = google_compute_network.fleet.id
  ip_cidr_range            = var.site.subnet_cidr
  private_ip_google_access = true
  # GKE owns its secondary ranges.
}

resource "google_compute_global_address" "sql" {
  count         = local.sql ? 1 : 0
  name          = "${var.site.name}-sql"
  address_type  = "INTERNAL"
  purpose       = "VPC_PEERING"
  network       = google_compute_network.fleet.id
  address       = cidrhost(var.psa_cidr, 0)
  prefix_length = 24
}

resource "google_service_networking_connection" "sql" {
  depends_on              = [google_compute_firewall.sql_deny]
  count                   = local.sql ? 1 : 0
  network                 = google_compute_network.fleet.id
  service                 = "servicenetworking.googleapis.com"
  update_on_creation_fail = false
  reserved_peering_ranges = [google_compute_global_address.sql[0].name]
}

# Cloud SQL implicitly admits RFC1918. No standing recovery or supervisor grant.
resource "google_compute_firewall" "sql_deny" {
  count              = local.sql ? 1 : 0
  name               = "${var.site.name}-deny-psa"
  network            = google_compute_network.fleet.name
  direction          = "EGRESS"
  priority           = 1
  destination_ranges = [var.psa_cidr]
  deny { protocol = "all" }
}

resource "google_compute_firewall" "sql_allow" {
  for_each           = local.sql ? toset(["admin", "app"]) : toset([])
  name               = "${var.site.name}-sql-${each.key}"
  network            = google_compute_network.fleet.name
  direction          = "EGRESS"
  priority           = 0
  destination_ranges = [var.psa_cidr]
  source_ranges      = each.key == "admin" ? [var.site.admin_cidr] : [local.kube ? local.pods : var.site.subnet_cidr]
  target_tags        = each.key == "app" && !local.kube ? [for role in ["control", "evaluator", "worker"] : "${var.site.name}-${role}"] : null
  allow {
    protocol = "tcp"
    ports    = ["5432"]
  }
}

resource "google_dns_managed_zone" "gateway" {
  name          = "${var.site.name}-gateway"
  dns_name      = "${var.site.hostname}."
  visibility    = "private"
  force_destroy = false
  private_visibility_config {
    networks { network_url = google_compute_network.fleet.id }
  }
}

resource "google_dns_record_set" "gateway" {
  # Authoritative provider: publish with create-only permissions (see README).
  for_each     = toset(var.gateway_ip[*])
  managed_zone = google_dns_managed_zone.gateway.name
  name         = google_dns_managed_zone.gateway.dns_name
  type         = "A"
  ttl          = 60
  rrdatas      = [each.key]
  lifecycle { prevent_destroy = true }
}

output "site" {
  description = "Public fleet site; wrap once as {site: ...} for fleet.tfvars.json."
  value = merge(var.site, {
    network     = google_compute_network.fleet.name
    subnetwork  = google_compute_subnetwork.nodes.name
    subnet_cidr = google_compute_subnetwork.nodes.ip_cidr_range
  })
}
