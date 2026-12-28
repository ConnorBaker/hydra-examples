locals {
  queue_name  = "delivery-${local.name}"
  queue_agent = local.managed ? "serviceAccount:service-${data.google_project.queue[0].number}@gcp-sa-pubsub.iam.gserviceaccount.com" : null
  queue = local.managed ? {
    endpoint = var.site.project
    source   = google_pubsub_subscription.queue["delivery"].id
    receiver = google_service_account.queue_receiver[0].email
  } : null
}

data "google_project" "queue" {
  count      = local.managed ? 1 : 0
  project_id = var.site.project
}

resource "google_service_account" "queue_receiver" {
  count      = local.managed ? 1 : 0
  account_id = local.queue_name

  lifecycle {
    precondition {
      condition = !var.site.delivery || (
        lower(var.site.sender) != "${local.queue_name}@${var.site.project}.iam.gserviceaccount.com" &&
        "serviceAccount:${lower(var.site.sender)}" != local.queue_agent
      )
      error_message = "Use a separate sender service account, never the receiver or Pub/Sub service agent."
    }
  }
}

resource "google_pubsub_topic" "queue" {
  for_each = local.managed ? { delivery = local.queue_name, dead = "${local.queue_name}-dead" } : {}
  name     = each.value
}

# Never expire either subscription for inactivity. Bound the messages instead.
resource "google_pubsub_subscription" "queue" {
  for_each                   = google_pubsub_topic.queue
  name                       = each.value.name
  topic                      = each.value.id
  ack_deadline_seconds       = 180
  message_retention_duration = each.key == "delivery" ? "345600s" : "1209600s"
  expiration_policy { ttl = "" }
  retry_policy {
    minimum_backoff = "10s"
    maximum_backoff = "180s"
  }
  dynamic "dead_letter_policy" {
    for_each = each.key == "delivery" ? [google_pubsub_topic.queue["dead"].id] : []
    content {
      dead_letter_topic     = dead_letter_policy.value
      max_delivery_attempts = jsondecode(file("${path.module}/../../managed-ec2/queue-policy.json")).maxReceiveCount
    }
  }
}

# Own the full resource policies; check inherited project access separately.
# Forwarding needs the service agent on the source subscription and dead topic.
resource "google_pubsub_subscription_iam_policy" "queue" {
  for_each     = google_pubsub_subscription.queue
  subscription = each.value.name
  policy_data = jsonencode({
    bindings = each.key == "delivery" ? [{
      role    = "roles/pubsub.subscriber"
      members = concat([local.queue_agent], var.site.delivery ? ["serviceAccount:${local.queue.receiver}"] : [])
    }] : []
  })
}

resource "google_pubsub_topic_iam_policy" "queue" {
  for_each = google_pubsub_topic.queue
  topic    = each.value.name
  policy_data = jsonencode({
    bindings = each.key == "dead" || var.site.delivery ? [{
      role    = "roles/pubsub.publisher"
      members = [each.key == "dead" ? local.queue_agent : "serviceAccount:${var.site.sender}"]
    }] : []
  })
  depends_on = [google_pubsub_subscription_iam_policy.queue]
}
