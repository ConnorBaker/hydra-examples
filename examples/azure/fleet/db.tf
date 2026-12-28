variable "db_password" {
  description = "Azure PostgreSQL administrator password (managed and Kubernetes only)."
  type        = string
  ephemeral   = true
  sensitive   = true
  default     = null
  validation {
    condition = local.ha || (
      can(regex("^[!-~]{24,128}$", var.db_password)) &&
      length([for class in ["[A-Z]", "[a-z]", "[0-9]", "[^A-Za-z0-9]"] : class if can(regex(class, var.db_password))]) >= 3
    )
    error_message = "Supply TF_VAR_db_password (24–128 visible ASCII characters, at least three of uppercase, lowercase, digits, symbols)."
  }
}

variable "db_password_version" {
  description = "Increment when rotating the Azure PostgreSQL administrator password."
  type        = number
  default     = 1
  nullable    = false
  validation {
    condition     = var.db_password_version >= 1 && floor(var.db_password_version) == var.db_password_version
    error_message = "Use a positive integer for db_password_version."
  }
}

locals {
  db_count  = local.ha ? 0 : 1
  db_writer = local.ha ? "writer.hydra.internal" : azurerm_postgresql_flexible_server.db[0].fqdn
}

resource "azurerm_private_dns_zone" "db" {
  count               = local.db_count
  name                = "${local.name}.postgres.database.azure.com"
  resource_group_name = azurerm_resource_group.fleet.name
}

resource "azurerm_private_dns_zone_virtual_network_link" "db" {
  count                 = local.db_count
  name                  = local.name
  resource_group_name   = azurerm_resource_group.fleet.name
  private_dns_zone_name = azurerm_private_dns_zone.db[0].name
  virtual_network_id    = var.site.vnet_id
}

resource "azurerm_postgresql_flexible_server" "db" {
  count      = local.db_count
  depends_on = [azurerm_private_dns_zone_virtual_network_link.db]

  name                              = "${local.name}-pg"
  location                          = azurerm_resource_group.fleet.location
  resource_group_name               = azurerm_resource_group.fleet.name
  version                           = "18"
  sku_name                          = "GP_Standard_D2ds_v5"
  storage_mb                        = 32768
  auto_grow_enabled                 = true
  backup_retention_days             = 7
  administrator_login               = "fleetdba"
  administrator_password_wo         = var.db_password
  administrator_password_wo_version = var.db_password_version
  public_network_access_enabled     = false
  delegated_subnet_id               = var.site.db_subnet_id
  private_dns_zone_id               = azurerm_private_dns_zone.db[0].id

  zone = local.zones[0]
  high_availability {
    mode                      = "ZoneRedundant"
    standby_availability_zone = local.zones[1]
  }
  lifecycle {
    # Don't undo a failover or try to shrink an auto-grown disk.
    ignore_changes = [zone, high_availability[0].standby_availability_zone, storage_mb]
  }
}

resource "azurerm_postgresql_flexible_server_configuration" "db_tls" {
  count     = local.db_count
  server_id = azurerm_postgresql_flexible_server.db[0].id
  name      = "require_secure_transport"
  value     = "on"
}
