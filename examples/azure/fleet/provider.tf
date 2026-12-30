provider "azurerm" {
  features {
    virtual_machine { delete_os_disk_on_deletion = false }
  }
  subscription_id                 = local.owner
  storage_use_azuread             = true
  resource_provider_registrations = "none"
}
