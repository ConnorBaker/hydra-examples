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
