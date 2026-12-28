mock_provider "azurerm" {
  mock_resource "azurerm_network_interface" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.Network/networkInterfaces/test" }
  }
  mock_resource "azurerm_network_security_group" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.Network/networkSecurityGroups/test" }
  }
}
variables {
  name     = "hydra-test"
  location = "eastus2"
}

run "vm" {
  command = plan
  variables {
    mode = jsondecode(file("vm.tfvars.json")).mode
    vm = merge(jsondecode(file("vm.tfvars.json")).vm, {
      ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA test"
    })
  }
  assert {
    condition = (
      output.cluster == null && output.hosts == tomap({ controller = "10.62.1.4", worker = "10.62.1.5" }) &&
      length(azurerm_linux_virtual_machine.vm) == 2 && length(azurerm_network_interface_security_group_association.vm) == 2 &&
      alltrue([for role, nic in azurerm_network_interface.vm :
        nic.ip_configuration[0].public_ip_address_id == null && nic.ip_configuration[0].private_ip_address == output.hosts[role] &&
        azurerm_linux_virtual_machine.vm[role].disable_password_authentication
      ]) &&
      toset([for r in azurerm_network_security_group.vm[0].security_rule :
        join(":", [r.priority, r.direction, r.access, r.protocol, r.source_address_prefix, r.destination_address_prefix,
        join(",", coalesce(r.destination_port_ranges, [r.destination_port_range]))])
        ]) == toset([
        "100:Inbound:Allow:Tcp:10.62.0.9:*:22",
        "101:Inbound:Allow:Tcp:10.62.1.4:10.62.1.5:18060,18070",
        "102:Inbound:Allow:Tcp:10.62.1.5:10.62.1.4:18075",
        "4096:Inbound:Deny:*:*:*:*"
      ])
    )
    error_message = "Only allow operator SSH, controller dispatch and worker callback to private VMs."
  }
}

run "kubernetes" {
  command = plan
  variables {
    mode       = jsondecode(file("kubernetes.tfvars.json")).mode
    kubernetes = jsondecode(file("kubernetes.tfvars.json")).kubernetes
  }
  assert {
    condition = length(output.hosts) == 0 && length(azurerm_linux_virtual_machine.vm) == 0 && output.cluster == var.name && alltrue([
      for aks in azurerm_kubernetes_cluster.hydra : aks.local_account_disabled && aks.role_based_access_control_enabled &&
      one(aks.azure_active_directory_role_based_access_control[0].admin_group_object_ids) == var.kubernetes.admin_group_id &&
      aks.default_node_pool[0].vm_size == "Standard_D4s_v5" &&
      !aks.run_command_enabled && aks.network_profile[0].outbound_type == "loadBalancer" &&
      aks.api_server_access_profile[0].authorized_ip_ranges == toset(["203.0.113.45/32"]) &&
      aks.network_profile[0].network_policy == "cilium" && aks.default_node_pool[0].node_count == 2 &&
      !aks.default_node_pool[0].node_public_ip_enabled && !aks.default_node_pool[0].only_critical_addons_enabled
    ])
    error_message = "Expect a restricted AKS API, two private schedulable nodes and policy enforcement."
  }
}

run "invalid_mode" {
  command = plan
  variables { mode = "both" }
  expect_failures = [var.mode]
}
run "missing_access" {
  command = plan
  variables { mode = "vm" }
  expect_failures = [azurerm_resource_group.hydra]
}
run "invalid_ssh" {
  command = plan
  variables {
    mode = "vm"
    vm   = merge(jsondecode(file("vm.tfvars.json")).vm, { admin_ip = "198.51.100.1" })
  }
  expect_failures = [var.vm]
}
run "invalid_api" {
  command = plan
  variables {
    mode       = "kubernetes"
    kubernetes = merge(jsondecode(file("kubernetes.tfvars.json")).kubernetes, { admin_ip = "0.0.0.0/0" })
  }
  expect_failures = [var.kubernetes]
}
