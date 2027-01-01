# Azure and Google Cloud fleets from your own OpenTofu root

**Unreleased candidate; do not deploy this checkout.** For a **fresh** `nixos-ha`, `managed` or `kubernetes` installation, use the [Azure](../recipes/azure/) or [Google](../recipes/gcp/) child module. These share the declarations of the [six samples](cloud-fleet.md) but inherit your provider, unlike the standalone roots. This provisions
infrastructure, not Hydra. The [support limits](support.md) and separate live
approvals still apply. Do not apply a module to a standalone root's state (or
the reverse): the caller adds `module.fleet.` to addresses. Keep one encrypted,
locked backend per installation, separate from network and job state.

## Consumer `main.tf`

Use OpenTofu ≥1.11. In this example `../recipes` is the **whole** verified Git
checkout at the same recipes commit as your Nix input. Preserve the relative symlinks in [recipes/](../recipes/) into `examples/`; both modules use the [same layout](../examples/azure/fleet/layout.tf). Both queues
read [queue-policy.json](../examples/managed-ec2/queue-policy.json) relative to
`path.module`, not the caller. Don't vendor just the fleet folder. A Git module
source may instead select the subdirectory of that same package, e.g.
`git::https://github.com/ConnorBaker/hydra-recipes.git//recipes/azure?ref=COMMIT`
(replace `COMMIT` with the full reviewed **recipes** commit, not Hydra's pin).
Verify the source independently; the consumer's `.terraform.lock.hcl` locks
providers, not module content.

Use this common section, **one** of the two sections below and your own approved
backend. Pass the complete public `site` object through; narrowing the type in
the caller can silently discard settings before the [shared schema and
validation](../examples/azure/fleet/layout.tf) see them. Review keys against the schema too: even the child’s `object` conversion can drop unknown keys. `-var-file` and `TF_VAR_*` address the root only.

```hcl
variable "site" {
  type     = any
  nullable = false
}

output "deployment" { value = module.fleet.deployment }
output "builder_budget" { value = module.fleet.builder_budget }
output "delivery" { value = module.fleet.delivery }
```

### Azure

```hcl
terraform {
  required_version = ">= 1.11.0"
  required_providers {
    azurerm = { source = "registry.terraform.io/hashicorp/azurerm", version = "4.81.0" }
  }
}
provider "azurerm" {
  features {
    virtual_machine { delete_os_disk_on_deletion = false }
  }
  subscription_id                 = var.site.subscription
  storage_use_azuread             = true
  resource_provider_registrations = "none"
}

variable "db_password" {
  type      = string
  sensitive = true
  ephemeral = true
  default   = null
}
variable "db_password_version" {
  type     = number
  default  = 1
  nullable = false
}
variable "partitioned_bus_zone_id" {
  type    = string
  default = null
}

module "fleet" {
  source                  = "../recipes/recipes/azure"
  site                    = var.site
  db_password             = var.db_password
  db_password_version     = var.db_password_version
  partitioned_bus_zone_id = var.partitioned_bus_zone_id
}
```

- `managed` and `kubernetes`: have a secret manager inject `TF_VAR_db_password`
  for `fleetdba` at **both plan and apply**, including saved-plan apply. Use
  24–128 visible ASCII characters, at least three classes (uppercase, lowercase,
  digits, symbols). Keep the caller ephemeral as well as sensitive; the child
  uses a [write-only argument](../examples/azure/fleet/db.tf). For authorized
  [Flexible Server rotation](../examples/azure/fleet/db.md) increment the
  nonsecret positive integer `db_password_version` and retain that version.
  For HA omit both inputs. Never put a password in `site`, tfvars, arguments,
  logs, Nix or outputs.
- `managed` only: supply `site.bus_dns_zone_id` even when delivery is disabled.
  For partitioned endpoints also supply **top-level** `partitioned_bus_zone_id`
  for `privatelink.servicebus.azure.net`. Verify both [linked zones and
  permissions](../examples/azure/fleet/queue.md) before use.

### Google Cloud

```hcl
terraform {
  required_version = ">= 1.11.0"
  required_providers {
    google = { source = "registry.terraform.io/hashicorp/google", version = "7.46.2" }
  }
}
provider "google" {
  project = var.site.project
  region  = var.site.region
}
module "fleet" {
  source = "../recipes/recipes/gcp"
  site   = var.site
}
```

`site` is the **only** input. `site.project` is the Google Cloud project ID, **not** the Hydra project. No DBA password passes through OpenTofu. Configure
[Cloud SQL](../examples/gcp/fleet/db.md) separately. On both clouds bootstrap
managed PostgreSQL with the temporary `hydra_admin` login, never the provider
principal or permanent DBA; revoke even on failure.

## Provider and operator identities

The `recipes/` children declare provider requirements but **inherit the caller’s configuration**. Supply the region, subscription or project and protections shown above. Retain the provider and module in the caller through retirement. Use the full provider address (`registry.terraform.io/hashicorp/...`) in both. Use the `recipes/` paths in module sources, not the independent `examples/` roots: those supply their own providers and are not intercepted by a caller’s mocks.

- [AzureRM](../examples/azure/fleet/provider.tf) (`registry.terraform.io/hashicorp/azurerm`
  4.81.0) sets `subscription_id` from `site.subscription` (lowercase UUID),
  enables Entra storage access and retains OS disks on VM deletion. Azure
  resource-provider auto-registration is off; pre-register required services.
  For [AzureRM OIDC](https://registry.terraform.io/providers/hashicorp/azurerm/4.81.0/docs/guides/service_principal_oidc),
  use a dedicated federated identity, approved `ARM_TENANT_ID`, `ARM_CLIENT_ID`,
  `ARM_USE_OIDC=true`, `ARM_USE_CLI=false` and the trusted runner's short-lived
  token flow. Exclude conflicting credentials. Independently verify actual
  tenant, principal and subscription. No storage keys; for Service Bus,
  deny `Microsoft.ServiceBus/namespaces/authorizationRules/listkeys/action`
  even on refresh and through inherited roles. Do not use Owner or Contributor.
- [Google](../examples/gcp/fleet/provider.tf) (`registry.terraform.io/hashicorp/google`
  7.46.2) sets `project` and `region` from `site.project` and `site.region`.
  Use the dedicated project **ID** (6–30 characters, lowercase letter first,
  then lowercase letters, digits or internal hyphens), not its number, display
  name or a CLI default. The subnet lookup uses these provider defaults. VM
  images must be `projects/PROJECT_ID/global/images/NAME`. Use [Application
  Default Credentials](https://cloud.google.com/docs/authentication/application-default-credentials),
  e.g. a dedicated attached provisioner service account on the private admin
  `/32`, without overriding credentials. Verify the effective principal and any
  impersonation, not just the active `gcloud` user. Require
  [project-enforced storage TLS](../examples/gcp/fleet/store.md)
  and review inherited IAM. The [Pub/Sub agent](../examples/gcp/fleet/queue.md)
  uses the project **number** looked up by the module, not the sender identity.

## Site and handoff

Use one private copy of the matching `*.tfvars.json` as `-var-file`. Replace
all placeholders. If using the separate [VNet](../examples/azure/network/README.md)
or [VPC](../examples/gcp/network/README.md) root, verify and export its closed
fleet variables first (`site` and, for Azure managed VMs, the extra DNS zone ID).
Keep network-only inputs there. Verify private routes, filtering, DNS and
effective grants independently before provisioning.

| Inside `site` | Settings |
| --- | --- |
| All | `name`, `profile`, `region`, ordered `zones`, `hostname`, `subnet_cidr`, `admin_cidr`, `client_cidr`. Pin `shared_evaluation` (default true) before installation. |
| Azure | `subscription`, `vnet_id`, `subnet_id`, `endpoint_subnet_id`, `blob_dns_zone_id`; `db_subnet_id` except HA; `admin_group_id` for AKS; `bus_dns_zone_id` for managed VMs. |
| Google | `project`, nondefault VPC name `network` and regional `subnetwork` name in that project. Require Private Google Access. |
| VMs | Pinned `image` in the subscription/project, `ssh_public_key` (public Ed25519), independent `receiver_ipv4`; two `supervisors` addresses for managed only. Optional `counts` (`control`, `evaluator`, `worker`; defaults 3, 4, 2), `shapes`, `warm_workers` (managed floor 1 by default; HA keeps all warm). |
| Kubernetes | No VM credentials. Optional `shapes`, `builder_pools` and `burst_capacity_type` or instead `custom_builder_pools`; `fixed_services`, `control_cpu_targets`, `listener_cpu_targets` per [scaling rules](cloud-scaling.md). |
| Gates | Start with `ingress` and `delivery` false; omit `history` and `sender`. `ingress` is VM-only. Delivery requires managed VMs, verified private ingress, `history` from independently verified installed `wireHistory` (64 lowercase hex digits) and a separate `sender` (Entra object ID or Google service account email). |

## Review the caller

For an isolated schema check, use a local pin and a trusted filesystem mirror
through `TF_CLI_CONFIG_FILE`. In a fresh disposable root with no credentials,
metadata or external connectivity, run `tofu -chdir="$root" init -backend=false -input=false`
then `tofu -chdir="$root" validate`. Backend disabling does not mock providers.
The [caller check](../tests/module-consumer.sh) uses root-level `mock_provider`
blocks with the public child paths; it cannot certify tenant access, provider
permissions, private connectivity or live service behavior.

Run the [planning and review procedure](cloud-fleet.md#before-planning) in the
**consumer root**. The [sample tests](testing.md) run in their own roots;
`tofu test` in a caller does not automatically run the child's tests.
From elsewhere, with `root` the absolute path to your initialized consumer,
`tofu -chdir="$root" output -json deployment` returns the unchanged public
object. `account` reflects input, **not** authenticated ownership. `builder_budget`
is Kubernetes-only; `delivery` exists only after activation (null outputs may
be absent from state). For the separate [managed job](cloud-delivery.md#managed-execution)
guide, read `deployment` and `delivery` from here instead of `../fleet`; verify
`wire_history` independently. The [site delivery package](cloud-delivery.md)
selects the Hydra project; neither cloud takes `hydra_project`. Compare the
[approved activation](lifecycle.md#offline-change-review) with the original
installation and exact route before changing either gate. Do not copy state.

Use the [site commands](consumer.md#site-handoff), not standalone operators:

- **VMs:** first [pin VM and disk identities](cloud-identities.md). Use the
  independently verified Azure `pinned.json` (includes disk GUIDs), not raw
  `deployment.json`; on Google use the verified `deployment.json`. Select
  `azure/nixos-ha`, `azure/managed`, `gcp/nixos-ha` or `gcp/managed`.
- **Clusters:** keep `main.tf` in the initialized caller directory. Pass
  `--context "$context" --cloud "$cloud" --root "$root" --state-dir "$state"`
  before the command (`cloud=azure` or `cloud=gcp`). The operator reads
  `deployment` from that backend, not the standalone example or a JSON file.
  Keep the private evidence directory separate from the OpenTofu root.

Preserve the original [VM and disk pins](cloud-identities.md) or [cluster,
namespace and workload evidence](cloud-fleet.md#install-aks-or-gke), including
owner, actor, image, UIDs, receipts and independent progress witnesses. Keep
cache writer, recovery reader and signing credentials separate. No output
proves admission, release or signed cold recovery. Keep access closed through
[those checks](cloud-fleet.md#release-gates); stop and reconcile uncertain
writes, never replay them to reconstruct evidence.
