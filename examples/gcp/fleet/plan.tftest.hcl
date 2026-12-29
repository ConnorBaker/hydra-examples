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
    target = google_service_account.writer
    values = { email = "writer@example-project.iam.gserviceaccount.com", name = "projects/example-project/serviceAccounts/writer@example-project.iam.gserviceaccount.com" }
  }
  override_resource {
    target = google_service_account.reader
    values = { email = "reader@example-project.iam.gserviceaccount.com", name = "projects/example-project/serviceAccounts/reader@example-project.iam.gserviceaccount.com" }
  }
}
run "ha" {
  command = plan
  variables { site = merge(jsondecode(file("nixos-ha.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture" }) }
  assert {
    condition = (length(output.deployment.nodes) == 12 && length(google_sql_database_instance.db) == 0 && output.deployment.writer == "writer.hydra.internal" && length(google_pubsub_topic.queue) == 0 && length(google_compute_forwarding_rule.vm) == 0 &&
    length(google_compute_firewall.vm_deny) == 1 && length(google_compute_instance_group.vm) == 0 && length(distinct([for n in local.nodes : n.az if n.role == "database"])) == 3 && alltrue([for n, h in google_compute_instance.vm : h.zone == local.nodes[n].az && length(h.network_interface[0].access_config) == 0 && length(h.service_account) == (local.nodes[n].role == "worker" ? 1 : 0)]))
    error_message = "Expect private multi-zone VMs with Patroni, no cloud database or queue, and only builders with cache identities."
  }
}
run "ha_open" {
  command = plan
  variables { site = merge(jsondecode(file("nixos-ha.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture", ingress = true }) }
  assert {
    condition = (google_compute_forwarding_rule.vm[0].load_balancing_scheme == "INTERNAL" && toset(keys(google_compute_instance_group.vm)) == toset(var.site.zones) &&
    one(google_compute_region_backend_service.vm[0].failover_policy).drop_traffic_if_unhealthy && length([for b in google_compute_region_backend_service.vm[0].backend : b if b.failover]) == 1 && output.delivery == null)
    error_message = "HA ingress needs private HTTPS with a control in every zone and no managed delivery."
  }
}
run "refuse_ha_missing_control_zone" {
  command = plan
  variables { site = merge(jsondecode(file("nixos-ha.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture", counts = { control = 2 } }) }
  expect_failures = [var.site]
}
run "managed" {
  command = plan
  variables { site = merge(jsondecode(file("managed.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture" }) }
  assert {
    condition = (length(output.deployment.nodes) == 9 && local.nodes.evaluator1.az != local.nodes.evaluator3.az && local.nodes.evaluator2.az != local.nodes.evaluator4.az && length(google_compute_forwarding_rule.vm) == 0 &&
      alltrue([for s in google_sql_database_instance.db[0].settings : s.availability_type == "REGIONAL" && s.backup_configuration[0].point_in_time_recovery_enabled && !s.ip_configuration[0].ipv4_enabled && s.ip_configuration[0].ssl_mode == "ENCRYPTED_ONLY" && s.ip_configuration[0].server_ca_mode == "GOOGLE_MANAGED_CAS_CA"]) &&
    output.deployment.writer == "writer.test.sql-psa.goog" && one(google_dns_record_set.db[0].rrdatas) == "10.88.10.12" && google_pubsub_subscription.queue["delivery"].dead_letter_policy[0].max_delivery_attempts == 5 && length(jsondecode(google_pubsub_topic_iam_policy.queue["delivery"].policy_data).bindings) == 0 && output.delivery == null)
    error_message = "Require private, restorable Cloud SQL, correct certificate SAN and no Pub/Sub sender or ingress until admission."
  }
}
run "kubernetes" {
  command = plan
  variables { site = jsondecode(file("kubernetes.tfvars.json")).site }
  assert {
    condition = (length(local.vm_nodes) == 0 && length(google_sql_database_instance.db) == 1 && length(google_pubsub_topic.queue) == 0 && google_container_cluster.fleet[0].private_cluster_config[0].enable_private_endpoint && google_container_cluster.fleet[0].private_cluster_config[0].enable_private_nodes && google_container_cluster.fleet[0].datapath_provider == "ADVANCED_DATAPATH" &&
      length(local.service_groups) == 2 && google_container_node_pool.kube["burst"].node_config[0].spot && alltrue([for name in keys(local.pools) : google_container_node_pool.kube[name].autoscaling[0].total_min_node_count == 0 && google_container_node_pool.kube[name].autoscaling[0].total_max_node_count == 2 && google_container_node_pool.kube[name].node_config[0].labels["hydra.io/builder"] == name]) &&
    google_storage_bucket.cache.public_access_prevention == "enforced" && google_storage_bucket.cache.uniform_bucket_level_access && output.deployment.cache.reader != output.deployment.cache.writer && google_storage_bucket_iam_member.cache["reader"].role == "roles/storage.objectViewer" && endswith(google_service_account_iam_member.cache["reader"].member, "[hydra-fleet/hydra-cache-reader]"))
    error_message = "GKE must be private, autoscale independent pools and separate signer and recovery permissions."
  }
  assert {
    condition = (alltrue([for n in keys(local.service_groups) : google_container_node_pool.kube[n].node_config[0].machine_type == "e2-standard-32" && google_container_node_pool.kube[n].node_count == 1 && google_container_node_pool.kube[n].max_pods_per_node == 110]) &&
      alltrue([for n in keys(local.pools) : google_container_node_pool.kube[n].max_pods_per_node == 32 && google_container_node_pool.kube[n].initial_node_count == 0]) &&
      output.deployment.listener_cpu_targets == null && output.deployment.control_cpu_targets == tomap({ coordinator = 75, gateway = 65, highs = 70 }) &&
      alltrue([for p in output.deployment.worker_capacity : p.worker_slots == 2 && p.warm_workers == 0]) &&
    alltrue([for b in output.builder_budget : b.idle_nodes == 0 && b.max_nodes == 2 && b.max_root_gib == 256]))
    error_message = "Reserve service headroom in either zone. Default to four cold worker slots and no listener growth."
  }
}
run "warm_and_growing" {
  command = plan
  variables {
    site = merge(jsondecode(file("kubernetes.tfvars.json")).site, {
      builder_pools = {
        steady = { worker_slots = 4, min_nodes = 2, max_nodes = 3, warm_workers = 1 }
        burst  = { worker_slots = 3, min_nodes = 0, max_nodes = 2, warm_workers = 1 }
      }
      control_cpu_targets  = { coordinator = 40, gateway = 75, highs = 90 }
      listener_cpu_targets = { eval-a = 55, eval-b = 70 }
    })
  }
  assert {
    condition = (alltrue([for name, pool in var.site.builder_pools : google_container_node_pool.kube[name].autoscaling[0].total_min_node_count == pool.min_nodes && google_container_node_pool.kube[name].autoscaling[0].total_max_node_count == pool.max_nodes]) &&
      google_container_node_pool.kube["steady"].initial_node_count == 1 && google_container_node_pool.kube["burst"].initial_node_count == 0 &&
      output.deployment.control_cpu_targets == tomap(var.site.control_cpu_targets) && output.deployment.listener_cpu_targets == tomap(var.site.listener_cpu_targets) &&
      output.deployment.builder_pools.steady.id == 1 && output.deployment.builder_pools.burst.id == 2 &&
      alltrue([for name, p in output.deployment.worker_capacity : (p.worker_slots == var.site.builder_pools[name].worker_slots && p.warm_workers == var.site.builder_pools[name].warm_workers &&
      p.min_size == var.site.builder_pools[name].min_nodes && p.max_size == var.site.builder_pools[name].max_nodes)]) &&
    output.builder_budget.ON_DEMAND.idle_nodes == 2 && output.builder_budget.SPOT.idle_nodes == 1 && output.builder_budget.ON_DEMAND.max_root_gib == 384)
    error_message = "Keep stable IDs, export both HPA settings and distinguish worker slots, warm Pods, idle nodes and pool caps."
  }
}
run "dispatch" {
  command = plan
  variables { site = merge(jsondecode(file("managed.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture", ingress = true, delivery = true, sender = "sender@example-project.iam.gserviceaccount.com", history = format("%064d", 7) }) }
  assert {
    condition     = (google_compute_forwarding_rule.vm[0].load_balancing_scheme == "INTERNAL" && length(google_compute_instance_group.vm) == 2 && one(jsondecode(google_pubsub_topic_iam_policy.queue["delivery"].policy_data).bindings[0].members) == "serviceAccount:${var.site.sender}" && output.delivery.history == var.site.history)
    error_message = "Admission should bind the HTTPS VIP and exactly one separate queue publisher."
  }
}
run "reject_http" {
  command = plan
  variables { site = jsondecode(file("kubernetes.tfvars.json")).site }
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
  variables { site = merge(jsondecode(file("managed.tfvars.json")).site, { ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture", delivery = true }) }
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
      google_container_node_pool.kube["burst"].initial_node_count == 1 && google_container_node_pool.kube["burst"].autoscaling[0].location_policy == "BALANCED" &&
    google_container_node_pool.kube["burst"].autoscaling[0].total_min_node_count == 1)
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
