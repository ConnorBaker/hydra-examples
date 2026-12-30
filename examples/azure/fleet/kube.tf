locals {
  pool_pattern     = "^[a-z][a-z0-9]{1,11}$"
  builder_types    = ["Standard_D4s_v5", "Standard_D8s_v5"]
  cluster_name     = one(azurerm_kubernetes_cluster.fleet[*].name)
  cluster_endpoint = local.kube ? "https://${azurerm_kubernetes_cluster.fleet[0].private_fqdn}" : null
  repository       = local.kube ? "${azurerm_container_registry.kube[0].login_server}/hydra" : null
  service_groups   = { for name, pool in azurerm_kubernetes_cluster_node_pool.kube_service : name => "${local.region}-${one(pool.zones)}" }

  kube_builder_labels = { for name, pool in local.pools : name => merge(
    { "hydra.io/builder" = name },
    pool.capacity_type == "SPOT" ? { "kubernetes.azure.com/scalesetpriority" = "spot" } : {}
  ) }
  kube_pods     = "10.244.0.0/16"
  kube_services = "10.245.0.0/16"
}

# Pre-authorize both AKS identities before provisioning; only kubelets pull images.
resource "azurerm_user_assigned_identity" "kube" {
  for_each            = local.kube ? toset(["aks", "kubelet"]) : toset([])
  name                = "${local.name}-${each.key}"
  resource_group_name = azurerm_resource_group.fleet.name
  location            = azurerm_resource_group.fleet.location
}

resource "azurerm_role_assignment" "kube" {
  for_each = local.kube ? {
    network = { principal = "aks", role = "Network Contributor", scope = var.site.vnet_id }
    kubelet = { principal = "aks", role = "Managed Identity Operator", scope = azurerm_user_assigned_identity.kube["kubelet"].id }
    pull    = { principal = "kubelet", role = "AcrPull", scope = azurerm_container_registry.kube[0].id }
  } : {}
  scope                            = each.value.scope
  role_definition_name             = each.value.role
  principal_id                     = azurerm_user_assigned_identity.kube[each.value.principal].principal_id
  skip_service_principal_aad_check = true
}

resource "azurerm_kubernetes_cluster" "fleet" {
  count                               = local.kube ? 1 : 0
  depends_on                          = [azurerm_role_assignment.kube]
  name                                = local.name
  resource_group_name                 = azurerm_resource_group.fleet.name
  location                            = azurerm_resource_group.fleet.location
  dns_prefix                          = local.name
  sku_tier                            = "Standard"
  private_cluster_enabled             = true
  private_cluster_public_fqdn_enabled = false
  private_dns_zone_id                 = "System"
  local_account_disabled              = true
  run_command_enabled                 = false
  role_based_access_control_enabled   = true
  oidc_issuer_enabled                 = true
  workload_identity_enabled           = true
  # No automatic_upgrade_channel: even patch or image upgrades can drain
  # protected listeners. Schedule upgrades under the maintenance fence.
  node_os_upgrade_channel = "None"

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.kube["aks"].id]
  }
  kubelet_identity {
    client_id                 = azurerm_user_assigned_identity.kube["kubelet"].client_id
    object_id                 = azurerm_user_assigned_identity.kube["kubelet"].principal_id
    user_assigned_identity_id = azurerm_user_assigned_identity.kube["kubelet"].id
  }
  azure_active_directory_role_based_access_control {
    azure_rbac_enabled     = false # Entra authentication, Kubernetes RBAC.
    admin_group_object_ids = [var.site.admin_group_id]
  }
  default_node_pool {
    name                         = "system"
    vm_size                      = "Standard_D4s_v5"
    os_sku                       = "Ubuntu"
    node_count                   = 2
    zones                        = local.zones
    vnet_subnet_id               = var.site.subnet_id
    node_public_ip_enabled       = false
    only_critical_addons_enabled = true
  }
  network_profile {
    network_plugin      = "azure"
    network_plugin_mode = "overlay"
    network_data_plane  = "cilium"
    network_policy      = "cilium"
    pod_cidr            = local.kube_pods
    service_cidr        = local.kube_services
    dns_service_ip      = cidrhost(local.kube_services, 10)
    load_balancer_sku   = "standard"
    outbound_type       = "userAssignedNATGateway"
  }
  lifecycle {
    precondition {
      condition = alltrue([for range in [local.kube_pods, local.kube_services] :
        !cidrcontains(range, var.site.subnet_cidr) && !cidrcontains(range, var.site.admin_cidr)
      ])
      error_message = "Keep the node subnet and operator address outside AKS pod and service ranges."
    }
  }
}

