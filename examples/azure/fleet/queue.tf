variable "partitioned_bus_zone_id" {
  description = "Linked privatelink.servicebus.azure.net private DNS zone for a partitioned namespace (in addition to the legacy zone)."
  type        = string
  default     = null
}

locals {
  queue = local.managed ? {
    endpoint = regex("^https://([^:/]+)(?::443)?/?$", azurerm_servicebus_namespace.queue_delivery[0].endpoint)[0]
    receiver = azurerm_user_assigned_identity.queue_receiver[0].client_id
    source   = azurerm_servicebus_queue.queue_delivery[0].name
  } : null
}

# Private Link requires Premium. Run OpenTofu without listKeys rights (see queue.md).
resource "azurerm_servicebus_namespace" "queue_delivery" {
  count                         = local.managed ? 1 : 0
  name                          = "sb-${local.name}-delivery"
  resource_group_name           = azurerm_resource_group.fleet.name
  location                      = azurerm_resource_group.fleet.location
  sku                           = "Premium"
  capacity                      = 1
  premium_messaging_partitions  = 1
  minimum_tls_version           = "1.2"
  local_auth_enabled            = false
  public_network_access_enabled = false

  network_rule_set {
    public_network_access_enabled = false
    trusted_services_allowed      = false
  }
}

resource "azurerm_private_endpoint" "queue_delivery" {
  count               = local.managed ? 1 : 0
  name                = "${local.name}-delivery"
  resource_group_name = azurerm_resource_group.fleet.name
  location            = azurerm_resource_group.fleet.location
  subnet_id           = var.site.endpoint_subnet_id

  private_service_connection {
    name                           = "servicebus"
    private_connection_resource_id = azurerm_servicebus_namespace.queue_delivery[0].id
    subresource_names              = ["namespace"]
    is_manual_connection           = false
  }
  private_dns_zone_group {
    name                 = "servicebus"
    private_dns_zone_ids = compact([var.site.bus_dns_zone_id, var.partitioned_bus_zone_id])
  }
  lifecycle {
    precondition {
      condition = endswith(lower(var.site.bus_dns_zone_id), "/privatelink.servicebus.windows.net") && (
      !endswith(local.queue.endpoint, ".servicebus.azure.net") || try(endswith(lower(var.partitioned_bus_zone_id), "/privatelink.servicebus.azure.net"), false))
      error_message = "Always supply the legacy service bus zone. A partitioned hostname also requires partitioned_bus_zone_id."
    }
  }
}

resource "azurerm_servicebus_queue" "queue_delivery" {
  count                                = local.managed ? 1 : 0
  name                                 = "${local.name}-delivery"
  namespace_id                         = azurerm_servicebus_namespace.queue_delivery[0].id
  status                               = var.site.delivery ? "Active" : "Disabled"
  max_delivery_count                   = jsondecode(file("${path.module}/../../managed-ec2/queue-policy.json")).maxReceiveCount
  lock_duration                        = "PT3M"
  default_message_ttl                  = "P4D"
  dead_lettering_on_message_expiration = true

  lifecycle {
    precondition {
      condition     = lower(var.site.sender) != lower(azurerm_user_assigned_identity.queue_receiver[0].principal_id)
      error_message = "Use a separate sender principal, not the queue receiver."
    }
  }
}

resource "azurerm_user_assigned_identity" "queue_receiver" {
  count               = local.managed ? 1 : 0
  name                = "${local.name}-receiver"
  resource_group_name = azurerm_resource_group.fleet.name
  location            = azurerm_resource_group.fleet.location
}

resource "azurerm_role_assignment" "queue_receiver" {
  count                = local.managed && var.site.delivery ? 1 : 0
  scope                = azurerm_servicebus_queue.queue_delivery[0].id
  role_definition_name = "Azure Service Bus Data Receiver"
  principal_id         = azurerm_user_assigned_identity.queue_receiver[0].principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "queue_sender" {
  count                = local.managed && var.site.delivery ? 1 : 0
  scope                = azurerm_servicebus_queue.queue_delivery[0].id
  role_definition_name = "Azure Service Bus Data Sender"
  principal_id         = var.site.sender
}
