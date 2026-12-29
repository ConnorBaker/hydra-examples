locals {
  vm_types = {
    control   = ["Standard_D2s_v4", "Standard_D4s_v4"]
    database  = ["Standard_D2s_v4"]
    evaluator = ["Standard_E2s_v4", "Standard_E4s_v4"]
    worker    = ["Standard_F8s_v2", "Standard_F16s_v2"]
  }
  vm_ingress  = local.vm && var.site.ingress
  vm_tls_port = 8443
  vm_addresses = merge({ for node in local.nodes : node.role => node.ip... }, {
    operator = concat([var.site.admin_cidr], [for ip in var.site.supervisors : "${ip}/32"])
    receiver = ["${var.site.receiver_ipv4}/32"]
    client   = [var.site.client_cidr]
  })
  # Flexible Server has its own subnet policy. An internal LB preserves the
  # client address, but translates the destination to a controller on 8443.
  vm_flows = merge({
    for name, flow in local.flows : name => flow
    if local.vm && !(local.managed && flow.to == "database") && (flow.from != "client" || local.vm_ingress)
  }, local.vm_ingress ? { lb_probe = { from = "probe", to = "control", port = local.vm_tls_port } } : {})
  vm_nodes = { for name, vm in azurerm_linux_virtual_machine.vm : name => merge(local.nodes[name], {
    instance_id = vm.virtual_machine_id
    resource    = vm.id
    root_volume = vm.os_disk[0].id
  }) }
}

resource "azurerm_network_security_group" "vm" {
  count               = local.vm ? 1 : 0
  name                = "${local.name}-vm"
  resource_group_name = azurerm_resource_group.fleet.name
  location            = azurerm_resource_group.fleet.location

  dynamic "security_rule" {
    for_each = local.vm_flows
    content {
      name                         = "allow-${security_rule.key}"
      priority                     = 100 + index(keys(local.vm_flows), security_rule.key)
      direction                    = "Inbound"
      access                       = "Allow"
      protocol                     = "Tcp"
      source_port_range            = "*"
      source_address_prefix        = security_rule.value.from == "probe" ? "AzureLoadBalancer" : null
      source_address_prefixes      = security_rule.value.from == "probe" ? null : local.vm_addresses[security_rule.value.from]
      destination_address_prefixes = local.vm_addresses[security_rule.value.to]
      destination_port_range       = security_rule.value.from == "client" ? local.vm_tls_port : security_rule.value.port
    }
  }
  # Override the VNet and load balancer defaults, including before admission.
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

resource "azurerm_network_interface" "vm" {
  for_each            = local.nodes
  name                = "${local.name}-${each.key}"
  resource_group_name = azurerm_resource_group.fleet.name
  location            = azurerm_resource_group.fleet.location
  ip_configuration {
    name                          = "private"
    subnet_id                     = var.site.subnet_id
    private_ip_address_allocation = "Static"
    private_ip_address            = each.value.ip
  }
}

resource "azurerm_network_interface_security_group_association" "vm" {
  for_each                  = azurerm_network_interface.vm
  network_interface_id      = each.value.id
  network_security_group_id = azurerm_network_security_group.vm[0].id
}

resource "azurerm_linux_virtual_machine" "vm" {
  for_each                        = local.nodes
  depends_on                      = [azurerm_network_interface_security_group_association.vm]
  name                            = "${local.name}-${each.key}"
  computer_name                   = each.key
  resource_group_name             = azurerm_resource_group.fleet.name
  location                        = azurerm_resource_group.fleet.location
  zone                            = each.value.az
  size                            = local.shapes[each.value.role].instance_type
  source_image_id                 = var.site.image
  network_interface_ids           = [azurerm_network_interface.vm[each.key].id]
  allow_extension_operations      = false
  disable_password_authentication = true
  # Azure forbids root as the provisioning user. See vm.md for the image contract.
  admin_username = "hydraops"
  admin_ssh_key {
    username   = "hydraops"
    public_key = trimspace(var.site.ssh_public_key)
  }
  os_disk {
    caching              = "ReadOnly"
    storage_account_type = "Premium_LRS"
    disk_size_gb         = each.value.disk_gib
  }
  dynamic "identity" {
    for_each = each.value.role == "worker" ? [azurerm_user_assigned_identity.writer.id] : []
    content {
      type         = "UserAssigned"
      identity_ids = [identity.value]
    }
  }
  lifecycle {
    precondition {
      condition     = can(regex("/providers/Microsoft[.]Compute/images/[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$", var.site.image))
      error_message = "Use a pinned Azure managed image resource ID."
    }
  }
}

# Reserve the private endpoint before admission. Use a zone-redundant frontend
# even when the managed profile places its backends in just two of the zones.
resource "azurerm_lb" "vm" {
  count               = local.vm ? 1 : 0
  name                = "${local.name}-vm"
  resource_group_name = azurerm_resource_group.fleet.name
  location            = azurerm_resource_group.fleet.location
  sku                 = "Standard"
  frontend_ip_configuration {
    name                          = "private"
    zones                         = ["1", "2", "3"]
    subnet_id                     = var.site.subnet_id
    private_ip_address_allocation = "Static"
    private_ip_address            = cidrhost(var.site.subnet_cidr, 10)
  }
}

resource "azurerm_lb_backend_address_pool" "vm" {
  count           = local.vm ? 1 : 0
  name            = "controllers"
  loadbalancer_id = azurerm_lb.vm[0].id
}

resource "azurerm_lb_probe" "vm" {
  count               = local.vm_ingress ? 1 : 0
  name                = "tls"
  loadbalancer_id     = azurerm_lb.vm[0].id
  protocol            = "Https"
  request_path        = "/api/v1/ready"
  port                = local.vm_tls_port
  interval_in_seconds = 5
  number_of_probes    = 2
  probe_threshold     = 2
}

resource "azurerm_lb_rule" "vm" {
  count                          = local.vm_ingress ? 1 : 0
  name                           = "https"
  loadbalancer_id                = azurerm_lb.vm[0].id
  frontend_ip_configuration_name = azurerm_lb.vm[0].frontend_ip_configuration[0].name
  protocol                       = "Tcp"
  frontend_port                  = 443
  backend_port                   = local.vm_tls_port
  disable_outbound_snat          = true
  backend_address_pool_ids       = [azurerm_lb_backend_address_pool.vm[0].id]
  probe_id                       = azurerm_lb_probe.vm[0].id
}

resource "azurerm_network_interface_backend_address_pool_association" "vm" {
  for_each                = { for name, node in local.nodes : name => node if local.vm_ingress && node.role == "control" }
  depends_on              = [azurerm_linux_virtual_machine.vm, azurerm_lb_rule.vm]
  network_interface_id    = azurerm_network_interface.vm[each.key].id
  ip_configuration_name   = azurerm_network_interface.vm[each.key].ip_configuration[0].name
  backend_address_pool_id = azurerm_lb_backend_address_pool.vm[0].id
}
