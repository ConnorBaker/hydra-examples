terraform {
  required_version = ">= 1.10.0"
  required_providers {
    azurerm = {
      source  = "registry.terraform.io/hashicorp/azurerm"
      version = "4.81.0"
    }
  }
}

provider "azurerm" {
  features {}
  resource_provider_registrations = "none"
}

variable "name" { type = string }
variable "location" { type = string }
variable "mode" {
  type     = string
  nullable = false
  validation {
    condition     = contains(["vm", "kubernetes"], var.mode)
    error_message = "Choose vm or kubernetes for a new installation."
  }
}

variable "vm" {
  type = object({
    subnet_id      = string
    subnet_cidr    = string
    admin_ip       = string
    admin_username = string
    ssh_public_key = string
  })
  default = null
  validation {
    condition = var.vm == null ? true : try(
      can(cidrhost(var.vm.subnet_cidr, 7)) &&
      cidrhost("${var.vm.admin_ip}/32", 0) == var.vm.admin_ip && !cidrcontains(var.vm.subnet_cidr, var.vm.admin_ip) &&
      alltrue([for address in [var.vm.admin_ip, var.vm.subnet_cidr] :
        anytrue([for net in ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"] : cidrcontains(net, address)])
      ]), false
    )
    error_message = "Use a dedicated RFC1918 subnet (/29 or larger) and one private SSH source IPv4 outside it."
  }
}

variable "kubernetes" {
  type    = object({ admin_ip = string, admin_group_id = string })
  default = null
  validation {
    condition = var.kubernetes == null ? true : try(
      cidrnetmask("${var.kubernetes.admin_ip}/32") == "255.255.255.255" &&
      !anytrue([for net in ["0.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"] :
        cidrcontains(net, var.kubernetes.admin_ip)
      ]) && trimspace(var.kubernetes.admin_group_id) != "", false
    )
    error_message = "Provide an Entra admin group and one public operator egress IPv4, not a range."
  }
}

resource "azurerm_resource_group" "hydra" {
  name     = var.name
  location = var.location
  lifecycle {
    precondition {
      condition     = (var.mode == "vm") == (var.vm != null) && (var.mode == "kubernetes") == (var.kubernetes != null)
      error_message = "Supply only the settings matching mode."
    }
  }
}

locals {
  hosts = var.vm == null ? {} : {
    controller = cidrhost(var.vm.subnet_cidr, 4)
    worker     = cidrhost(var.vm.subnet_cidr, 5)
  }
}

resource "azurerm_network_security_group" "vm" {
  count               = var.vm == null ? 0 : 1
  name                = var.name
  resource_group_name = azurerm_resource_group.hydra.name
  location            = var.location

  dynamic "security_rule" {
    for_each = [
      { name = "ssh", source = var.vm.admin_ip, target = "*", ports = ["22"] },
      { name = "dispatch", source = local.hosts.controller, target = local.hosts.worker, ports = ["18060", "18070"] },
      { name = "callback", source = local.hosts.worker, target = local.hosts.controller, ports = ["18075"] }
    ]
    content {
      name                       = security_rule.value.name
      priority                   = 100 + security_rule.key
      direction                  = "Inbound"
      access                     = "Allow"
      protocol                   = "Tcp"
      source_port_range          = "*"
      source_address_prefix      = security_rule.value.source
      destination_address_prefix = security_rule.value.target
      destination_port_ranges    = security_rule.value.ports
    }
  }
  # Override AllowVNetInBound and AllowAzureLoadBalancerInBound.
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
  for_each            = local.hosts
  name                = "${var.name}-${each.key}"
  resource_group_name = azurerm_resource_group.hydra.name
  location            = var.location
  ip_configuration {
    name                          = "private"
    subnet_id                     = var.vm.subnet_id
    private_ip_address_allocation = "Static"
    private_ip_address            = each.value
  }
}

resource "azurerm_network_interface_security_group_association" "vm" {
  for_each                  = azurerm_network_interface.vm
  network_interface_id      = each.value.id
  network_security_group_id = azurerm_network_security_group.vm[0].id
}

resource "azurerm_linux_virtual_machine" "vm" {
  for_each                        = azurerm_network_interface.vm
  depends_on                      = [azurerm_network_interface_security_group_association.vm]
  name                            = "${var.name}-${each.key}"
  resource_group_name             = azurerm_resource_group.hydra.name
  location                        = var.location
  network_interface_ids           = [each.value.id]
  size                            = "Standard_D2s_v5"
  disable_password_authentication = true
  admin_username                  = var.vm.admin_username
  admin_ssh_key {
    username   = var.vm.admin_username
    public_key = var.vm.ssh_public_key
  }
  os_disk {
    caching              = "ReadWrite"
    storage_account_type = "StandardSSD_LRS"
    disk_size_gb         = 64
  }
  source_image_reference {
    publisher = "Canonical"
    offer     = "ubuntu-24_04-lts"
    sku       = "server"
    version   = "latest"
  }
}

resource "azurerm_kubernetes_cluster" "hydra" {
  count                             = var.kubernetes == null ? 0 : 1
  name                              = var.name
  resource_group_name               = azurerm_resource_group.hydra.name
  location                          = var.location
  dns_prefix                        = var.name
  sku_tier                          = "Standard"
  role_based_access_control_enabled = true
  local_account_disabled            = true
  run_command_enabled               = false
  azure_active_directory_role_based_access_control {
    azure_rbac_enabled     = false # Kubernetes RBAC, Entra authentication.
    admin_group_object_ids = [var.kubernetes.admin_group_id]
  }
  api_server_access_profile {
    authorized_ip_ranges = ["${var.kubernetes.admin_ip}/32"]
  }
  identity {
    type = "SystemAssigned"
  }
  default_node_pool {
    name                         = "system"
    vm_size                      = "Standard_D4s_v5"
    node_count                   = 2
    os_sku                       = "Ubuntu"
    node_public_ip_enabled       = false
    only_critical_addons_enabled = false
  }
  network_profile {
    network_plugin      = "azure"
    network_plugin_mode = "overlay"
    network_policy      = "cilium"
    network_data_plane  = "cilium"
    pod_cidr            = "10.244.0.0/16"
    service_cidr        = "10.0.0.0/16"
    dns_service_ip      = "10.0.0.10"
    load_balancer_sku   = "standard"
    outbound_type       = "loadBalancer"
  }
}

output "hosts" { value = local.hosts }
output "cluster" { value = one(azurerm_kubernetes_cluster.hydra[*].name) }
