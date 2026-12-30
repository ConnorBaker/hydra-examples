terraform {
  required_version = ">= 1.11.0"
  required_providers {
    google = { source = "registry.terraform.io/hashicorp/google", version = "7.46.2" }
  }
}

variable "deployment" {
  nullable = false
  type = object({
    provider     = string, profile = string, ingress = bool, account = string, region = string
    cache_bucket = string, hostname = string, gateway_ip = string, client_cidr = string
  })
  validation {
    condition = try(var.deployment.provider == "gcp" && var.deployment.profile == "managed" && var.deployment.ingress &&
      can(regex("^hydra-[a-z][a-z0-9]{7,15}-cache$", var.deployment.cache_bucket)) &&
      can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.deployment.account)) && can(regex("^[a-z]+-[a-z]+[0-9]+$", var.deployment.region)) &&
      length(var.deployment.hostname) <= 253 && can(regex("^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?[.])+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$", var.deployment.hostname)) &&
      tonumber(split("/", var.deployment.client_cidr)[1]) <= 26 && !cidrcontains(var.deployment.client_cidr, var.deployment.gateway_ip) &&
      alltrue([for addr in [var.deployment.client_cidr, "${var.deployment.gateway_ip}/32"] :
    anytrue([for block in ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"] : cidrcontains(block, addr)])]), false)
    error_message = "Use the enabled GCP managed VM deployment with private HTTPS and a dedicated /26 or larger private client range."
  }
}

locals {
  project = var.deployment.account
  region  = var.deployment.region
  # The fleet names the bucket, forwarding rule, subscription and receiver from site.name.
  site = trimsuffix(trimprefix(var.deployment.cache_bucket, "hydra-"), "-cache")
  job  = "delivery-${local.site}"
}
provider "google" {
  project = local.project
  region  = local.region
}

variable "wire_history" {
  type = string
  validation {
    condition     = can(regex("^[a-f0-9]{64}$", var.wire_history))
    error_message = "Supply the wireHistory from independent admission evidence."
  }
}
variable "delivery" {
  # Do not let object conversion discard extra fields or coerce their types.
  type     = any
  nullable = false
  validation {
    condition = var.delivery == {
      provider = "gcp", endpoint = local.project, hostname = var.deployment.hostname, history = var.wire_history
      source   = "projects/${local.project}/subscriptions/${local.job}"
      receiver = "${local.job}@${local.project}.iam.gserviceaccount.com"
    }
    error_message = "Expected only the six public fields of this site's enabled Pub/Sub delivery output and the verified wire history."
  }
}
variable "image" {
  type = string
  validation {
    condition     = can(regex("^${local.region}-docker[.]pkg[.]dev/${local.project}/[a-z][a-z0-9-]*/[a-z0-9][a-z0-9._-]*@sha256:[0-9a-f]{64}$", var.image))
    error_message = "Pin the reviewed amd64 image by digest in this project's regional Artifact Registry."
  }
}
variable "gateway_ca_version" {
  type    = string
  default = null
  validation {
    condition     = var.gateway_ca_version == null || can(regex("^[1-9][0-9]*$", var.gateway_ca_version))
    error_message = "Use a fixed Secret Manager version number or omit for public roots."
  }
}
variable "canary_operator" {
  type = string
  validation {
    condition     = can(regex("^[A-Za-z0-9._+-]+@[a-zA-Z0-9.-]+$", var.canary_operator))
    error_message = "Supply one authorized user's email for manual invocation."
  }
}
variable "scheduled" {
  type    = bool
  default = false
}
variable "subnetwork" {
  type = string
  validation {
    condition     = can(regex("^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$", var.subnetwork))
    error_message = "Supply a regional execution subnet name."
  }
}

data "google_compute_forwarding_rule" "gateway" {
  name = "${local.site}-https"
  lifecycle {
    postcondition {
      condition = (self.ip_address == var.deployment.gateway_ip && self.load_balancing_scheme == "INTERNAL" && !self.allow_global_access &&
      self.ip_protocol == "TCP" && self.ports == toset(["443"]) && basename(self.network) != "default")
      error_message = "Expected the fleet's regional private HTTPS forwarding rule on a nondefault VPC."
    }
  }
}
data "google_compute_subnetwork" "client" {
  name = var.subnetwork
  lifecycle {
    postcondition {
      condition = (self.network == data.google_compute_forwarding_rule.gateway.network && self.ip_cidr_range == var.deployment.client_cidr &&
      self.private_ip_google_access && self.stack_type == "IPV4_ONLY")
      error_message = "Use the exact trusted IPv4 client subnet with Private Google Access on the gateway VPC."
    }
  }
}

resource "google_cloud_run_v2_job" "consumer" {
  name     = local.job
  location = local.region
  template {
    task_count  = 1
    parallelism = 1
    template {
      service_account = var.delivery.receiver
      timeout         = "120s"
      max_retries     = 0
      vpc_access {
        egress = "ALL_TRAFFIC"
        network_interfaces {
          network    = basename(data.google_compute_subnetwork.client.network)
          subnetwork = var.subnetwork
          tags       = [local.job]
        }
      }
      containers {
        image = var.image
        env {
          name  = "DELIVERY_JSON"
          value = jsonencode(var.delivery)
        }
        dynamic "env" {
          for_each = var.gateway_ca_version[*]
          content {
            name = "GATEWAY_CA_PEM"
            value_source {
              secret_key_ref {
                secret  = "${local.job}-ca"
                version = env.value
              }
            }
          }
        }
      }
    }
  }
}

resource "google_service_account" "scheduler" {
  account_id = "schedule-${local.site}"
}
resource "google_cloud_run_v2_job_iam_policy" "invoke" {
  name     = google_cloud_run_v2_job.consumer.name
  location = local.region
  policy_data = jsonencode({ bindings = [{
    role    = "roles/run.invoker"
    members = [var.scheduled ? "serviceAccount:${google_service_account.scheduler.email}" : "user:${var.canary_operator}"]
  }] })
}
# Create only after the manual canary. Pausing after creation could race a dispatch.
resource "google_cloud_scheduler_job" "poll" {
  count      = var.scheduled ? 1 : 0
  depends_on = [google_cloud_run_v2_job_iam_policy.invoke]
  name       = local.job
  schedule   = "*/5 * * * *"
  time_zone  = "Etc/UTC"
  retry_config {
    retry_count        = 0
    max_retry_duration = "0s"
  }
  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${local.project}/locations/${local.region}/jobs/${google_cloud_run_v2_job.consumer.name}:run"
    body        = base64encode("{}")
    headers     = { "Content-Type" = "application/json" }
    oauth_token { service_account_email = google_service_account.scheduler.email }
  }
}
