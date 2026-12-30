mock_provider "azurerm" {
  mock_resource "azurerm_resource_group" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test" }
  }
  mock_resource "azurerm_network_interface" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.Network/networkInterfaces/nic" }
  }
  mock_resource "azurerm_network_security_group" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.Network/networkSecurityGroups/nsg" }
  }
  mock_resource "azurerm_user_assigned_identity" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.ManagedIdentity/userAssignedIdentities/test", principal_id = "11111111-1111-1111-1111-111111111111", client_id = "22222222-2222-2222-2222-222222222222", tenant_id = "33333333-3333-3333-3333-333333333333" }
  }
  override_resource {
    target = azurerm_user_assigned_identity.writer
    values = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.ManagedIdentity/userAssignedIdentities/writer", principal_id = "44444444-4444-4444-4444-444444444444", client_id = "55555555-5555-5555-5555-555555555555", tenant_id = "33333333-3333-3333-3333-333333333333" }
  }
  override_resource {
    target = azurerm_user_assigned_identity.queue_receiver
    values = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.ManagedIdentity/userAssignedIdentities/receiver", principal_id = "66666666-6666-6666-6666-666666666666", client_id = "77777777-7777-7777-7777-777777777777", tenant_id = "33333333-3333-3333-3333-333333333333" }
  }
  mock_resource "azurerm_storage_container" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.Storage/storageAccounts/storage/blobServices/default/containers/hydra" }
  }
  mock_resource "azurerm_lb" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.Network/loadBalancers/lb" }
  }
  mock_resource "azurerm_lb_probe" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.Network/loadBalancers/lb/probes/tls" }
  }
  mock_resource "azurerm_lb_backend_address_pool" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.Network/loadBalancers/lb/backendAddressPools/controllers" }
  }
  mock_resource "azurerm_private_dns_zone" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.Network/privateDnsZones/test" }
  }
  mock_resource "azurerm_postgresql_flexible_server" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.DBforPostgreSQL/flexibleServers/test", fqdn = "test.postgres.database.azure.com" }
  }
  mock_resource "azurerm_servicebus_namespace" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.ServiceBus/namespaces/test", endpoint = "https://sb-hydravmdemo42-delivery.servicebus.windows.net:443/" }
  }
  mock_resource "azurerm_servicebus_queue" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.ServiceBus/namespaces/test/queues/test" }
  }
  mock_resource "azurerm_container_registry" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.ContainerRegistry/registries/test", login_server = "test.azurecr.io" }
  }
  mock_resource "azurerm_kubernetes_cluster" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.ContainerService/managedClusters/test", private_fqdn = "kube.private.test", oidc_issuer_url = "https://issuer.invalid/" }
  }
}
variables {
  site        = jsondecode(file("kubernetes.tfvars.json")).site
  db_password = "Fixture-1-never-an-actual-secret"
}
run "ha" {
  command = plan
  variables { site = merge(jsondecode(file("nixos-ha.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture" }) }
  assert {
    condition = (length(output.deployment.nodes) == 12 && length(azurerm_postgresql_flexible_server.db) == 0 && output.deployment.writer == "writer.hydra.internal" && length(azurerm_servicebus_namespace.queue_delivery) == 0 && length(azurerm_lb_rule.vm) == 0 &&
      length(azurerm_network_interface_backend_address_pool_association.vm) == 0 && length(azurerm_network_interface_security_group_association.vm) == 12 && length(azurerm_linux_virtual_machine.vm) == 12 &&
      alltrue([for n, vm in azurerm_linux_virtual_machine.vm : vm.zone == local.nodes[n].az &&
        vm.size == { control = "Standard_D2s_v4", evaluator = "Standard_E2s_v4", worker = "Standard_F8s_v2", database = "Standard_D2s_v4" }[local.nodes[n].role] &&
        vm.os_disk[0].disk_size_gb == { control = 40, evaluator = 64, worker = 200, database = 32 }[local.nodes[n].role] && azurerm_network_interface.vm[n].ip_configuration[0].public_ip_address_id == null &&
      (local.nodes[n].role == "worker" ? one(vm.identity).type == "UserAssigned" : length(vm.identity) == 0)]) &&
    anytrue([for rule in azurerm_network_security_group.vm[0].security_rule : rule.name == "deny-rest" && rule.access == "Deny" && rule.source_address_prefix == "*"]) && length(distinct([local.nodes.db1.az, local.nodes.db2.az, local.nodes.db3.az])) == 3)
    error_message = "Require private three-zone Patroni and worker-only publishers."
  }
}
run "ha_open" {
  command = plan
  variables {
    site = merge(jsondecode(file("nixos-ha.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture" }, {
      ingress = true
      shapes  = { control = { instance_type = "Standard_D4s_v4", disk_gib = 256 }, evaluator = { instance_type = "Standard_E4s_v4" } }
    })
  }
  assert {
    condition = (alltrue([for n, vm in azurerm_linux_virtual_machine.vm : vm.size == "Standard_D4s_v4" && vm.os_disk[0].disk_size_gb == 256 && output.deployment.nodes[n].disk_gib == 256 if local.nodes[n].role == "control"]) &&
      azurerm_linux_virtual_machine.vm["evaluator1"].size == "Standard_E4s_v4" && output.deployment.nodes.evaluator1.disk_gib == 64 &&
      azurerm_lb_rule.vm[0].backend_port == 8443 && length(azurerm_network_interface_backend_address_pool_association.vm) == 3 &&
    length(distinct([for name in keys(azurerm_network_interface_backend_address_pool_association.vm) : local.nodes[name].az])) == 3 && output.delivery == null)
    error_message = "Check HA VM shapes, zonal HTTPS and closed delivery."
  }
}
run "refuse_ha_missing_control_zone" {
  command = plan
  variables { site = merge(jsondecode(file("nixos-ha.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture" }, { counts = { control = 2 } }) }
  expect_failures = [var.site]
}
run "managed" {
  command = plan
  variables { site = merge(jsondecode(file("managed.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture" }) }
  assert {
    condition = (length(output.deployment.nodes) == 9 && local.nodes.evaluator1.az != local.nodes.evaluator3.az && local.nodes.evaluator2.az != local.nodes.evaluator4.az &&
      one([for db in azurerm_postgresql_flexible_server.db : !db.public_network_access_enabled && db.high_availability[0].mode == "ZoneRedundant" && db.administrator_password == null]) && azurerm_postgresql_flexible_server_configuration.db_tls[0].value == "on" && output.deployment.writer == "test.postgres.database.azure.com" &&
      !azurerm_servicebus_namespace.queue_delivery[0].public_network_access_enabled && !azurerm_servicebus_namespace.queue_delivery[0].local_auth_enabled && azurerm_servicebus_queue.queue_delivery[0].status == "Disabled" && azurerm_servicebus_queue.queue_delivery[0].dead_lettering_on_message_expiration &&
    length(azurerm_role_assignment.queue_receiver) == 0 && length(azurerm_role_assignment.queue_sender) == 0 && output.delivery == null && length(azurerm_lb_rule.vm) == 0)
    error_message = "Require spread listeners, private HA PostgreSQL and closed ingress and delivery."
  }
}
run "kubernetes" {
  command = plan
  assert {
    condition = (length(local.vm_nodes) == 0 && length(azurerm_postgresql_flexible_server.db) == 1 && length(azurerm_servicebus_namespace.queue_delivery) == 0 && one([for c in azurerm_kubernetes_cluster.fleet : c.private_cluster_enabled && c.local_account_disabled && c.workload_identity_enabled && c.node_os_upgrade_channel == "None" && c.automatic_upgrade_channel == null]) && !azurerm_container_registry.kube[0].public_network_access_enabled &&
      length(local.service_groups) == 2 && azurerm_kubernetes_cluster_node_pool.kube_builder["burst"].priority == "Spot" &&
      azurerm_kubernetes_cluster_node_pool.kube_builder["steady"].priority == "Regular" &&
      alltrue([for n, p in azurerm_kubernetes_cluster_node_pool.kube_builder :
        contains(p.node_taints, "hydra.io/builder=${n}:NoSchedule") &&
        contains(p.node_taints, "kubernetes.azure.com/scalesetpriority=spot:NoSchedule") == (n == "burst") &&
        (lookup(p.node_labels, "kubernetes.azure.com/scalesetpriority", "") == "spot") == (n == "burst") &&
        p.vm_size == "Standard_D4s_v5" && p.os_disk_size_gb == 128 && p.min_count == 0 && p.max_count == 2 && p.auto_scaling_enabled && p.node_labels["hydra.io/builder"] == n
      ]) &&
      azurerm_federated_identity_credential.store["reader"].subject == "system:serviceaccount:hydra-fleet:hydra-cache-reader" && output.deployment.cache.reader != output.deployment.cache.writer && azurerm_role_assignment.store["reader"].role_definition_name == "Storage Blob Data Reader" &&
    one([for r in jsondecode(azurerm_resource_group_template_deployment.store.template_content).resources : !r.properties.allowSharedKeyAccess && r.properties.publicNetworkAccess == "Disabled" if r.type == "Microsoft.Storage/storageAccounts"]))
    error_message = "Require private AKS, workload identity, autoscaling and a Blob reader."
  }
  assert {
    condition     = toset(one(azurerm_role_definition.publisher.permissions).data_actions) == toset([for op in ["read", "add/action"] : "Microsoft.Storage/storageAccounts/blobServices/containers/blobs/${op}"])
    error_message = "Publisher may read or add a blob, never overwrite or delete."
  }
  assert {
    condition = (alltrue([for p in azurerm_kubernetes_cluster_node_pool.kube_service : p.vm_size == "Standard_D32s_v5" && p.node_count == 1 && p.max_pods == 110]) &&
      output.deployment.listener_cpu_targets == null && output.deployment.control_cpu_targets == tomap({ coordinator = 75, gateway = 65, highs = 70 }) &&
      alltrue([for p in output.deployment.worker_capacity : p.worker_slots == 2 && p.warm_workers == 0]) &&
    alltrue([for b in output.builder_budget : b.idle_nodes == 0 && b.max_nodes == 2 && b.max_root_gib == 256]))
    error_message = "Keep service headroom, four cold slots and fixed listeners."
  }
}
run "warm_and_growing" {
  command = plan
  variables {
    site = merge(jsondecode(file("kubernetes.tfvars.json")).site, {
      shapes = { steady = { instance_type = "Standard_D8s_v5" }, burst = { disk_gib = 256 } }
      builder_pools = {
        steady = { worker_slots = 4, min_nodes = 2, max_nodes = 3, warm_workers = 1 }
        burst  = { worker_slots = 3, min_nodes = 0, max_nodes = 2, warm_workers = 1 }
      }
      control_cpu_targets  = { coordinator = 40, gateway = 75, highs = 90 }
      listener_cpu_targets = { eval-a = 55, eval-b = 70 }
    })
  }
  assert {
    condition = (alltrue([for name, p in azurerm_kubernetes_cluster_node_pool.kube_builder :
      p.vm_size == (name == "steady" ? "Standard_D8s_v5" : "Standard_D4s_v5") && p.os_disk_size_gb == (name == "steady" ? 128 : 256) &&
      p.min_count == var.site.builder_pools[name].min_nodes && p.node_count == p.min_count && p.max_count == var.site.builder_pools[name].max_nodes
      ]) && length(azurerm_kubernetes_cluster_node_pool.kube_builder) == 2 && output.builder_budget.SPOT.max_root_gib == 512 &&
      alltrue([for k in ["control_cpu_targets", "listener_cpu_targets"] : output.deployment[k] == tomap(var.site[k])]) &&
      output.deployment.builder_pools.steady.id == 1 && output.deployment.builder_pools.burst.id == 2 &&
      alltrue([for n, p in output.deployment.worker_capacity :
        tomap({ worker_slots = p.worker_slots, warm_workers = p.warm_workers, min_nodes = p.min_size, max_nodes = p.max_size }) == tomap(var.site.builder_pools[n])
      ]) &&
    output.builder_budget.ON_DEMAND.idle_nodes == 2 && output.builder_budget.SPOT.idle_nodes == 1 && output.builder_budget.ON_DEMAND.max_root_gib == 384)
    error_message = "Check HPA targets, builder shapes, IDs and scaling budgets."
  }
}
run "fixed_services" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { fixed_services = true, burst_capacity_type = "ON_DEMAND" }) }
  assert {
    condition = (
      output.deployment.control_cpu_targets == null && output.deployment.listener_cpu_targets == null &&
      output.deployment.builder_pools.steady.id == 1 && output.deployment.builder_pools.burst.id == 2 &&
      alltrue([for n in ["steady", "burst"] :
        output.deployment.builder_pools[n].capacity_type == "ON_DEMAND" && output.deployment.worker_capacity[n].capacity_type == "ON_DEMAND"
      ]) &&
      output.builder_budget.ON_DEMAND == { idle_nodes = 0, max_nodes = 4, max_root_gib = 512 } &&
      output.builder_budget.SPOT == { idle_nodes = 0, max_nodes = 0, max_root_gib = 0 } &&
      toset(keys(azurerm_kubernetes_cluster_node_pool.kube_builder)) == toset(["burst", "steady"]) &&
      alltrue([for n, p in azurerm_kubernetes_cluster_node_pool.kube_builder :
        p.priority == "Regular" && p.auto_scaling_enabled && p.min_count == 0 && p.max_count == 2 &&
        p.node_labels == tomap({ "hydra.io/builder" = n }) && one(p.node_taints) == "hydra.io/builder=${n}:NoSchedule"
      ])
    )
    error_message = "Fix only services; retain both autoscaling builder pools without Spot scheduling or costs."
  }
}
run "custom_pools" {
  command = plan
  variables {
    site = merge(jsondecode(file("kubernetes.tfvars.json")).site, {
      shapes = { accel = { instance_type = "Standard_D8s_v5", disk_gib = 256 } }
      custom_builder_pools = {
        core  = { id = 17, capacity_type = "ON_DEMAND", worker_slots = 4, min_nodes = 2, max_nodes = 3, warm_workers = 1 }
        accel = { id = 31, capacity_type = "SPOT", worker_slots = 2, min_nodes = 1, max_nodes = 1, warm_workers = 0, zone_indexes = [1] }
      }
    })
  }
  assert {
    condition = (
      output.deployment.builder_pools.core == var.site.custom_builder_pools.core &&
      output.deployment.builder_pools.accel == { id = 31, capacity_type = "SPOT", worker_slots = 2, min_nodes = 1, max_nodes = 1, warm_workers = 0 } &&
      output.deployment.worker_capacity == { for n, p in output.deployment.builder_pools : n => merge(p, { min_size = p.min_nodes, max_size = p.max_nodes }) } &&
      output.builder_budget.ON_DEMAND == { idle_nodes = 2, max_nodes = 3, max_root_gib = 384 } &&
      output.builder_budget.SPOT == { idle_nodes = 1, max_nodes = 1, max_root_gib = 256 }
    )
    error_message = "Publish stable logical identities and capacity, not node placement or shape."
  }
  assert {
    condition = (
      toset(keys(azurerm_kubernetes_cluster_node_pool.kube_builder)) == toset(["core", "accel"]) &&
      alltrue([for n, p in azurerm_kubernetes_cluster_node_pool.kube_builder :
        p.name == n && !p.node_public_ip_enabled && p.auto_scaling_enabled && p.node_labels["hydra.io/builder"] == n &&
        contains(p.node_taints, "hydra.io/builder=${n}:NoSchedule") &&
        contains(p.node_taints, "kubernetes.azure.com/scalesetpriority=spot:NoSchedule") == (n == "accel") &&
        p.min_count == var.site.custom_builder_pools[n].min_nodes && p.max_count == var.site.custom_builder_pools[n].max_nodes &&
        (n == "core" ? p.priority == "Regular" && toset(p.zones) == toset(var.site.zones) :
        p.priority == "Spot" && p.eviction_policy == "Delete" && one(p.zones) == var.site.zones[1] && p.vm_size == "Standard_D8s_v5" && p.os_disk_size_gb == 256)
      ])
    )
    error_message = "Keep private tainted pools and scope Spot to the selected zone."
  }
}
run "refuse_duplicate_pool_ids" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { custom_builder_pools = {
    core  = { id = 17, capacity_type = "ON_DEMAND", worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0 }
    accel = { id = 17, capacity_type = "SPOT", worker_slots = 1, min_nodes = 0, max_nodes = 1, warm_workers = 0 }
  } }) }
  expect_failures = [var.site]
}
run "refuse_reserved_pool" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { custom_builder_pools = {
    system = { id = 17, capacity_type = "ON_DEMAND", worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0 }
  } }) }
  expect_failures = [var.site]
}
run "refuse_single_builder_node" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { custom_builder_pools = {
    core = { id = 17, capacity_type = "ON_DEMAND", worker_slots = 2, min_nodes = 0, max_nodes = 1, warm_workers = 0 }
  } }) }
  expect_failures = [var.site]
}
run "refuse_invalid_aks_pool" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { custom_builder_pools = {
    my-pool = { id = 17, capacity_type = "ON_DEMAND", worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0 }
  } }) }
  expect_failures = [var.site]
}
run "refuse_duplicate_zones" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { custom_builder_pools = {
    core = { id = 17, capacity_type = "ON_DEMAND", worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0, zone_indexes = [0, 0] }
  } }) }
  expect_failures = [var.site]
}
run "refuse_mixed_capacity" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { burst_capacity_type = "SPOT", custom_builder_pools = {
    core = { id = 17, capacity_type = "ON_DEMAND", worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0 }
  } }) }
  expect_failures = [var.site]
}
run "refuse_fixed_controls" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { fixed_services = true, control_cpu_targets = { coordinator = 75, gateway = 65, highs = 70 } }) }
  expect_failures = [var.site]
}
run "refuse_vm_fixed_services" {
  command = plan
  variables { site = merge(jsondecode(file("managed.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture" }, { fixed_services = true }) }
  expect_failures = [var.site]
}
run "refuse_unknown_capacity" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { burst_capacity_type = "PREEMPTIBLE" }) }
  expect_failures = [var.site]
}
run "dispatch" {
  command = plan
  variables {
    site = merge(jsondecode(file("managed.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture" }, {
      ingress  = true
      delivery = true
      sender   = "88888888-8888-8888-8888-888888888888"
      history  = format("%064d", 7)
      shapes   = { worker = { instance_type = "Standard_F16s_v2", disk_gib = 512 } }
    })
  }
  assert {
    condition = (alltrue([for n, vm in azurerm_linux_virtual_machine.vm : vm.size == "Standard_F16s_v2" && vm.os_disk[0].disk_size_gb == 512 && output.deployment.nodes[n].disk_gib == 512 if local.nodes[n].role == "worker"]) &&
      azurerm_lb_rule.vm[0].backend_port == 8443 && length(azurerm_network_interface_backend_address_pool_association.vm) == 3 && azurerm_servicebus_queue.queue_delivery[0].status == "Active" &&
      one(azurerm_role_assignment.queue_receiver).role_definition_name == "Azure Service Bus Data Receiver" &&
      one(azurerm_role_assignment.queue_receiver).scope == one(azurerm_servicebus_queue.queue_delivery).id &&
      one(azurerm_role_assignment.queue_receiver).principal_id == one(azurerm_user_assigned_identity.queue_receiver).principal_id &&
    length(azurerm_role_assignment.queue_sender) == 1 && output.delivery.history == var.site.history)
    error_message = "Check worker sizing and history-bound Service Bus."
  }
}
run "missing_password" {
  command = plan
  variables { db_password = null }
  expect_failures = [var.db_password]
}
run "refuse_shared_zone" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { zones = ["1", "1"] }) }
  expect_failures = [var.site]
}
run "refuse_public_client" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { client_cidr = "0.0.0.0/0" }) }
  expect_failures = [var.site]
}
run "refuse_queue_before_history" {
  command = plan
  variables { site = merge(jsondecode(file("managed.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture" }, { delivery = true }) }
  expect_failures = [var.site]
}
run "refuse_stranded_cold_slots" {
  command = plan
  variables {
    site = merge(jsondecode(file("kubernetes.tfvars.json")).site, {
      builder_pools = {
        steady = { worker_slots = 4, min_nodes = 1, max_nodes = 2, warm_workers = 2 }
        burst  = { worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0 }
      }
    })
  }
  expect_failures = [var.site]
}
run "refuse_bad_control_target" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { control_cpu_targets = { coordinator = 60, gateway = 90.5, highs = 70 } }) }
  expect_failures = [var.site]
}
run "refuse_missing_pool" {
  command = plan
  variables {
    site = merge(jsondecode(file("kubernetes.tfvars.json")).site, {
      builder_pools = { steady = { worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0 } }
    })
  }
  expect_failures = [var.site]
}
run "refuse_vm_ingress_for_kubernetes" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { ingress = true }) }
  expect_failures = [var.site]
}
run "refuse_small_builder" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { shapes = { steady = { instance_type = "Standard_D2s_v5" } } }) }
  expect_failures = [var.site]
}
run "refuse_vm_shape_on_cluster" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { shapes = { worker = { disk_gib = 256 } } }) }
  expect_failures = [var.site]
}
run "refuse_database_shape" {
  command = plan
  variables { site = merge(jsondecode(file("nixos-ha.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture" }, { shapes = { database = { disk_gib = 256 } } }) }
  expect_failures = [var.site]
}
run "refuse_empty_shape" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { shapes = { steady = {} } }) }
  expect_failures = [var.site]
}
run "reject_aks_reserved" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { custom_builder_pools = {
    aksmanagedap = { id = 17, capacity_type = "ON_DEMAND", worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0 }
  } }) }
  expect_failures = [var.site]
}
run "one_regular_pool" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { custom_builder_pools = {
    build = { id = 8, capacity_type = "ON_DEMAND", worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0 }
  } }) }
  assert {
    condition     = length(azurerm_kubernetes_cluster_node_pool.kube_builder) == 1 && azurerm_kubernetes_cluster_node_pool.kube_builder["build"].priority == "Regular" && output.builder_budget.SPOT.max_nodes == 0
    error_message = "One regional regular pool can serve both worker slots."
  }
}
