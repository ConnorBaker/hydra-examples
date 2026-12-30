# Separate, fresh state after fleet delivery activation. No role assignments here.
terraform {
  required_version = ">= 1.11.0"
  required_providers {
    azurerm = { source = "registry.terraform.io/hashicorp/azurerm", version = "4.81.0" }
  }
}
provider "azurerm" {
  features {}
  subscription_id                 = var.deployment.account
  resource_provider_registrations = "none"
}

variable "deployment" {
  description = "Raw public deployment output after private ingress activation."
  type        = any
  nullable    = false
  validation {
    condition = try(var.deployment.provider == "azure" && var.deployment.profile == "managed" && var.deployment.ingress == true &&
      can(regex(local.uuid, var.deployment.account)) &&
      can(regex("^/subscriptions/${var.deployment.account}/resourceGroups/[a-z][a-z0-9]{7,15}/providers/Microsoft[.]Compute/virtualMachines/${split("/", var.deployment.nodes.control1.resource)[4]}-control1$", var.deployment.nodes.control1.resource)) &&
      alltrue([for source in [var.deployment.client_cidr, var.deployment.gateway_ip] :
        anytrue([for block in ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"] : cidrcontains(block, source)])
      ]) &&
    !cidrcontains(var.deployment.client_cidr, var.deployment.gateway_ip), false)
    error_message = "Use the ingress-enabled Azure managed VM output with its original subscription, controller and private client range."
  }
}
variable "delivery" {
  description = "Raw public delivery output. Do not coerce types or discard extra keys."
  type        = any
  nullable    = false
  validation {
    condition = try(length(keys(var.delivery)) == 6 && alltrue([for v in var.delivery : v == tostring(v)]) &&
      var.delivery.provider == "azure" && can(regex(local.uuid, var.delivery.receiver)) && can(regex("^[0-9a-f]{64}$", var.delivery.history)) &&
      length(var.delivery.hostname) <= 253 && can(regex("^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?[.])+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$", var.delivery.hostname)) &&
      var.delivery.source == "${local.site}-delivery" &&
      can(regex("^sb-${local.site}-delivery[.](servicebus[.]windows|z[0-9]+[.]servicebus[.]azure)[.]net$", var.delivery.endpoint)) &&
    var.delivery.hostname == var.deployment.hostname && var.delivery.history == var.wire_history, false)
    error_message = "Use all and only the activated Azure delivery fields for this gateway, independently witnessed history, namespace and queue."
  }
}
variable "wire_history" {
  description = "Independent wireHistory from the verified installation."
  type        = string
  nullable    = false
}
variable "execution" {
  description = "Existing dedicated execution group, internal Container Apps environment name and private ACR login server."
  type        = object({ group = string, environment = string, registry = string })
  nullable    = false
  validation {
    condition = (can(regex("^[a-z0-9][a-z0-9-]{3,61}[a-z0-9][.]azurecr[.]io$", var.execution.registry)) &&
    can(regex("^[a-zA-Z0-9][a-zA-Z0-9_-]{0,89}$", var.execution.group)) && lower(var.execution.group) != local.site)
    error_message = "Pin a separate execution resource group and ACR host, not credentials or a URL."
  }
}
variable "image" {
  description = "Reviewed single-platform linux/amd64 manifest in the approved registry."
  type        = string
  nullable    = false
  validation {
    condition     = startswith(var.image, "${var.execution.registry}/") && can(regex("^[a-z0-9-]+[.]azurecr[.]io(/[a-z0-9]+([._-][a-z0-9]+)*)+@sha256:[a-f0-9]{64}$", var.image))
    error_message = "Pin an image by sha256 digest in the approved ACR. No tags."
  }
}
variable "gateway_ca_secret_id" {
  description = "Optional versioned Key Vault URI for a PEM CA certificate only. Never supply a private key."
  type        = string
  default     = null
  validation {
    condition     = var.gateway_ca_secret_id == null || can(regex("^https://[a-z][a-z0-9-]{1,22}[a-z0-9][.]vault[.]azure[.]net/secrets/[a-zA-Z0-9-]{1,127}/[0-9a-f]{32}$", var.gateway_ca_secret_id))
    error_message = "Pin a Key Vault secret version, not a value or a floating reference."
  }
}
variable "schedule_after_canary" {
  type     = bool
  default  = false
  nullable = false
}

locals {
  uuid     = "^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$"
  site     = try(split("/", var.deployment.nodes.control1.resource)[4], "")
  identity = "/subscriptions/${var.deployment.account}/resourceGroups/${var.execution.group}/providers/Microsoft.ManagedIdentity/userAssignedIdentities/${local.site}"
  pull     = "${local.identity}-pull"
  ca       = var.gateway_ca_secret_id == null ? [] : ["${local.identity}-ca"]
  subnet   = split("/", data.azurerm_container_app_environment.private.infrastructure_subnet_id)
}

data "azurerm_user_assigned_identity" "receiver" {
  name                = "${local.site}-receiver"
  resource_group_name = local.site
  lifecycle {
    postcondition {
      condition     = self.client_id == var.delivery.receiver
      error_message = "The fleet receiver client ID changed. Stop and compare original records."
    }
  }
}
data "azurerm_container_app_environment" "private" {
  name                = var.execution.environment
  resource_group_name = var.execution.group
  lifecycle {
    postcondition {
      condition = (self.location == var.deployment.region && self.internal_load_balancer_enabled && self.public_network_access == "Disabled" &&
      can(regex("(?i)^/subscriptions/${var.deployment.account}/resourceGroups/[^/]+/providers/Microsoft[.]Network/virtualNetworks/[^/]+/subnets/[^/]+$", self.infrastructure_subnet_id)))
      error_message = "Use an internal-only VNet environment in this subscription and region."
    }
  }
}
data "azurerm_subnet" "client" {
  resource_group_name  = local.subnet[4]
  virtual_network_name = local.subnet[8]
  name                 = local.subnet[10]
  lifecycle {
    postcondition {
      condition = (lower(self.id) == lower(data.azurerm_container_app_environment.private.infrastructure_subnet_id) &&
        length(self.address_prefixes) == 1 && contains(self.address_prefixes, var.deployment.client_cidr) &&
      try(length(self.network_security_group_id) > 0 && length(self.route_table_id) > 0, false))
      error_message = "The dedicated subnet must match client_cidr exactly and have an NSG and route table. Verify effective rules independently."
    }
  }
}

resource "azurerm_container_app_job" "delivery" {
  depends_on                   = [data.azurerm_subnet.client]
  name                         = "${local.site}-pull"
  resource_group_name          = var.execution.group
  location                     = var.deployment.region
  container_app_environment_id = data.azurerm_container_app_environment.private.id
  workload_profile_name        = "Consumption"
  replica_timeout_in_seconds   = 120
  replica_retry_limit          = 0

  dynamic "manual_trigger_config" {
    for_each = var.schedule_after_canary ? [] : [1]
    content {
      parallelism              = 1
      replica_completion_count = 1
    }
  }
  dynamic "schedule_trigger_config" {
    for_each = var.schedule_after_canary ? [1] : []
    content {
      cron_expression          = "*/5 * * * *"
      parallelism              = 1
      replica_completion_count = 1
    }
  }
  identity {
    type         = "UserAssigned"
    identity_ids = concat([data.azurerm_user_assigned_identity.receiver.id, local.pull], local.ca)
  }
  registry {
    server   = var.execution.registry
    identity = local.pull
  }
  dynamic "secret" {
    for_each = local.ca
    content {
      name                = "gateway-ca"
      identity            = secret.value
      key_vault_secret_id = var.gateway_ca_secret_id
    }
  }
  template {
    container {
      name   = "delivery"
      image  = var.image
      cpu    = 0.5
      memory = "1Gi"
      env {
        name  = "DELIVERY_JSON"
        value = jsonencode(var.delivery)
      }
      dynamic "env" {
        for_each = local.ca
        content {
          name        = "GATEWAY_CA_PEM"
          secret_name = "gateway-ca"
        }
      }
    }
  }
}
