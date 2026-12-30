mock_provider "azurerm" {
  mock_data "azurerm_container_app_environment" {
    defaults = {
      id                             = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/jobs/providers/Microsoft.App/managedEnvironments/isolated"
      location                       = "eastus2"
      internal_load_balancer_enabled = true
      public_network_access          = "Disabled"
      infrastructure_subnet_id       = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/network/providers/Microsoft.Network/virtualNetworks/lab/subnets/client"
    }
  }
  mock_data "azurerm_subnet" {
    defaults = {
      id                        = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/network/providers/Microsoft.Network/virtualNetworks/lab/subnets/client"
      address_prefixes          = ["10.63.2.0/24"]
      network_security_group_id = "client-nsg"
      route_table_id            = "client-egress"
    }
  }
  mock_data "azurerm_user_assigned_identity" {
    defaults = {
      id        = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/hydravmdemo42/providers/Microsoft.ManagedIdentity/userAssignedIdentities/hydravmdemo42-receiver"
      client_id = "77777777-7777-7777-7777-777777777777"
    }
  }
}
variables {
  deployment = {
    provider = "azure", account = "00000000-0000-0000-0000-000000000000", profile = "managed", region = "eastus2"
    ingress  = true, hostname = "fleet.example.invalid", client_cidr = "10.63.2.0/24", gateway_ip = "10.63.3.10"
    nodes    = { control1 = { resource = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/hydravmdemo42/providers/Microsoft.Compute/virtualMachines/hydravmdemo42-control1" } }
  }
  delivery = {
    provider = "azure", hostname = "fleet.example.invalid", history = format("%064d", 7)
    source   = "hydravmdemo42-delivery", receiver = "77777777-7777-7777-7777-777777777777", endpoint = "sb-hydravmdemo42-delivery.servicebus.windows.net"
  }
  execution    = { group = "jobs", environment = "isolated", registry = "fixture.azurecr.io" }
  image        = "fixture.azurecr.io/hydra/delivery@sha256:${format("%064d", 8)}"
  wire_history = format("%064d", 7)
}
run "manual" {
  command = plan
  assert {
    condition = (length(azurerm_container_app_job.delivery.schedule_trigger_config) == 0 &&
      one(azurerm_container_app_job.delivery.manual_trigger_config).parallelism == 1 && one(azurerm_container_app_job.delivery.manual_trigger_config).replica_completion_count == 1 &&
    azurerm_container_app_job.delivery.replica_retry_limit == 0 && azurerm_container_app_job.delivery.replica_timeout_in_seconds == 120)
    error_message = "Start manual, one replica for at most 120s, no retries."
  }
  assert {
    condition = (azurerm_container_app_job.delivery.container_app_environment_id == data.azurerm_container_app_environment.private.id &&
      data.azurerm_subnet.client.name == "client" && data.azurerm_user_assigned_identity.receiver.name == "hydravmdemo42-receiver" &&
      one(azurerm_container_app_job.delivery.registry).server == "fixture.azurecr.io" &&
      one(azurerm_container_app_job.delivery.registry).identity == "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/jobs/providers/Microsoft.ManagedIdentity/userAssignedIdentities/hydravmdemo42-pull" &&
      one(azurerm_container_app_job.delivery.identity).type == "UserAssigned" &&
    toset(one(azurerm_container_app_job.delivery.identity).identity_ids) == toset([data.azurerm_user_assigned_identity.receiver.id, one(azurerm_container_app_job.delivery.registry).identity]))
    error_message = "Use only the queue receiver and the independent pull identity in the private environment."
  }
  assert {
    condition = (length(azurerm_container_app_job.delivery.secret) == 0 && one([for c in one(azurerm_container_app_job.delivery.template).container :
      c.image == var.image && try(length(c.command), 0) == 0 && try(length(c.args), 0) == 0 &&
      one(c.env).name == "DELIVERY_JSON" && one(c.env).value == jsonencode(var.delivery)
    ]))
    error_message = "Run the pinned entrypoint with the original JSON, no credentials or overrides."
  }
}
run "scheduled_private_ca" {
  command = plan
  variables {
    schedule_after_canary = true
    gateway_ca_secret_id  = "https://demo.vault.azure.net/secrets/roots/0123456789abcdef0123456789abcdef"
    delivery = {
      provider = "azure", hostname = "fleet.example.invalid", history = format("%064d", 7)
      source   = "hydravmdemo42-delivery", receiver = "77777777-7777-7777-7777-777777777777", endpoint = "sb-hydravmdemo42-delivery.z1.servicebus.azure.net"
    }
  }
  assert {
    condition = (length(azurerm_container_app_job.delivery.manual_trigger_config) == 0 && one([for s in azurerm_container_app_job.delivery.schedule_trigger_config :
      s.cron_expression == "*/5 * * * *" && s.parallelism == 1 && s.replica_completion_count == 1
      ]) && one(azurerm_container_app_job.delivery.secret).key_vault_secret_id == var.gateway_ca_secret_id &&
      endswith(one(azurerm_container_app_job.delivery.secret).identity, "/hydravmdemo42-ca") && length(one(azurerm_container_app_job.delivery.identity).identity_ids) == 3 &&
    { for e in one(one(azurerm_container_app_job.delivery.template).container).env : e.name => e.name == "DELIVERY_JSON" ? e.value : e.secret_name } == { DELIVERY_JSON = jsonencode(var.delivery), GATEWAY_CA_PEM = "gateway-ca" })
    error_message = "Schedule only by opt-in, preserving partitioned DNS and versioned CA reference."
  }
}
run "closed_gateway" {
  command = plan
  variables {
    deployment = {
      provider = "azure", account = "00000000-0000-0000-0000-000000000000", profile = "managed", region = "eastus2"
      ingress  = false, hostname = "fleet.example.invalid", client_cidr = "10.63.2.0/24", gateway_ip = "10.63.3.10"
      nodes    = { control1 = { resource = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/hydravmdemo42/providers/Microsoft.Compute/virtualMachines/hydravmdemo42-control1" } }
    }
  }
  expect_failures = [var.deployment]
}
run "other_namespace" {
  command = plan
  variables {
    delivery = {
      provider = "azure", hostname = "fleet.example.invalid", history = format("%064d", 7)
      source   = "hydravmdemo42-delivery", receiver = "77777777-7777-7777-7777-777777777777", endpoint = "sb-othersite-delivery.servicebus.windows.net"
    }
  }
  expect_failures = [var.delivery]
}
run "wrong_provider" {
  command = plan
  variables {
    delivery = {
      provider = "gcp", hostname = "fleet.example.invalid", history = format("%064d", 7)
      source   = "hydravmdemo42-delivery", receiver = "77777777-7777-7777-7777-777777777777", endpoint = "sb-hydravmdemo42-delivery.servicebus.windows.net"
    }
  }
  expect_failures = [var.delivery]
}
run "extra_field" {
  command = plan
  variables {
    delivery = {
      provider = "azure", hostname = "fleet.example.invalid", history = format("%064d", 7), token = "forbidden"
      source   = "hydravmdemo42-delivery", receiver = "77777777-7777-7777-7777-777777777777", endpoint = "sb-hydravmdemo42-delivery.servicebus.windows.net"
    }
  }
  expect_failures = [var.delivery]
}
run "foreign_history" {
  command = plan
  variables { wire_history = format("%064d", 9) }
  expect_failures = [var.delivery]
}
run "replaced_receiver" {
  command = plan
  override_data {
    target = data.azurerm_user_assigned_identity.receiver
    values = { client_id = "66666666-6666-6666-6666-666666666666" }
  }
  expect_failures = [data.azurerm_user_assigned_identity.receiver]
}
run "external_environment" {
  command = plan
  override_data {
    target = data.azurerm_container_app_environment.private
    values = { location = "eastus2", internal_load_balancer_enabled = false, public_network_access = "Enabled", infrastructure_subnet_id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/network/providers/Microsoft.Network/virtualNetworks/lab/subnets/client" }
  }
  expect_failures = [data.azurerm_container_app_environment.private]
}
run "other_subnet_range" {
  command = plan
  override_data {
    target = data.azurerm_subnet.client
    values = {
      id               = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/network/providers/Microsoft.Network/virtualNetworks/lab/subnets/client"
      address_prefixes = ["10.63.2.0/25"], network_security_group_id = "client-nsg", route_table_id = "client-egress"
    }
  }
  expect_failures = [data.azurerm_subnet.client]
}
run "mutable_image" {
  command = plan
  variables { image = "fixture.azurecr.io/hydra/delivery:latest" }
  expect_failures = [var.image]
}
run "short_digest" {
  command = plan
  variables { image = "fixture.azurecr.io/hydra/delivery@sha256:abcd" }
  expect_failures = [var.image]
}
run "other_registry" {
  command = plan
  variables { image = "foreign.azurecr.io/hydra/delivery@sha256:${format("%064d", 8)}" }
  expect_failures = [var.image]
}
run "floating_ca" {
  command = plan
  variables { gateway_ca_secret_id = "https://demo.vault.azure.net/secrets/roots" }
  expect_failures = [var.gateway_ca_secret_id]
}
