terraform {
  required_version = ">= 1.11.0"
  required_providers {
    azurerm = { source = "registry.terraform.io/hashicorp/azurerm", version = "4.81.0" }
  }
}
provider "azurerm" {
  features {}
  subscription_id                 = var.site.subscription
  resource_provider_registrations = "none"
}

variable "site" {
  description = "Public, closed Azure fleet sample copy. Preserve all fleet-specific fields."
  type        = any
  nullable    = false
  validation {
    condition = try(can(regex("^[a-z][a-z0-9]{7,15}$", var.site.name)) && can(regex("^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$", var.site.subscription)) &&
      contains(["nixos-ha", "managed", "kubernetes"], var.site.profile) && !try(var.site.ingress, false) && !try(var.site.delivery, false) &&
      can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?([.][a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", var.site.hostname)) &&
      alltrue([for reserved in ["azurecr.io", "azure.com", "azure.net", "windows.net", "hydra.internal", "cluster.local"] :
    var.site.hostname != reserved && !endswith(var.site.hostname, ".${reserved}")]), false)
    error_message = "Supply the closed sample, approved subscription UUID and a dedicated lowercase private hostname."
  }
}
variable "services_cidr" {
  description = "Additional private /24 for endpoints and delegated PostgreSQL."
  type        = string
  nullable    = false
}
variable "allow_recovery" {
  description = "Temporarily admit the independent managed VM recovery receiver to PostgreSQL."
  type        = bool
  default     = false
  nullable    = false
}
variable "gateway_ip" {
  description = "Only after approval: verified internal LB address. Omit on first apply."
  type        = string
  default     = null
  validation {
    condition = var.gateway_ip == null ? true : try(
      cidrhost("${var.gateway_ip}/32", 0) == var.gateway_ip && cidrcontains(var.site.subnet_cidr, var.gateway_ip) &&
    (local.kube ? !contains([for i in [0, 1, 2, 3, 255] : cidrhost(var.site.subnet_cidr, i)], var.gateway_ip) : var.gateway_ip == cidrhost(var.site.subnet_cidr, 10)), false)
    error_message = "Use VM .10 or one observed, usable AKS IPv4 in the application /24."
  }
}

locals {
  managed   = var.site.profile == "managed"
  kube      = var.site.profile == "kubernetes"
  vnet      = [var.site.subnet_cidr, var.services_cidr]
  receiver  = try(var.site.receiver_ipv4, "")
  operators = concat([var.site.admin_cidr], local.kube ? [] : ["${local.receiver}/32"], [for ip in try(var.site.supervisors, []) : "${ip}/32"])
  peers     = concat(local.operators, [var.site.client_cidr])
  db        = var.site.profile == "nixos-ha" ? {} : { postgres = cidrsubnet(var.services_cidr, 2, 1) }
  service_zones = merge({ blob = "privatelink.blob.core.windows.net" }, local.managed ? {
    bus         = "privatelink.servicebus.windows.net"
    partitioned = "privatelink.servicebus.azure.net"
  } : {})
}

resource "azurerm_resource_group" "network" {
  name     = "${var.site.name}-network"
  location = var.site.region
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = !contains(values(local.service_zones), var.site.hostname) && (!var.allow_recovery || local.managed) && (local.kube == (local.receiver == ""))
      error_message = "Use a dedicated gateway name and an independent receiver address only on VMs. Only managed may enable receiver recovery."
    }
    precondition {
      condition = try(length(distinct(local.vnet)) == 2 && alltrue([for v in local.vnet : endswith(v, "/24") &&
        alltrue([for p in local.peers : !cidrcontains(v, p) && !cidrcontains(p, v)])]) &&
        endswith(var.site.admin_cidr, "/32") && length(distinct(local.operators)) == length(local.operators) &&
        alltrue([for ip in local.operators : !cidrcontains(var.site.client_cidr, ip)]) &&
        length(try(var.site.supervisors, [])) == (local.managed ? 2 : 0) &&
        alltrue([for c in concat(local.vnet, local.peers) : cidrhost(c, 0) == split("/", c)[0] &&
          anytrue([for b in ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"] : cidrcontains(b, c)]) &&
          (!local.kube || alltrue([for r in ["10.244.0.0/16", "10.245.0.0/16", "172.30.0.0/16", "172.31.0.0/16"] : !cidrcontains(r, c) && !cidrcontains(c, r)]))
      ]), false)
      error_message = "Use two dedicated RFC1918 /24s outside private admin /32, client, VM receiver, managed supervisors and AKS reserved ranges."
    }
  }
}
resource "azurerm_virtual_network" "fleet" {
  name                = var.site.name
  resource_group_name = azurerm_resource_group.network.name
  location            = azurerm_resource_group.network.location
  address_space       = local.vnet
}
resource "azurerm_subnet" "private" {
  for_each = merge({ fleet = var.site.subnet_cidr, endpoints = cidrsubnet(var.services_cidr, 2, 0) }, local.db)

  name                              = each.key
  resource_group_name               = azurerm_resource_group.network.name
  virtual_network_name              = azurerm_virtual_network.fleet.name
  address_prefixes                  = [each.value]
  default_outbound_access_enabled   = false
  private_endpoint_network_policies = each.key == "endpoints" ? "Enabled" : "Disabled"
  service_endpoints                 = each.key == "postgres" ? ["Microsoft.Storage"] : []
  dynamic "delegation" {
    for_each = each.key == "postgres" ? [1] : []
    content {
      name = "postgres"
      service_delegation {
        name    = "Microsoft.DBforPostgreSQL/flexibleServers"
        actions = ["Microsoft.Network/virtualNetworks/subnets/join/action"]
      }
    }
  }
}
resource "azurerm_network_security_group" "db" {
  for_each            = local.db
  name                = "postgres"
  resource_group_name = azurerm_resource_group.network.name
  location            = azurerm_resource_group.network.location
  security_rule {
    name                       = "postgres"
    priority                   = 100
    direction                  = "Inbound"
    access                     = "Allow"
    protocol                   = "Tcp"
    source_port_range          = "*"
    source_address_prefixes    = concat([each.value, var.site.subnet_cidr, var.site.admin_cidr], var.allow_recovery && local.managed ? ["${local.receiver}/32"] : [])
    destination_address_prefix = each.value
    destination_port_range     = "5432"
  }
  security_rule {
    name                       = "deny-rest"
    priority                   = 4096
    direction                  = "Inbound"
    access                     = "Deny"
    protocol                   = "*"
    source_port_range          = "*"
    source_address_prefix      = "*"
    destination_address_prefix = "*"
    destination_port_range     = "*"
  }
}
resource "azurerm_subnet_network_security_group_association" "db" {
  for_each                  = azurerm_network_security_group.db
  subnet_id                 = azurerm_subnet.private[each.key].id
  network_security_group_id = each.value.id
}

resource "azurerm_private_dns_zone" "private" {
  for_each            = merge(local.service_zones, { gateway = var.site.hostname })
  name                = each.value
  resource_group_name = azurerm_resource_group.network.name
}
resource "azurerm_private_dns_zone_virtual_network_link" "private" {
  for_each              = azurerm_private_dns_zone.private
  name                  = var.site.name
  resource_group_name   = azurerm_resource_group.network.name
  private_dns_zone_name = each.value.name
  virtual_network_id    = azurerm_virtual_network.fleet.id
  registration_enabled  = false
}
resource "azurerm_private_dns_a_record" "gateway" {
  # Key by VIP so changing or dropping the input would require a guarded deletion.
  for_each            = var.gateway_ip == null ? toset([]) : toset([var.gateway_ip])
  name                = "@"
  zone_name           = azurerm_private_dns_zone.private["gateway"].name
  resource_group_name = azurerm_resource_group.network.name
  ttl                 = 60
  records             = [each.key]
  lifecycle {
    prevent_destroy = true
    # Surface a competing writer instead of reconciling its record in place.
    ignore_changes = [records, ttl]
    postcondition {
      condition     = self.ttl == 60 && try(one(self.records) == each.key, false)
      error_message = "Gateway A record drift: fence clients and reconcile ownership before any write."
    }
  }
}

output "site" {
  description = "Public fleet input; replace only network bindings."
  value = merge(var.site, {
    vnet_id            = azurerm_virtual_network.fleet.id
    subnet_id          = azurerm_subnet.private["fleet"].id
    endpoint_subnet_id = azurerm_subnet.private["endpoints"].id
    blob_dns_zone_id   = azurerm_private_dns_zone.private["blob"].id
    }, var.site.profile == "nixos-ha" ? {} : { db_subnet_id = azurerm_subnet.private["postgres"].id },
  local.managed ? { bus_dns_zone_id = azurerm_private_dns_zone.private["bus"].id } : {})
}
output "partitioned_bus_zone_id" {
  value = local.managed ? azurerm_private_dns_zone.private["partitioned"].id : null
}
