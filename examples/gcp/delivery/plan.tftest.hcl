mock_provider "google" {
  mock_data "google_compute_forwarding_rule" {
    defaults = {
      ip_address = "10.63.3.10", ip_protocol = "TCP", ports = ["443"], load_balancing_scheme = "INTERNAL", allow_global_access = false
      network    = "projects/example-project/global/networks/private-vpc"
    }
  }
  mock_data "google_compute_subnetwork" {
    defaults = {
      network       = "projects/example-project/global/networks/private-vpc"
      ip_cidr_range = "10.63.2.0/24", private_ip_google_access = true, stack_type = "IPV4_ONLY"
    }
  }
  mock_resource "google_service_account" {
    defaults = { email = "schedule-hydravmdemo42@example-project.iam.gserviceaccount.com" }
  }
}
variables {
  deployment = {
    provider     = "gcp", profile = "managed", ingress = true, account = "example-project", region = "us-central1"
    cache_bucket = "hydra-hydravmdemo42-cache", hostname = "fleet.example.invalid", gateway_ip = "10.63.3.10", client_cidr = "10.63.2.0/24"
  }
  delivery = {
    provider = "gcp", endpoint = "example-project", hostname = "fleet.example.invalid", history = format("%064d", 7)
    source   = "projects/example-project/subscriptions/delivery-hydravmdemo42", receiver = "delivery-hydravmdemo42@example-project.iam.gserviceaccount.com"
  }
  wire_history    = format("%064d", 7)
  canary_operator = "verifier@example.invalid"
  subnetwork      = "trusted-clients"
  image           = "us-central1-docker.pkg.dev/example-project/hydra/delivery@sha256:${format("%064d", 3)}"
}
run "manual_canary" {
  command = plan
  assert {
    condition = (length(google_cloud_scheduler_job.poll) == 0 &&
      jsondecode(google_cloud_run_v2_job_iam_policy.invoke.policy_data) == { bindings = [{ role = "roles/run.invoker", members = ["user:verifier@example.invalid"] }] } &&
      one([for execution in google_cloud_run_v2_job.consumer.template : execution.task_count == 1 && execution.parallelism == 1 &&
        one([for task in execution.template : task.timeout == "120s" && task.max_retries == 0 && task.service_account == var.delivery.receiver &&
          one([for container in task.containers : container.image == var.image && one(container.env).name == "DELIVERY_JSON" && one(container.env).value == jsonencode(var.delivery)]) &&
          one([for vpc in task.vpc_access : vpc.egress == "ALL_TRAFFIC" && one(vpc.network_interfaces).network == "private-vpc" &&
            one(vpc.network_interfaces).subnetwork == var.subnetwork && one(one(vpc.network_interfaces).tags) == "delivery-hydravmdemo42"
          ])
        ])
    ]))
    error_message = "Require manual-only invocation, one bounded task, original delivery, attached receiver and all traffic through the client subnet."
  }
}
run "scheduled_private_ca" {
  command = plan
  variables {
    scheduled          = true
    gateway_ca_version = "8"
  }
  assert {
    condition = (google_service_account.scheduler.account_id == "schedule-hydravmdemo42" &&
      jsondecode(google_cloud_run_v2_job_iam_policy.invoke.policy_data) == { bindings = [{ role = "roles/run.invoker", members = ["serviceAccount:schedule-hydravmdemo42@example-project.iam.gserviceaccount.com"] }] } &&
      one([for poll in google_cloud_scheduler_job.poll : poll.schedule == "*/5 * * * *" && poll.retry_config[0].retry_count == 0 && poll.retry_config[0].max_retry_duration == "0s" &&
        one([for http in poll.http_target : http.uri == "https://run.googleapis.com/v2/projects/example-project/locations/us-central1/jobs/delivery-hydravmdemo42:run" &&
          http.http_method == "POST" && base64decode(http.body) == "{}" && http.oauth_token[0].service_account_email == "schedule-hydravmdemo42@example-project.iam.gserviceaccount.com"
        ])
        ]) && one([for env in google_cloud_run_v2_job.consumer.template[0].template[0].containers[0].env :
        env.value_source[0].secret_key_ref[0].secret == "delivery-hydravmdemo42-ca" && env.value_source[0].secret_key_ref[0].version == "8" if env.name == "GATEWAY_CA_PEM"
    ]))
    error_message = "Only the scheduler can invoke, via OAuth without overrides or retries. Pin the CA reference."
  }
}
run "reject_foreign_provider" {
  command = plan
  variables {
    delivery = {
      provider = "azure", endpoint = "example-project", hostname = "fleet.example.invalid", history = format("%064d", 7)
      source   = "projects/example-project/subscriptions/delivery-hydravmdemo42", receiver = "delivery-hydravmdemo42@example-project.iam.gserviceaccount.com"
    }
  }
  expect_failures = [var.delivery]
}
run "reject_foreign_receiver" {
  command = plan
  variables {
    delivery = {
      provider = "gcp", endpoint = "example-project", hostname = "fleet.example.invalid", history = format("%064d", 7)
      source   = "projects/example-project/subscriptions/delivery-hydravmdemo42", receiver = "other-site@example-project.iam.gserviceaccount.com"
    }
  }
  expect_failures = [var.delivery]
}
run "reject_foreign_source" {
  command = plan
  variables {
    delivery = {
      provider = "gcp", endpoint = "example-project", hostname = "fleet.example.invalid", history = format("%064d", 7)
      source   = "projects/example-project/subscriptions/delivery-hydravmdemo42-dead", receiver = "delivery-hydravmdemo42@example-project.iam.gserviceaccount.com"
    }
  }
  expect_failures = [var.delivery]
}
run "reject_extra_field" {
  command = plan
  variables {
    delivery = {
      provider = "gcp", endpoint = "example-project", hostname = "fleet.example.invalid", history = format("%064d", 7), extra = "unexpected"
      source   = "projects/example-project/subscriptions/delivery-hydravmdemo42", receiver = "delivery-hydravmdemo42@example-project.iam.gserviceaccount.com"
    }
  }
  expect_failures = [var.delivery]
}
run "reject_stale_history" {
  command = plan
  variables { wire_history = format("%064d", 8) }
  expect_failures = [var.delivery]
}
run "reject_mutable_image" {
  command = plan
  variables { image = "us-central1-docker.pkg.dev/example-project/hydra/delivery:latest" }
  expect_failures = [var.image]
}
run "reject_short_digest" {
  command = plan
  variables { image = "us-central1-docker.pkg.dev/example-project/hydra/delivery@sha256:1234" }
  expect_failures = [var.image]
}
run "reject_floating_ca" {
  command = plan
  variables { gateway_ca_version = "latest" }
  expect_failures = [var.gateway_ca_version]
}
run "reject_closed_ingress" {
  command = plan
  variables {
    deployment = {
      provider     = "gcp", profile = "managed", ingress = false, account = "example-project", region = "us-central1"
      cache_bucket = "hydra-hydravmdemo42-cache", hostname = "fleet.example.invalid", gateway_ip = "10.63.3.10", client_cidr = "10.63.2.0/24"
    }
  }
  expect_failures = [var.deployment]
}
run "reject_untrusted_subnet" {
  command = plan
  override_data {
    target = data.google_compute_subnetwork.client
    values = { ip_cidr_range = "10.63.4.0/24", private_ip_google_access = true, stack_type = "IPV4_ONLY", network = "projects/example-project/global/networks/private-vpc" }
  }
  expect_failures = [data.google_compute_subnetwork.client]
}
run "reject_public_api_path" {
  command = plan
  override_data {
    target = data.google_compute_subnetwork.client
    values = { ip_cidr_range = "10.63.2.0/24", private_ip_google_access = false, stack_type = "IPV4_ONLY", network = "projects/example-project/global/networks/private-vpc" }
  }
  expect_failures = [data.google_compute_subnetwork.client]
}
run "reject_public_gateway" {
  command = plan
  override_data {
    target = data.google_compute_forwarding_rule.gateway
    values = {
      ip_address = "10.63.3.10", ip_protocol = "TCP", ports = ["443"], load_balancing_scheme = "EXTERNAL", allow_global_access = false
      network    = "projects/example-project/global/networks/private-vpc"
    }
  }
  expect_failures = [data.google_compute_forwarding_rule.gateway]
}
