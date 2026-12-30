mock_provider "azurerm" {
  mock_resource "azurerm_virtual_network" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/net/providers/Microsoft.Network/virtualNetworks/site" }
  }
  mock_resource "azurerm_network_security_group" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/net/providers/Microsoft.Network/networkSecurityGroups/postgres" }
  }
  mock_resource "azurerm_subnet" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/net/providers/Microsoft.Network/virtualNetworks/site/subnets/postgres" }
  }
  override_resource {
    target = azurerm_subnet.private["fleet"]
    values = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/net/providers/Microsoft.Network/virtualNetworks/site/subnets/fleet" }
  }
  override_resource {
    target = azurerm_subnet.private["endpoints"]
    values = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/net/providers/Microsoft.Network/virtualNetworks/site/subnets/endpoints" }
  }
  override_resource {
    target = azurerm_private_dns_zone.private["blob"]
    values = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/net/providers/Microsoft.Network/privateDnsZones/privatelink.blob.core.windows.net" }
  }
  override_resource {
    target = azurerm_private_dns_zone.private["bus"]
    values = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/net/providers/Microsoft.Network/privateDnsZones/privatelink.servicebus.windows.net" }
  }
  override_resource {
    target = azurerm_private_dns_zone.private["partitioned"]
    values = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/net/providers/Microsoft.Network/privateDnsZones/privatelink.servicebus.azure.net" }
  }
}
variables {
  site          = jsondecode(file("../fleet/managed.tfvars.json")).site
  services_cidr = "10.63.4.0/24"
}
run "managed_closed" {
  command = plan
  assert {
    condition = (azurerm_resource_group.network.name == "hydravmdemo42-network" && endswith(output.site.vnet_id, "/virtualNetworks/site") &&
      output.site == merge(var.site, {
        vnet_id            = azurerm_virtual_network.fleet.id, subnet_id = "${output.site.vnet_id}/subnets/fleet",
        endpoint_subnet_id = "${output.site.vnet_id}/subnets/endpoints", db_subnet_id = "${output.site.vnet_id}/subnets/postgres",
        blob_dns_zone_id   = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/net/providers/Microsoft.Network/privateDnsZones/privatelink.blob.core.windows.net", bus_dns_zone_id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/net/providers/Microsoft.Network/privateDnsZones/privatelink.servicebus.windows.net"
    }) && output.partitioned_bus_zone_id == "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/net/providers/Microsoft.Network/privateDnsZones/privatelink.servicebus.azure.net")
    error_message = "Only network bindings change; partitioned DNS stays outside site."
  }
  assert {
    condition = (toset(azurerm_virtual_network.fleet.address_space) == toset(["10.63.3.0/24", "10.63.4.0/24"]) &&
      alltrue([for key, cidr in { fleet = "10.63.3.0/24", endpoints = "10.63.4.0/26", postgres = "10.63.4.64/26" } :
      one(azurerm_subnet.private[key].address_prefixes) == cidr && !azurerm_subnet.private[key].default_outbound_access_enabled]) &&
      azurerm_subnet.private["endpoints"].private_endpoint_network_policies == "Enabled" &&
      one(one(azurerm_subnet.private["postgres"].delegation).service_delegation).name == "Microsoft.DBforPostgreSQL/flexibleServers" &&
    one(azurerm_subnet.private["postgres"].service_endpoints) == "Microsoft.Storage")
    error_message = "Keep distinct private subnets and the delegated writer's Storage route."
  }
  assert {
    condition = (azurerm_subnet_network_security_group_association.db["postgres"].subnet_id == output.site.db_subnet_id &&
      length(azurerm_network_security_group.db["postgres"].security_rule) == 2 &&
      one([for r in azurerm_network_security_group.db["postgres"].security_rule : r.direction == "Inbound" && r.priority == 100 && r.protocol == "Tcp" &&
        r.destination_port_range == "5432" && r.destination_address_prefix == "10.63.4.64/26" &&
      toset(r.source_address_prefixes) == toset(["10.63.4.64/26", "10.63.3.0/24", "10.63.1.7/32"]) if r.access == "Allow"]) &&
      one([for r in azurerm_network_security_group.db["postgres"].security_rule : r.direction == "Inbound" && r.priority == 4096 && r.protocol == "*" &&
    r.source_address_prefix == "*" && r.destination_port_range == "*" if r.access == "Deny"]))
    error_message = "Only the DB, fleet and admin may reach the writer before recovery approval."
  }
  assert {
    condition = (length(azurerm_private_dns_a_record.gateway) == 0 &&
      toset([for l in azurerm_private_dns_zone_virtual_network_link.private : l.private_dns_zone_name if l.virtual_network_id == output.site.vnet_id && !l.registration_enabled]) ==
    toset(["fleet.example.invalid", "privatelink.blob.core.windows.net", "privatelink.servicebus.windows.net", "privatelink.servicebus.azure.net"]))
    error_message = "Link only private service and exact gateway zones without registration or a gateway address."
  }
}
run "managed_approved" {
  command = plan
  variables {
    allow_recovery = true
    gateway_ip     = "10.63.3.10"
  }
  assert {
    condition = (one([for r in azurerm_network_security_group.db["postgres"].security_rule : toset(r.source_address_prefixes) ==
      toset(["10.63.4.64/26", "10.63.3.0/24", "10.63.1.7/32", "10.63.1.9/32"]) if r.access == "Allow"]) &&
    one([for a in azurerm_private_dns_a_record.gateway : a.zone_name == "fleet.example.invalid" && a.name == "@" && a.ttl == 60 && one(a.records) == "10.63.3.10"]))
    error_message = "Publish just the internal VM VIP; recovery adds only the configured receiver /32."
  }
}
run "ha" {
  command = plan
  variables { site = jsondecode(file("../fleet/nixos-ha.tfvars.json")).site }
  assert {
    condition     = length(azurerm_subnet.private) == 2 && length(azurerm_network_security_group.db) == 0 && length(azurerm_private_dns_zone.private) == 2 && output.partitioned_bus_zone_id == null
    error_message = "HA needs neither Flexible Server nor Service Bus."
  }
}
run "aks_approved" {
  command = plan
  variables {
    site       = jsondecode(file("../fleet/kubernetes.tfvars.json")).site
    gateway_ip = "10.63.3.27"
  }
  assert {
    condition = (length(azurerm_private_dns_zone.private) == 2 && length(azurerm_subnet.private) == 3 && output.site.admin_group_id == var.site.admin_group_id && !output.site.ingress &&
    one([for a in azurerm_private_dns_a_record.gateway : a.zone_name == "fleet.example.invalid" && a.name == "@" && one(a.records) == "10.63.3.27"]))
    error_message = "Use the observed internal Service VIP; leave ACR and database zones to fleet."
  }
}
run "vm_wrong_vip" {
  command = plan
  variables { gateway_ip = "10.63.3.40" }
  expect_failures = [var.gateway_ip]
}
run "aks_wrong_subnet" {
  command = plan
  variables {
    site       = jsondecode(file("../fleet/kubernetes.tfvars.json")).site
    gateway_ip = "10.63.4.10"
  }
  expect_failures = [var.gateway_ip]
}
run "malformed_vip" {
  command = plan
  variables {
    site       = jsondecode(file("../fleet/kubernetes.tfvars.json")).site
    gateway_ip = "10.63.3.10/32"
  }
  expect_failures = [var.gateway_ip]
}
run "overlapping_subnets" {
  command = plan
  variables { services_cidr = "10.63.3.0/24" }
  expect_failures = [azurerm_resource_group.network]
}
run "aks_service_overlap" {
  command = plan
  variables {
    site          = jsondecode(file("../fleet/kubernetes.tfvars.json")).site
    services_cidr = "10.245.1.0/24"
  }
  expect_failures = [azurerm_resource_group.network]
}
run "broad_db_admin" {
  command = plan
  variables { site = merge(jsondecode(file("../fleet/managed.tfvars.json")).site, { admin_cidr = "10.63.1.0/24" }) }
  expect_failures = [azurerm_resource_group.network]
}
run "aks_reserved_vip" {
  command = plan
  variables {
    site       = jsondecode(file("../fleet/kubernetes.tfvars.json")).site
    gateway_ip = "10.63.3.3"
  }
  expect_failures = [var.gateway_ip]
}
run "aks_no_vm_recovery" {
  command = plan
  variables {
    site           = jsondecode(file("../fleet/kubernetes.tfvars.json")).site
    allow_recovery = true
  }
  expect_failures = [azurerm_resource_group.network]
}
run "clients_overlap_operator" {
  command = plan
  variables { site = merge(jsondecode(file("../fleet/managed.tfvars.json")).site, { client_cidr = "10.63.1.0/24" }) }
  expect_failures = [azurerm_resource_group.network]
}
run "reject_writer_shadow" {
  command = plan
  variables { site = merge(jsondecode(file("../fleet/managed.tfvars.json")).site, { hostname = "hydravmdemo42-pg.postgres.database.azure.com" }) }
  expect_failures = [var.site]
}
run "reject_blob_shadow" {
  command = plan
  variables { site = merge(jsondecode(file("../fleet/managed.tfvars.json")).site, { hostname = "hydravmdemo42cache.blob.core.windows.net" }) }
  expect_failures = [var.site]
}
