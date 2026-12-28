terraform {
  required_version = ">= 1.11.0"
  required_providers {
    azurerm = { source = "registry.terraform.io/hashicorp/azurerm", version = "4.81.0" }
  }
}
locals {
  cloud          = "azure"
  owner          = var.site.subscription
  sender_pattern = "^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$"
}
provider "azurerm" {
  features {
    virtual_machine { delete_os_disk_on_deletion = false }
  }
  subscription_id                 = local.owner
  storage_use_azuread             = true
  resource_provider_registrations = "none"
}
resource "azurerm_resource_group" "fleet" {
  name     = local.name
  location = local.region
  lifecycle {
    precondition {
      condition = (can(regex(local.sender_pattern, local.owner)) && alltrue([for z in local.zones : contains(["1", "2", "3"], z)]) &&
        startswith(lower(var.site.vnet_id), "/subscriptions/${local.owner}/") && alltrue([for subnet in concat([var.site.subnet_id, var.site.endpoint_subnet_id], local.ha ? [] : [var.site.db_subnet_id]) : startswith(lower(subnet), "${lower(var.site.vnet_id)}/subnets/")]) &&
      (local.kube ? can(regex(local.sender_pattern, var.site.admin_group_id)) : startswith(lower(var.site.image), "/subscriptions/${local.owner}/")))
      error_message = "Pin this subscription, its NixOS image or Entra admin group, one numbered zone per domain and private subnets on the same VNet."
    }
  }
}
