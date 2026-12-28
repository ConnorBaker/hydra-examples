terraform {
  required_version = ">= 1.11.0"
  required_providers {
    google = { source = "registry.terraform.io/hashicorp/google", version = "7.46.2" }
  }
}
locals {
  cloud          = "gcp"
  owner          = var.site.project
  sender_pattern = "^[a-z][a-z0-9-]{4,28}[a-z0-9]@[a-z][a-z0-9-]+[.]iam[.]gserviceaccount[.]com$"
}
provider "google" {
  project = local.owner
  region  = local.region
}
data "google_compute_subnetwork" "fleet" {
  name = var.site.subnetwork
  lifecycle {
    precondition {
      condition = (var.site.network != "default" && length(var.site.network) > 0 && can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", local.owner)) &&
      alltrue([for z in local.zones : startswith(z, "${local.region}-")]) && (local.kube || startswith(var.site.image, "projects/${local.owner}/global/images/")))
      error_message = "Select a nondefault VPC, zones within the region, one project ID and (for VMs) its pinned NixOS image."
    }
    postcondition {
      condition     = self.ip_cidr_range == var.site.subnet_cidr && self.private_ip_google_access && endswith(self.network, "/networks/${var.site.network}")
      error_message = "The dedicated /24 must be in this VPC with Private Google Access."
    }
  }
}
