locals {
  vm_types = {
    control   = ["n2-standard-2", "n2-standard-4"]
    evaluator = ["n2-highmem-2", "n2-highmem-4"]
    worker    = ["n2-custom-8-16384", "n2-custom-16-32768"]
    database  = ["n2-standard-2"]
  }
  vm_nodes = { for name, node in local.nodes : name => merge(node, {
    instance_id     = google_compute_instance.vm[name].instance_id
    disk_id         = tostring(google_compute_disk.vm[name].disk_id)
    source_image_id = tostring(google_compute_disk.vm[name].source_image_id)
    resource        = google_compute_instance.vm[name].name
    root_volume     = google_compute_disk.vm[name].name
  }) }

  vm_ingress = local.vm && var.site.ingress
  vm_vip     = cidrhost(var.site.subnet_cidr, 10)
  vm_controls = { for name, node in local.nodes : node.az => name...
    if local.vm_ingress && node.role == "control"
  }
  vm_roles = { for node in local.nodes : node.role => "${node.ip}/32"... }
  vm_sources = merge(local.vm_roles, {
    operator = concat([var.site.admin_cidr], [for ip in var.site.supervisors : "${ip}/32"])
    receiver = ["${var.site.receiver_ipv4}/32"]
    client   = [var.site.client_cidr]
    probe    = ["35.191.0.0/16"]
  })
  # Cloud SQL isn't a VM firewall target. No HTTPS clients or probes until admission.
  vm_flows = merge(
    { for key, flow in local.flows : key => flow
      if contains(keys(local.vm_roles), flow.to) && (tonumber(flow.port) != 443 || local.vm_ingress)
    },
    local.vm_ingress ? { vm_probe = { from = "probe", to = "control", port = 443 } } : {}
  )
}

# This /24 is dedicated to the fleet. Deny even if a role tag is removed.
resource "google_compute_firewall" "vm_deny" {
  count              = local.vm ? 1 : 0
  name               = "${local.name}-deny-other-ingress"
  network            = var.site.network
  direction          = "INGRESS"
  priority           = 1
  source_ranges      = ["0.0.0.0/0"]
  destination_ranges = [var.site.subnet_cidr]
  deny { protocol = "all" }
}

resource "google_compute_firewall" "vm_allow" {
  for_each           = local.vm_flows
  name               = "${local.name}-${each.value.from}-${each.value.to}-${each.value.port}"
  network            = var.site.network
  direction          = "INGRESS"
  priority           = 0
  source_ranges      = local.vm_sources[each.value.from]
  destination_ranges = tonumber(each.value.port) == 443 ? ["${local.vm_vip}/32"] : local.vm_roles[each.value.to]
  target_tags        = ["${local.name}-${each.value.to}"]
  allow {
    protocol = "tcp"
    ports    = [tostring(each.value.port)]
  }
}

resource "google_compute_disk" "vm" {
  for_each        = local.nodes
  name            = "${local.name}-${each.key}-root"
  zone            = each.value.az
  type            = "pd-balanced"
  size            = each.value.disk_gib
  image           = var.site.image
  deletion_policy = each.value.role == "database" ? "ABANDON" : "DELETE"
}

resource "google_compute_instance" "vm" {
  for_each     = local.nodes
  depends_on   = [google_compute_firewall.vm_deny]
  name         = "${local.name}-${each.key}"
  zone         = each.value.az
  machine_type = local.shapes[each.value.role].instance_type
  tags         = ["${local.name}-${each.value.role}"]
  metadata = {
    enable-oslogin         = "FALSE"
    block-project-ssh-keys = "TRUE"
    ssh-keys               = "root:${trimspace(var.site.ssh_public_key)}"
  }
  boot_disk {
    source      = google_compute_disk.vm[each.key].self_link
    auto_delete = false
  }
  network_interface {
    network    = var.site.network
    subnetwork = data.google_compute_subnetwork.fleet.self_link
    network_ip = each.value.ip
    stack_type = "IPV4_ONLY"
  }
  dynamic "service_account" {
    for_each = each.value.role == "worker" ? [google_service_account.writer.email] : []
    content {
      email  = service_account.value
      scopes = ["https://www.googleapis.com/auth/cloud-platform"]
    }
  }
}

# Reserve the private address while closed, without a forwarding rule or backends.
resource "google_compute_address" "vm" {
  count        = local.vm ? 1 : 0
  name         = "${local.name}-https"
  region       = local.region
  address_type = "INTERNAL"
  subnetwork   = data.google_compute_subnetwork.fleet.self_link
  address      = local.vm_vip
}

resource "google_compute_instance_group" "vm" {
  for_each  = local.vm_controls
  name      = "${local.name}-control-${each.key}"
  zone      = each.key
  instances = [for name in each.value : google_compute_instance.vm[name].self_link]
}

resource "google_compute_region_health_check" "vm" {
  count  = local.vm_ingress ? 1 : 0
  name   = "${local.name}-https"
  region = local.region
  https_health_check {
    port         = 443
    request_path = "/api/v1/ready"
  }
}

resource "google_compute_region_backend_service" "vm" {
  count                 = local.vm_ingress ? 1 : 0
  name                  = "${local.name}-https"
  region                = local.region
  load_balancing_scheme = "INTERNAL"
  protocol              = "TCP"
  health_checks         = [google_compute_region_health_check.vm[0].self_link]

  # Without a failover group this LB sends new connections to unhealthy VMs
  # if every probe fails. Keep the last control zone in reserve instead.
  dynamic "backend" {
    for_each = google_compute_instance_group.vm
    content {
      group          = backend.value.self_link
      balancing_mode = "CONNECTION"
      failover       = backend.key == local.zones[length(local.zones) - 1]
    }
  }
  failover_policy {
    failover_ratio            = 0
    drop_traffic_if_unhealthy = true
  }
  lifecycle {
    precondition {
      condition     = toset(keys(local.vm_controls)) == toset(local.zones)
      error_message = "Private HTTPS needs at least one control VM in every zone."
    }
  }
}

resource "google_compute_forwarding_rule" "vm" {
  count                 = local.vm_ingress ? 1 : 0
  name                  = "${local.name}-https"
  region                = local.region
  load_balancing_scheme = "INTERNAL"
  allow_global_access   = false
  network               = var.site.network
  subnetwork            = data.google_compute_subnetwork.fleet.self_link
  ip_address            = google_compute_address.vm[0].address
  ip_protocol           = "TCP"
  ports                 = ["443"]
  backend_service       = google_compute_region_backend_service.vm[0].self_link
}
