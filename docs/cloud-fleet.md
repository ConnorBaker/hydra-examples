# Grouped fleets on Azure and Google Cloud

**Development checkpoint, not deployment approval.** Start with [offline tests](testing.md) and the [support policy](support.md). Do not apply a fleet plan over another profile, the two-host demo or an existing installation. Use the locked revision everywhere. Mock providers verify plans, **not** quotas, real identities, failover or service availability.

| AWS reference | Azure | Google Cloud | What stays the same |
|---|---|---|---|
| [NixOS HA](../examples/nixos-ha/README.md) | [Azure VMs](../examples/azure/fleet/nixos-ha.tfvars.json) | [Compute Engine](../examples/gcp/fleet/nixos-ha.tfvars.json) | 3 controllers, 4 evaluator listeners, 2 workers, 3 Patroni/etcd VMs in three zones. No managed DB or queue. |
| [Managed EC2](../examples/managed-ec2/README.md) | [VMs + Flexible Server](../examples/azure/fleet/managed.tfvars.json) | [VMs + Cloud SQL](../examples/gcp/fleet/managed.tfvars.json) | Nine application VMs across two zones, redundant PostgreSQL, two operator-supplied capacity supervisors, a warm floor and gated queue delivery. |
| [EKS](../examples/eks-fleet/README.md) | [AKS](../examples/azure/fleet/kubernetes.tfvars.json) | [GKE Standard](../examples/gcp/fleet/kubernetes.tfvars.json) | Two service pools, CPU scaling, two regular and two Spot builder slots, native node autoscaling from zero, no VM queue. |

The [shared layout](../examples/azure/fleet/layout.tf) is also loaded by Google through a relative symlink. Check out the whole Git tree, not a copy of a cloud directory. The provider roots deliberately require existing private connectivity, DNS, outbound routing, organization policy and a trusted administrator; they do not create a general-purpose landing zone. Do not give arbitrary tenants access to the builders. Applications on the worker and its local cache endpoint share a trust boundary.

## Before planning

Use **one** `examples/azure/fleet` or `examples/gcp/fleet` root with **one** sample above. Replace all placeholder IDs, public keys and DNS names in a copy **outside Git**. Keep a dedicated encrypted, locked backend, verified account, independent records/backups and private operator directory per installation. Never commit a plan, state, cloud login or credential. Provider credentials, storage keys and application passwords do not belong in `site`.

| Prepare | Azure | Google Cloud |
|---|---|---|
| Private VM network and sealed x86-64 NixOS image | [Compute and networking](../examples/azure/fleet/vm.md) | [Compute and networking](../examples/gcp/fleet/vm.md) |
| Private managed writer and temporary bootstrap role | [Flexible Server](../examples/azure/fleet/db.md) | [Cloud SQL](../examples/gcp/fleet/db.md) |
| Managed cluster, workload identity, private registry, metrics | [AKS & ACR](../examples/azure/fleet/kube.md) | [GKE & Artifact Registry](../examples/gcp/fleet/kube.md) |
| Private, signed artifact cache | [Blob Storage](../examples/azure/fleet/store.md) | [Cloud Storage](../examples/gcp/fleet/store.md) |
| Managed VM delivery only | [Service Bus](../examples/azure/fleet/queue.md) | [Pub/Sub](../examples/gcp/fleet/queue.md) |

Reserve a dedicated private `/24` and a separate trusted client range. For VMs reserve `.10` for private HTTPS, `.30–32` for databases, `.40–43` for controllers, `.50–57` for evaluators and `.60–91` for workers. Use `admin_cidr` for the single authorized administrator, `receiver_ipv4` for an independent recovery VM and `supervisors` for the two managed VM operator addresses. The latter require key-pinned SSH and provider rights, not DB administration. `counts` can select 2–4 controllers, 2/4/6/8 listeners and 2–32 workers at creation; keep at least one controller per zone. Pin `shared_evaluation` and the whole roster before admission. Do not change it on a populated system.

Use OpenTofu ≥1.11. For Azure managed VM/AKS, arrange the ephemeral DBA input described in the database guide. In a separate approved, fresh root with the reviewed backend, use private absolute paths `vars` (JSON sample copy) and `record` (new private directory). Check which provider principal, plan, resource names, project/subscription, zones, costs, network rules and retention settings will be used. Never enroll a replacement or destroy/recreate a disk just to satisfy a plan.

```bash
set -euo pipefail
umask 077
test -d "${record:?}"
tofu init
tofu validate
tofu plan -var-file="${vars:?}" -out="$record/fleet.tfplan"
```

Require **both** `site.ingress` and `site.delivery` false at creation. Only after separate review and approval of that exact plan:

```bash
set -euo pipefail
umask 077
tofu apply "$record/fleet.tfplan"
tofu output -json deployment > "$record/deployment.json"
jq -e '.ingress == false and .cache.writer != .cache.reader' "$record/deployment.json"
```

Independently check actual IDs, network policies, storage grants, private endpoints, server identities and the approved release. A matching name or successful apply is not an admission receipt. Stop and investigate any uncertainty instead of repeating a write. Nothing cleans up automatically; HA disks, managed databases, endpoints, queue capacity, retained versions and backups may continue to incur charges.

## Prepare the signed cache

Use a **new** private container or bucket. Seed exactly `cache/nix-cache-info` once as in the storage guide. Revoke provisioning access, keep the reader separate and test actual permissions. The object store must support list and read for both identities, writes only for publishers. Verify the private endpoint, token renewal, concurrent publication, interrupted large transfers and independent cold readback before relying on it.

Use Hydra’s HTTP binary-cache policy via a loopback-only rclone process on each trusted publisher or receiver. This is **not** a public S3 service or a FUSE filesystem. Rclone's `serve s3` mode is experimental. No gateway should bind a non-loopback address. Signing belongs to Hydra, not the gateway; a read-only switch is not a substitute for cloud IAM. Never run an untrusted or network-capable build in the gateway's network namespace. A completed build alone does not establish that bytes can be retrieved after publisher loss.

Use [VM cold recovery](cloud-recovery.md) for the two VM profiles. Only after checking both lanes should you enable [private HTTPS](cloud-ingress.md).

## Release gates

Infrastructure alone does not install Hydra. Keep ingress and delivery closed until the grouped installation, capacity, two-lane canary, replay, release, independent signed recovery and service-loss checks have passed. For managed VMs the [queue consumer](cloud-delivery.md) uses the same durable receipt rule as Lambda. The source is enabled only after a separate review of `ingress`, `delivery`, the exact installed `history` and a separate `sender`. No automation can deduce approval from those values. Never rely on an empty queue as evidence of settlement.
