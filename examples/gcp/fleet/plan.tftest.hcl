mock_provider "google" {
  mock_data "google_compute_subnetwork" {
    defaults = { self_link = "https://www.googleapis.com/compute/v1/projects/example-project/regions/us-central1/subnetworks/hydra-nodes", ip_cidr_range = "10.63.3.0/24", network = "projects/example-project/global/networks/private-vpc", private_ip_google_access = true }
  }
  mock_data "google_project_organization_policy" {
    defaults = { boolean_policy = [{ enforced = true }] }
  }
  mock_data "google_project" {
    defaults = { number = "123456789012" }
  }
  mock_resource "google_sql_database_instance" {
    defaults = {
      dns_names = [
        { connection_type = "PUBLIC", dns_scope = "INSTANCE", name = "wrong.invalid." },
        { connection_type = "PRIVATE_SERVICES_ACCESS", dns_scope = "CLUSTER", name = "wrong2.invalid." },
        { connection_type = "PRIVATE_SERVICES_ACCESS", dns_scope = "INSTANCE", name = "writer.test.sql-psa.goog." }
      ]
      private_ip_address = "10.88.10.12"
    }
  }
  mock_resource "google_service_account" {
    defaults = { email = "consumer@example-project.iam.gserviceaccount.com", member = "serviceAccount:consumer@example-project.iam.gserviceaccount.com" }
  }
  override_resource {
    target = google_service_account.queue_receiver
    values = { email = "delivery-hydravmdemo42@example-project.iam.gserviceaccount.com" }
  }
  override_resource {
    target = google_pubsub_subscription.queue["delivery"]
    values = { id = "projects/example-project/subscriptions/delivery-hydravmdemo42" }
  }
  override_resource {
    target = google_service_account.writer
    values = { email = "writer@example-project.iam.gserviceaccount.com", name = "projects/example-project/serviceAccounts/writer@example-project.iam.gserviceaccount.com" }
  }
  override_resource {
    target = google_service_account.reader
    values = { email = "reader@example-project.iam.gserviceaccount.com", name = "projects/example-project/serviceAccounts/reader@example-project.iam.gserviceaccount.com" }
  }
}
variables {
  site = jsondecode(file("kubernetes.tfvars.json")).site
}
run "ha" {
  command = plan
  variables { site = merge(jsondecode(file("nixos-ha.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture" }) }
  assert {
    condition = (length(output.deployment.nodes) == 12 && length(google_sql_database_instance.db) == 0 && output.deployment.writer == "writer.hydra.internal" && length(google_pubsub_topic.queue) == 0 && length(google_compute_forwarding_rule.vm) == 0 &&
      length(google_compute_firewall.vm_deny) == 1 && length(google_compute_instance_group.vm) == 0 && length(distinct([local.nodes.db1.az, local.nodes.db2.az, local.nodes.db3.az])) == 3 && alltrue([for n, h in google_compute_instance.vm : h.zone == local.nodes[n].az &&
        h.machine_type == { control = "n2-standard-2", evaluator = "n2-highmem-2", worker = "n2-custom-8-16384", database = "n2-standard-2" }[local.nodes[n].role] &&
    google_compute_disk.vm[n].size == { control = 40, evaluator = 64, worker = 200, database = 32 }[local.nodes[n].role] && length(h.network_interface[0].access_config) == 0 && length(h.service_account) == (local.nodes[n].role == "worker" ? 1 : 0)]))
    error_message = "Require private three-zone Patroni and worker-only publishers."
  }
}
run "ha_open" {
  command = plan
  variables {
    site = merge(jsondecode(file("nixos-ha.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture" }, {
      ingress = true
      shapes  = { control = { instance_type = "n2-standard-4", disk_gib = 256 }, evaluator = { instance_type = "n2-highmem-4" } }
    })
  }
  assert {
    condition = (alltrue([for n, vm in google_compute_instance.vm : vm.machine_type == "n2-standard-4" && google_compute_disk.vm[n].size == 256 && output.deployment.nodes[n].disk_gib == 256 if local.nodes[n].role == "control"]) &&
      google_compute_instance.vm["evaluator1"].machine_type == "n2-highmem-4" && output.deployment.nodes.evaluator1.disk_gib == 64 &&
      google_compute_forwarding_rule.vm[0].load_balancing_scheme == "INTERNAL" && toset(keys(google_compute_instance_group.vm)) == toset(var.site.zones) &&
    one(google_compute_region_backend_service.vm[0].failover_policy).drop_traffic_if_unhealthy && length([for b in google_compute_region_backend_service.vm[0].backend : b if b.failover]) == 1 && output.delivery == null)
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
    condition = (length(output.deployment.nodes) == 9 && local.nodes.evaluator1.az != local.nodes.evaluator3.az && local.nodes.evaluator2.az != local.nodes.evaluator4.az && length(google_compute_forwarding_rule.vm) == 0 &&
      alltrue([for s in google_sql_database_instance.db[0].settings : s.availability_type == "REGIONAL" && s.backup_configuration[0].point_in_time_recovery_enabled && !s.ip_configuration[0].ipv4_enabled && s.ip_configuration[0].ssl_mode == "ENCRYPTED_ONLY" && s.ip_configuration[0].server_ca_mode == "GOOGLE_MANAGED_CAS_CA"]) &&
    output.deployment.writer == "writer.test.sql-psa.goog" && one(google_dns_record_set.db[0].rrdatas) == "10.88.10.12" && google_pubsub_subscription.queue["delivery"].dead_letter_policy[0].max_delivery_attempts == 5 && length(jsondecode(google_pubsub_topic_iam_policy.queue["delivery"].policy_data).bindings) == 0 && output.delivery == null)
    error_message = "Require restorable private Cloud SQL, correct SAN and closed ingress and delivery."
  }
}
run "kubernetes" {
  command = plan
  assert {
    condition = (length(local.vm_nodes) == 0 && length(google_sql_database_instance.db) == 1 && length(google_pubsub_topic.queue) == 0 && one([for c in google_container_cluster.fleet : c.private_cluster_config[0].enable_private_endpoint && c.private_cluster_config[0].enable_private_nodes && c.datapath_provider == "ADVANCED_DATAPATH"]) &&
      length(local.service_groups) == 2 && toset(keys(google_container_node_pool.kube)) == toset(["steady", "burst", "service1", "service2"]) && google_container_node_pool.kube["burst"].node_config[0].spot &&
      google_container_node_pool.kube["burst"].autoscaling[0].location_policy == "ANY" &&
    google_storage_bucket.cache.public_access_prevention == "enforced" && google_storage_bucket.cache.uniform_bucket_level_access && output.deployment.cache.reader != output.deployment.cache.writer && google_storage_bucket_iam_member.cache["reader"].role == "roles/storage.objectViewer" && endswith(google_service_account_iam_member.cache["reader"].member, "[hydra-fleet/hydra-cache-reader]"))
    error_message = "Require private GKE, autoscaling and separate recovery permissions."
  }
  assert {
    condition     = toset(google_project_iam_custom_role.publisher.permissions) == toset(["storage.objects.get", "storage.objects.create"])
    error_message = "Publisher may read or create, never delete or overwrite."
  }
  assert {
    condition = (alltrue([for n, p in google_container_node_pool.kube : contains(keys(local.service_groups), n) ?
      p.node_config[0].machine_type == "e2-standard-32" && p.node_count == 1 && p.max_pods_per_node == 110 :
      p.node_config[0].machine_type == "e2-standard-4" && p.node_config[0].boot_disk[0].size_gb == 128 && p.max_pods_per_node == 32 && p.initial_node_count == 0 && p.node_config[0].labels["hydra.io/builder"] == n &&
      p.autoscaling[0].total_min_node_count == 0 && p.autoscaling[0].total_max_node_count == 2]) &&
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
      shapes = { steady = { instance_type = "e2-standard-8" }, burst = { disk_gib = 256 } }
      builder_pools = {
        steady = { worker_slots = 4, min_nodes = 2, max_nodes = 3, warm_workers = 1 }
        burst  = { worker_slots = 3, min_nodes = 0, max_nodes = 2, warm_workers = 1 }
      }
      control_cpu_targets  = { coordinator = 40, gateway = 75, highs = 90 }
      listener_cpu_targets = { eval-a = 55, eval-b = 70 }
    })
  }
  assert {
    condition = (alltrue([for n, p in google_container_node_pool.kube : (
      p.node_config[0].machine_type == (n == "steady" ? "e2-standard-8" : "e2-standard-4") && p.node_config[0].boot_disk[0].size_gb == (n == "steady" ? 128 : 256) &&
      p.autoscaling[0].total_min_node_count == var.site.builder_pools[n].min_nodes && p.autoscaling[0].total_max_node_count == var.site.builder_pools[n].max_nodes &&
      p.initial_node_count == (n == "steady" ? 1 : 0)
      ) if contains(keys(var.site.builder_pools), n)]) && toset(keys(google_container_node_pool.kube)) == toset(["steady", "burst", "service1", "service2"]) && output.builder_budget.SPOT.max_root_gib == 512 &&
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
      toset(keys(google_container_node_pool.kube)) == toset(["burst", "service1", "service2", "steady"]) &&
      alltrue([for n, p in google_container_node_pool.kube : (
        !p.node_config[0].spot && p.autoscaling[0].location_policy == "BALANCED" &&
        p.autoscaling[0].total_min_node_count == 0 && p.autoscaling[0].total_max_node_count == 2 &&
        p.node_config[0].labels["hydra.io/builder"] == n &&
        one([for t in p.node_config[0].taint : t.key == "hydra.io/builder" && t.value == n && t.effect == "NO_SCHEDULE"])
      ) if contains(["steady", "burst"], n)])
    )
    error_message = "Fix only services; retain both autoscaling builder pools without Spot scheduling or costs."
  }
}
run "custom_pools" {
  command = plan
  variables {
    site = merge(jsondecode(file("kubernetes.tfvars.json")).site, {
      shapes = { accel = { instance_type = "e2-standard-8", disk_gib = 256 } }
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
      toset(keys(google_container_node_pool.kube)) == toset(["core", "accel", "service1", "service2"]) &&
      alltrue([for n, p in google_container_node_pool.kube : (
        p.name == n && one(p.network_config).enable_private_nodes && p.node_config[0].labels["hydra.io/builder"] == n &&
        one([for t in p.node_config[0].taint : t.key == "hydra.io/builder" && t.value == n && t.effect == "NO_SCHEDULE"]) &&
        p.initial_node_count == 1 && p.autoscaling[0].total_min_node_count == var.site.custom_builder_pools[n].min_nodes &&
        p.autoscaling[0].total_max_node_count == var.site.custom_builder_pools[n].max_nodes &&
        (n == "core" ? !p.node_config[0].spot && toset(p.node_locations) == toset(var.site.zones) :
        p.node_config[0].spot && one(p.node_locations) == var.site.zones[1] && p.node_config[0].machine_type == "e2-standard-8" && p.node_config[0].boot_disk[0].size_gb == 256)
      ) if contains(keys(var.site.custom_builder_pools), n)])
    )
    error_message = "Seed only selected zones; keep private tainted pools, total autoscaling limits and fixed service groups."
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
    service1 = { id = 17, capacity_type = "ON_DEMAND", worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0 }
  } }) }
  expect_failures = [var.site]
}
run "refuse_large_custom_roster" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { custom_builder_pools = {
    core = { id = 17, capacity_type = "ON_DEMAND", worker_slots = 33, min_nodes = 0, max_nodes = 2, warm_workers = 0 }
  } }) }
  expect_failures = [var.site]
}
run "refuse_bootstrap_pool" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { custom_builder_pools = {
    default-pool = { id = 17, capacity_type = "ON_DEMAND", worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0 }
  } }) }
  expect_failures = [var.site]
}
run "refuse_single_zone_regular" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { custom_builder_pools = {
    core = { id = 17, capacity_type = "ON_DEMAND", worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0, zone_indexes = [1] }
  } }) }
  expect_failures = [var.site]
}
run "refuse_invalid_pool_id" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { custom_builder_pools = {
    core = { id = 1000, capacity_type = "ON_DEMAND", worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0 }
  } }) }
  expect_failures = [var.site]
}
run "refuse_fixed_listeners" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { fixed_services = true, listener_cpu_targets = { eval-a = 55, eval-b = 70 } }) }
  expect_failures = [var.site]
}
run "refuse_vm_burst_type" {
  command = plan
  variables { site = merge(jsondecode(file("nixos-ha.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture" }, { burst_capacity_type = "ON_DEMAND" }) }
  expect_failures = [var.site]
}
run "dispatch" {
  command = plan
  variables {
    site = merge(jsondecode(file("managed.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture" }, {
      ingress  = true
      delivery = true
      sender   = "sender@example-project.iam.gserviceaccount.com"
      history  = format("%064d", 7)
      shapes   = { worker = { instance_type = "n2-custom-16-32768", disk_gib = 512 } }
    })
  }
  assert {
    condition = (alltrue([for n, vm in google_compute_instance.vm : vm.machine_type == "n2-custom-16-32768" && google_compute_disk.vm[n].size == 512 && output.deployment.nodes[n].disk_gib == 512 if local.nodes[n].role == "worker"]) &&
    google_compute_forwarding_rule.vm[0].load_balancing_scheme == "INTERNAL" && length(google_compute_instance_group.vm) == 2 && one(jsondecode(google_pubsub_topic_iam_policy.queue["delivery"].policy_data).bindings[0].members) == "serviceAccount:${var.site.sender}" && output.delivery.history == var.site.history)
    error_message = "Check worker sizing, HTTPS and sole Pub/Sub sender."
  }
}
run "reject_http" {
  command = plan
  override_data {
    target = data.google_project_organization_policy.store_tls
    values = { boolean_policy = [{ enforced = false }] }
  }
  expect_failures = [google_storage_bucket.cache]
}
run "refuse_shared_zone" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { zones = ["us-central1-a", "us-central1-a"] }) }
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
run "full_roster_odd_floor" {
  command = plan
  variables {
    site = merge(jsondecode(file("kubernetes.tfvars.json")).site, {
      builder_pools = {
        steady = { worker_slots = 30, min_nodes = 0, max_nodes = 30, warm_workers = 0 }
        burst  = { worker_slots = 2, min_nodes = 1, max_nodes = 2, warm_workers = 0 }
      }
    })
  }
  assert {
    condition = (output.builder_budget.ON_DEMAND.max_nodes == 30 && output.builder_budget.SPOT.idle_nodes == 1 &&
    one([for p in google_container_node_pool.kube : p.initial_node_count == 1 && p.autoscaling[0].location_policy == "BALANCED" && p.autoscaling[0].total_min_node_count == 1 if p.name == "burst"]))
    error_message = "Seed each zone without multiplying the floor or exceeding the cap, even with all 32 slots."
  }
}
run "refuse_oversized_roster" {
  command = plan
  variables {
    site = merge(jsondecode(file("kubernetes.tfvars.json")).site, {
      builder_pools = {
        steady = { worker_slots = 31, min_nodes = 0, max_nodes = 16, warm_workers = 0 }
        burst  = { worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0 }
      }
    })
  }
  expect_failures = [var.site]
}
run "refuse_impossible_startup" {
  command = plan
  variables {
    site = merge(jsondecode(file("kubernetes.tfvars.json")).site, {
      builder_pools = {
        steady = { worker_slots = 3, min_nodes = 3, max_nodes = 3, warm_workers = 0 }
        burst  = { worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0 }
      }
    })
  }
  expect_failures = [google_container_node_pool.kube["steady"]]
}
run "refuse_one_listener_target" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { listener_cpu_targets = { eval-a = 60 } }) }
  expect_failures = [var.site]
}
run "refuse_vm_ingress_for_kubernetes" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { ingress = true }) }
  expect_failures = [var.site]
}
run "refuse_small_disk" {
  command = plan
  variables { site = merge(jsondecode(file("managed.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture" }, { shapes = { worker = { disk_gib = 64 } } }) }
  expect_failures = [var.site]
}
run "refuse_unknown_shape_key" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { shapes = { steady = { disk_gib = 256, size = 4 } } }) }
  expect_failures = [var.site]
}
run "refuse_text_disk" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { shapes = { steady = { disk_gib = "256" } } }) }
  expect_failures = [var.site]
}
run "three_pools" {
  command = plan
  variables { site = merge(jsondecode(file("kubernetes.tfvars.json")).site, { custom_builder_pools = {
    fast = { id = 81, capacity_type = "ON_DEMAND", worker_slots = 3, min_nodes = 0, max_nodes = 2, warm_workers = 1 }
    east = { id = 23, capacity_type = "ON_DEMAND", worker_slots = 1, min_nodes = 1, max_nodes = 1, warm_workers = 1, zone_indexes = [0] }
    spot = { id = 7, capacity_type = "SPOT", worker_slots = 3, min_nodes = 0, max_nodes = 2, warm_workers = 0, zone_indexes = [1] }
  } }) }
  assert {
    condition     = length(google_container_node_pool.kube) == 5 && output.builder_budget.ON_DEMAND == { idle_nodes = 2, max_nodes = 3, max_root_gib = 384 } && output.builder_budget.SPOT.max_nodes == 2 && one(google_container_node_pool.kube["east"].node_locations) == var.site.zones[0]
    error_message = "Aggregate two regular pools separately from one Spot pool."
  }
}
