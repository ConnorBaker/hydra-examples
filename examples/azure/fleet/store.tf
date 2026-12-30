locals {
  store_name = "${local.name}cache"
  store_id   = "${azurerm_resource_group.fleet.id}/providers/Microsoft.Storage/storageAccounts/${azurerm_resource_group_template_deployment.store.name}"
  store_roles = {
    writer = { identity = azurerm_user_assigned_identity.writer, role = azurerm_role_definition.publisher.name }
    reader = { identity = azurerm_user_assigned_identity.reader, role = "Storage Blob Data Reader" }
  }
  cache = {
    account = local.store_name
    bucket  = azurerm_storage_container.store.name
    writer  = azurerm_user_assigned_identity.writer.client_id
    reader  = azurerm_user_assigned_identity.reader.client_id
    tenant  = azurerm_user_assigned_identity.writer.tenant_id
  }
}

# AzureRM 4.81's storage_account reads ListKeys into state even with Shared Key
# disabled. Deploy only the account and Blob service through ARM instead.
resource "azurerm_resource_group_template_deployment" "store" {
  name                = local.store_name
  resource_group_name = azurerm_resource_group.fleet.name
  deployment_mode     = "Incremental"
  template_content = jsonencode({
    "$schema"      = "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#"
    contentVersion = "1.0.0.0"
    resources = [
      {
        type       = "Microsoft.Storage/storageAccounts"
        apiVersion = "2024-01-01"
        name       = local.store_name
        location   = azurerm_resource_group.fleet.location
        kind       = "StorageV2"
        sku        = { name = "Standard_ZRS" }
        properties = {
          supportsHttpsTrafficOnly     = true
          minimumTlsVersion            = "TLS1_2"
          publicNetworkAccess          = "Disabled"
          networkAcls                  = { defaultAction = "Deny", bypass = "None" }
          allowBlobPublicAccess        = false
          allowSharedKeyAccess         = false
          defaultToOAuthAuthentication = true
          isLocalUserEnabled           = false
          isHnsEnabled                 = false
          allowCrossTenantReplication  = false
        }
      },
      {
        type       = "Microsoft.Storage/storageAccounts/blobServices"
        apiVersion = "2024-01-01"
        name       = "${local.store_name}/default"
        dependsOn  = ["[resourceId('Microsoft.Storage/storageAccounts', '${local.store_name}')]"]
        properties = {
          isVersioningEnabled            = true
          deleteRetentionPolicy          = { enabled = true, days = 30 }
          containerDeleteRetentionPolicy = { enabled = true, days = 30 }
        }
      }
    ]
  })
}

resource "azurerm_storage_container" "store" {
  name                  = "hydra"
  storage_account_id    = local.store_id
  container_access_type = "private"
}

resource "azurerm_private_endpoint" "store" {
  name                = local.store_name
  location            = azurerm_resource_group.fleet.location
  resource_group_name = azurerm_resource_group.fleet.name
  subnet_id           = var.site.endpoint_subnet_id

  private_service_connection {
    name                           = local.store_name
    private_connection_resource_id = local.store_id
    subresource_names              = ["blob"]
    is_manual_connection           = false
  }
  private_dns_zone_group {
    name                 = "blob"
    private_dns_zone_ids = [var.site.blob_dns_zone_id]
  }
}

resource "azurerm_user_assigned_identity" "writer" {
  name                = "writer"
  location            = azurerm_resource_group.fleet.location
  resource_group_name = azurerm_resource_group.fleet.name
}

resource "azurerm_user_assigned_identity" "reader" {
  name                = "reader"
  location            = azurerm_resource_group.fleet.location
  resource_group_name = azurerm_resource_group.fleet.name
}

# The built-in Blob Data Contributor can delete the entire container.
resource "azurerm_role_definition" "publisher" {
  name  = "${local.name}-cache-publisher"
  scope = azurerm_resource_group.fleet.id
  permissions {
    actions = ["Microsoft.Storage/storageAccounts/blobServices/containers/read"]
    data_actions = [
      "Microsoft.Storage/storageAccounts/blobServices/containers/blobs/read",
      "Microsoft.Storage/storageAccounts/blobServices/containers/blobs/add/action"
    ]
  }
}

resource "azurerm_role_assignment" "store" {
  for_each             = local.store_roles
  scope                = azurerm_storage_container.store.id
  role_definition_name = each.value.role
  principal_id         = each.value.identity.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_federated_identity_credential" "store" {
  for_each                  = local.kube ? local.store_roles : {}
  name                      = "hydra-cache-${each.key}"
  user_assigned_identity_id = each.value.identity.id
  issuer                    = azurerm_kubernetes_cluster.fleet[0].oidc_issuer_url
  audience                  = ["api://AzureADTokenExchange"]
  subject                   = "system:serviceaccount:hydra-fleet:hydra-cache-${each.key}"
}