resource "azurerm_kubernetes_cluster_node_pool" "kube_service" {
  for_each               = { for i, zone in local.zones : "service${i + 1}" => zone if local.kube }
  name                   = each.key
  kubernetes_cluster_id  = azurerm_kubernetes_cluster.fleet[0].id
  zones                  = [each.value]
  vnet_subnet_id         = var.site.subnet_id
  node_public_ip_enabled = false
  vm_size                = "Standard_D32s_v5"
  os_sku                 = "Ubuntu"
  os_disk_size_gb        = 128
  max_pods               = 110
  node_count             = 1
  node_labels            = { "hydra.io/service" = each.key }
}

resource "azurerm_kubernetes_cluster_node_pool" "kube_builder" {
  for_each               = local.pools
  name                   = each.key
  kubernetes_cluster_id  = azurerm_kubernetes_cluster.fleet[0].id
  zones                  = local.pool_zones[each.key]
  vnet_subnet_id         = var.site.subnet_id
  node_public_ip_enabled = false
  vm_size                = local.shapes[each.key].instance_type
  os_sku                 = "Ubuntu"
  os_disk_size_gb        = local.shapes[each.key].disk_gib
  priority               = each.value.capacity_type == "SPOT" ? "Spot" : "Regular"
  eviction_policy        = each.value.capacity_type == "SPOT" ? "Delete" : null
  spot_max_price         = each.value.capacity_type == "SPOT" ? -1 : null
  node_labels            = local.kube_builder_labels[each.key]
  node_taints            = [for k, v in local.kube_builder_labels[each.key] : "${k}=${v}:NoSchedule"]
  auto_scaling_enabled   = true
  min_count              = each.value.min_nodes
  max_count              = each.value.max_nodes
  node_count             = each.value.min_nodes
  lifecycle { ignore_changes = [node_count] }
}

resource "azurerm_container_registry" "kube" {
  count                         = local.kube ? 1 : 0
  name                          = local.name
  resource_group_name           = azurerm_resource_group.fleet.name
  location                      = azurerm_resource_group.fleet.location
  sku                           = "Premium"
  role_assignment_mode          = "LegacyRegistryPermissions"
  admin_enabled                 = false
  anonymous_pull_enabled        = false
  public_network_access_enabled = false
  network_rule_bypass_option    = "None"
  data_endpoint_enabled         = true
}

resource "azurerm_private_dns_zone" "kube_registry" {
  count               = local.kube ? 1 : 0
  name                = "privatelink.azurecr.io"
  resource_group_name = azurerm_resource_group.fleet.name
}

resource "azurerm_private_dns_zone_virtual_network_link" "kube_registry" {
  count                 = local.kube ? 1 : 0
  name                  = local.name
  resource_group_name   = azurerm_resource_group.fleet.name
  private_dns_zone_name = azurerm_private_dns_zone.kube_registry[0].name
  virtual_network_id    = var.site.vnet_id
}

resource "azurerm_private_endpoint" "kube_registry" {
  count               = local.kube ? 1 : 0
  name                = "${local.name}-acr"
  resource_group_name = azurerm_resource_group.fleet.name
  location            = azurerm_resource_group.fleet.location
  subnet_id           = var.site.endpoint_subnet_id
  private_service_connection {
    name                           = "registry"
    private_connection_resource_id = azurerm_container_registry.kube[0].id
    subresource_names              = ["registry"]
    is_manual_connection           = false
  }
  private_dns_zone_group {
    name                 = "registry"
    private_dns_zone_ids = [azurerm_private_dns_zone.kube_registry[0].id]
  }
}
