mock_provider "google" {
  mock_data "google_compute_subnetwork" {
    defaults = {
      ip_cidr_range = "10.40.1.0/24"
      network       = "https://www.googleapis.com/compute/v1/projects/replace-project-id/global/networks/private-vpc"
      self_link     = "https://www.googleapis.com/compute/v1/projects/replace-project-id/regions/us-central1/subnetworks/private-subnet"
    }
  }
}

variables {
  mode = jsondecode(file("vm.tfvars.json")).mode
  site = jsondecode(file("vm.tfvars.json")).site
}

run "private_pair" {
  command = plan
  assert {
    condition = (
      keys(output.hosts) == ["controller", "worker"] && output.cluster == null &&
      alltrue([for role, host in google_compute_instance.host : (
        length(host.network_interface[0].access_config) == 0 && host.network_interface[0].stack_type == "IPV4_ONLY" &&
        endswith(host.boot_disk[0].initialize_params[0].image, "/ubuntu-2404-lts-amd64") &&
        one(host.tags) == "${var.site.name}-${role}" && host.metadata["enable-oslogin"] == "TRUE"
      )]) &&
      google_compute_firewall.deny[0].direction == "INGRESS" && google_compute_firewall.deny[0].priority == 1 &&
      google_compute_firewall.deny[0].target_tags == toset(values(local.tags)) &&
      one(google_compute_firewall.deny[0].deny).protocol == "all" &&
      one(google_compute_firewall.deny[0].source_ranges) == "0.0.0.0/0"
    )
    error_message = "Expect two private OS Login hosts with a default ingress deny."
  }
  assert {
    condition = length(google_compute_firewall.allow) == 3 && alltrue([for role, rule in google_compute_firewall.allow : (
      rule.direction == "INGRESS" && rule.priority == 0 && one(rule.allow).protocol == "tcp" &&
      one(rule.allow).ports == tolist({ ssh = ["22"], worker = ["18060", "18070"], controller = ["18075"] }[role]) &&
      rule.source_ranges == (role == "ssh" ? toset([var.site.admin_cidr]) : null) &&
      rule.source_tags == (role == "ssh" ? null : toset([local.tags[role == "worker" ? "controller" : "worker"]])) &&
      rule.target_tags == toset(role == "ssh" ? values(local.tags) : [local.tags[role]])
    )])
    error_message = "Allow only administrator SSH and the three directed Hydra ports."
  }
}

run "private_standard" {
  command = plan
  variables {
    mode = jsondecode(file("kubernetes.tfvars.json")).mode
    site = jsondecode(file("kubernetes.tfvars.json")).site
  }
  assert {
    condition = (
      length(output.hosts) == 0 && output.cluster == var.site.name &&
      length(google_compute_firewall.allow) + length(google_compute_firewall.deny) == 0 &&
      alltrue([for c in google_container_cluster.hydra : (
        c.enable_autopilot != true && c.location == var.site.zone && c.initial_node_count == 2 &&
        c.node_config[0].service_account == var.site.node_service_account &&
        c.node_config[0].machine_type == "e2-standard-2" && c.node_config[0].image_type == "COS_CONTAINERD" &&
        !c.control_plane_endpoints_config[0].dns_endpoint_config[0].allow_external_traffic &&
        c.anonymous_authentication_config[0].mode == "LIMITED" &&
        !c.master_auth[0].client_certificate_config[0].issue_client_certificate &&
        c.private_cluster_config[0].enable_private_nodes && c.private_cluster_config[0].enable_private_endpoint &&
        c.master_authorized_networks_config[0].private_endpoint_enforcement_enabled &&
        one(c.master_authorized_networks_config[0].cidr_blocks).cidr_block == var.site.admin_cidr &&
        c.datapath_provider == "ADVANCED_DATAPATH" && c.ip_allocation_policy[0].stack_type == "IPV4" &&
        cidrcontains("10.0.0.0/8", c.ip_allocation_policy[0].cluster_ipv4_cidr_block) &&
        cidrcontains("10.0.0.0/8", c.ip_allocation_policy[0].services_ipv4_cidr_block)
      )])
    )
    error_message = "Expect a private zonal pair with enforced policy and private IPv4 addressing."
  }
}

run "unknown_mode" {
  command = plan
  variables { mode = "other" }
  expect_failures = [var.mode]
}

run "open_access" {
  command = plan
  variables { site = merge(jsondecode(file("vm.tfvars.json")).site, { admin_cidr = "0.0.0.0/0" }) }
  expect_failures = [var.site]
}

run "whole_admin_subnet" {
  command = plan
  variables { site = merge(jsondecode(file("vm.tfvars.json")).site, { admin_cidr = "10.40.0.0/24" }) }
  expect_failures = [var.site]
}

run "public_admin" {
  command = plan
  variables { site = merge(jsondecode(file("vm.tfvars.json")).site, { admin_cidr = "203.0.113.1/32" }) }
  expect_failures = [var.site]
}

run "missing_node_identity" {
  command = plan
  variables { mode = "kubernetes" }
  expect_failures = [google_container_cluster.hydra]
}

run "unsupported_private_range" {
  command = plan
  override_data {
    target = data.google_compute_subnetwork.vm
    values = { ip_cidr_range = "100.64.0.0/10", network = "projects/replace-project-id/global/networks/private-vpc" }
  }
  expect_failures = [data.google_compute_subnetwork.vm]
}
