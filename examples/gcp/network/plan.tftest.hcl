mock_provider "google" {
  mock_resource "google_compute_network" {
    defaults = { id = "projects/example-project/global/networks/private-vpc" }
  }
}
variables {
  site     = jsondecode(file("../fleet/kubernetes.tfvars.json")).site
  psa_cidr = "10.63.4.0/24"
}

run "closed" {
  command = plan
  assert {
    condition = (output.site == jsondecode(file("../fleet/kubernetes.tfvars.json")).site &&
      !google_compute_network.fleet.auto_create_subnetworks && google_compute_network.fleet.name == "private-vpc" &&
      google_compute_subnetwork.nodes.network == "projects/example-project/global/networks/private-vpc" &&
      google_compute_subnetwork.nodes.region == "us-central1" && google_compute_subnetwork.nodes.name == "hydra-nodes" &&
      google_compute_subnetwork.nodes.ip_cidr_range == "10.63.3.0/24" && google_compute_subnetwork.nodes.private_ip_google_access &&
      !google_dns_managed_zone.gateway.force_destroy && google_dns_managed_zone.gateway.visibility == "private" && google_dns_managed_zone.gateway.dns_name == "fleet.example.invalid." &&
      one(one(google_dns_managed_zone.gateway.private_visibility_config).networks).network_url == "projects/example-project/global/networks/private-vpc" &&
    length(google_dns_record_set.gateway) == 0)
    error_message = "Preserve the fleet input and require a custom VPC, private /24 and linked private zone without a gateway record."
  }
  assert {
    condition = (one(google_compute_global_address.sql).address_type == "INTERNAL" && one(google_compute_global_address.sql).purpose == "VPC_PEERING" &&
      one(google_compute_global_address.sql).address == "10.63.4.0" && one(google_compute_global_address.sql).prefix_length == 24 &&
      !one(google_service_networking_connection.sql).update_on_creation_fail &&
      one(google_service_networking_connection.sql).service == "servicenetworking.googleapis.com" &&
      one(one(google_service_networking_connection.sql).reserved_peering_ranges) == "hydrak8sdemo42-sql" &&
      one(google_compute_firewall.sql_deny).priority == 1 && one(google_compute_firewall.sql_deny).direction == "EGRESS" &&
      one(one(google_compute_firewall.sql_deny).deny).protocol == "all" && one(one(google_compute_firewall.sql_deny).destination_ranges) == "10.63.4.0/24" &&
      length(google_compute_firewall.sql_allow) == 2 && alltrue([for rule in google_compute_firewall.sql_allow :
        rule.direction == "EGRESS" && rule.priority == 0 && one(rule.destination_ranges) == "10.63.4.0/24" &&
      one(rule.allow).protocol == "tcp" && one(one(rule.allow).ports) == "5432"]) &&
      one(google_compute_firewall.sql_allow["app"].source_ranges) == "10.244.0.0/20" &&
    one(google_compute_firewall.sql_allow["admin"].source_ranges) == "10.63.1.7/32")
    error_message = "Require a dedicated PSA range and only admin and Pod SQL exceptions."
  }
}
run "kubernetes_dns" {
  command = plan
  variables { gateway_ip = "10.63.3.87" }
  assert {
    condition = (one(values(google_dns_record_set.gateway)).type == "A" && google_dns_record_set.gateway["10.63.3.87"].ttl == 60 &&
      google_dns_record_set.gateway["10.63.3.87"].managed_zone == "hydrak8sdemo42-gateway" &&
      google_dns_record_set.gateway["10.63.3.87"].name == "fleet.example.invalid." &&
    one(google_dns_record_set.gateway["10.63.3.87"].rrdatas) == "10.63.3.87")
    error_message = "Publish one approved private VIP at the exact apex."
  }
}
run "managed" {
  command = plan
  variables {
    site       = jsondecode(file("../fleet/managed.tfvars.json")).site
    gateway_ip = "10.63.3.10"
  }
  assert {
    condition = (output.site == jsondecode(file("../fleet/managed.tfvars.json")).site && length(google_service_networking_connection.sql) == 1 &&
      one(google_compute_firewall.sql_allow["app"].source_ranges) == "10.63.3.0/24" &&
      toset(google_compute_firewall.sql_allow["app"].target_tags) == toset(["hydravmdemo42-control", "hydravmdemo42-evaluator", "hydravmdemo42-worker"]) &&
    one(google_dns_record_set.gateway["10.63.3.10"].rrdatas) == "10.63.3.10")
    error_message = "Use fleet VM tags for SQL and the reserved HTTPS address."
  }
}
run "ha" {
  command = plan
  variables {
    site     = jsondecode(file("../fleet/nixos-ha.tfvars.json")).site
    psa_cidr = null
  }
  assert {
    condition = (output.site == jsondecode(file("../fleet/nixos-ha.tfvars.json")).site && length(google_compute_global_address.sql) == 0 &&
    length(google_service_networking_connection.sql) == 0 && length(google_compute_firewall.sql_allow) == 0 && length(google_compute_firewall.sql_deny) == 0)
    error_message = "Self-managed PostgreSQL needs neither PSA nor Cloud SQL rules."
  }
}
run "reject_vm_non_vip" {
  command = plan
  variables {
    site       = jsondecode(file("../fleet/managed.tfvars.json")).site
    gateway_ip = "10.63.3.40"
  }
  expect_failures = [var.gateway_ip]
}
run "reject_malformed" {
  command = plan
  variables { gateway_ip = "10.63.3.23/32" }
  expect_failures = [var.gateway_ip]
}
run "reject_reserved" {
  command = plan
  variables { gateway_ip = "10.63.3.254" }
  expect_failures = [var.gateway_ip]
}
run "reject_foreign" {
  command = plan
  variables { gateway_ip = "10.63.2.9" }
  expect_failures = [var.gateway_ip]
}
run "reject_psa_pod_overlap" {
  command = plan
  variables { psa_cidr = "10.244.1.0/24" }
  expect_failures = [google_compute_network.fleet]
}
run "reject_public_nodes" {
  command = plan
  variables { site = merge(jsondecode(file("../fleet/kubernetes.tfvars.json")).site, { subnet_cidr = "192.0.2.0/24" }) }
  expect_failures = [google_compute_network.fleet]
}
run "reject_default_vpc" {
  command = plan
  variables { site = merge(jsondecode(file("../fleet/kubernetes.tfvars.json")).site, { network = "default" }) }
  expect_failures = [var.site]
}
run "reject_writer_shadow" {
  command = plan
  variables { site = merge(jsondecode(file("../fleet/kubernetes.tfvars.json")).site, { hostname = "writer.hydra.internal" }) }
  expect_failures = [var.site]
}
