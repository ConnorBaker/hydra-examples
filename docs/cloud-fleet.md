# Grouped fleets on Azure and Google Cloud

**Custom project?** The commands below use the stock sample. Follow the [site handoff](consumer.md#site-handoff) instead where indicated. Use the site’s `vm` or `kubernetes` app, explicit caller root, project-specific controller and delivery packages, capacity module and cold reader. Never combine stock and site bundles.

**Development checkpoint, not deployment approval.** Start with [offline tests](testing.md) and the [support policy](support.md). Do not apply a fleet plan over another profile or an existing installation. Use the locked revision everywhere. Mock providers verify plans, **not** quotas, real identities, failover or service availability.

| AWS reference | Azure | Google Cloud | What stays the same |
|---|---|---|---|
| [NixOS HA](../examples/nixos-ha/README.md) | [Azure VMs](../examples/azure/fleet/nixos-ha.tfvars.json) | [Compute Engine](../examples/gcp/fleet/nixos-ha.tfvars.json) | 3 controllers, 4 evaluator listeners, 2 workers, 3 Patroni/etcd VMs in three zones. No managed DB or queue. |
| [Managed EC2](../examples/managed-ec2/README.md) | [VMs + Flexible Server](../examples/azure/fleet/managed.tfvars.json) | [VMs + Cloud SQL](../examples/gcp/fleet/managed.tfvars.json) | Nine application VMs across two zones, redundant PostgreSQL, two operator-supplied capacity supervisors, a warm floor and gated queue delivery. |
| [EKS](../examples/eks-fleet/README.md) | [AKS](../examples/azure/fleet/kubernetes.tfvars.json) | [GKE Standard](../examples/gcp/fleet/kubernetes.tfvars.json) | Sample: two service pools, CPU scaling, two regular and two Spot builder slots, native node autoscaling from zero, no VM queue. |

The [shared layout](../examples/azure/fleet/layout.tf) is also loaded by Google through a relative symlink. Check out the whole Git tree, not a copy of a cloud directory. For a fresh fleet either supply private networking or first use the separate [Azure VNet](../examples/azure/network/README.md) or [Google VPC](../examples/gcp/network/README.md) root. Both can publish the verified internal gateway address later, without public DNS. They do not set up connectivity to your operator environment, a managed-job environment, peering or an outbound firewall. Independently verify those before provisioning the fleet. Do not give arbitrary tenants access to the builders. Applications on the worker and its local cache endpoint share a trust boundary.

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

Use a **new** private container or bucket. Seed exactly `cache/nix-cache-info` once as in the storage guide. Revoke provisioning access, keep publisher and reader identities separate, and test effective permissions. Both need GET; only the publisher needs create. Require independent backups and version retention. This is a fresh-install transport, **not** a migration of existing objects, grants or receipts.

Hydra uses the Nix HTTP binary cache on `127.0.0.1:18082` only. The [transport](../modules/hydra/native_cache.py) talks directly to [Azure Blob](https://learn.microsoft.com/rest/api/storageservices/put-blob) or [Google Cloud Storage](https://docs.cloud.google.com/storage/docs/xml-api/put-object) over HTTPS. No S3 emulator, FUSE mount or static cloud credentials. The portable upstream controller still contains an unused rclone binary and checks it as part of its versioned capability probe. Do not expose the loopback endpoint, attach untrusted Pods or run network-capable untrusted builds beside it. On GKE the Pod shares its metadata identity. Protect workers and block all node-identity fallback.

Only this release's xz profile is supported (5,000 MiB per compressed NAR, 1 MiB per metadata object). The adapter streams fixed-length objects and confines narinfo URLs to this cache. A create conflict requires a complete byte-digest match: never overwrite a different live object. On disagreement stop and investigate the original publication; do not delete/retry or rotate keys in place. The gateway does **not** sign, establish provenance or replace independent cold recovery. Require private routing, identity and token renewal checks, concurrent publication, interrupted large transfers and verified recovery after publisher loss on the actual provider before relying on it.

Use [VM cold recovery](cloud-recovery.md) for the two VM profiles. Only after checking both lanes should you enable [private HTTPS](cloud-ingress.md).

## Install grouped VMs

Use the `nixos-ha` or `managed` NixOS sample. Before provisioning, build the boot image on a trusted x86_64 Linux builder from a **clean** checkout. Supply only `cloud` (`azure` or `gcp`) and `pubfile` (one Ed25519 **public** key, also used for `site.ssh_public_key`):

```bash
set -euo pipefail
export HYDRA_CLOUD=${cloud:?} HYDRA_PUBLIC_KEY=$(cat "${pubfile:?}")
nix build --no-write-lock-file --out-link "$record/boot" --impure --expr '
  (builtins.getFlake ("git+file://" + toString ./.)).lib.mkCloudImage {
    provider = builtins.getEnv "HYDRA_CLOUD";
    ssh_public_key = builtins.getEnv "HYDRA_PUBLIC_KEY";
  }'
```

Record the build and check the artifact hash. For Azure [upload the fixed-size VHD](https://learn.microsoft.com/azure/virtual-machines/linux/create-upload-generic) and register a generalized Gen2 Linux **managed image** in the target subscription and region. For Google [import the raw archive](https://cloud.google.com/compute/docs/import/import-existing-image) containing `disk.raw` into the target project. Use the pinned name, not an image family. Boot and check a disposable copy first. Verify DHCP on the single private NIC, disk growth, fresh SSH host keys, authorized root access and no previous Hydra or PostgreSQL state. Don't substitute a stock provider OS.

After the closed apply and cache preparation, [pin actual instance, disk and image identities](cloud-identities.md). From the checkout root with the matching authenticated `az` or `gcloud` on `PATH`, use the original `$record` and the exact `profile`, e.g. `azure/nixos-ha`, `azure/managed`, `gcp/nixos-ha` or `gcp/managed`. **Do not** use the AWS example files or SSM transport. Set `file` to the verified Azure `pinned.json` or Google `deployment.json`.

```bash
set -euo pipefail
umask 077
state="$record/operator"
mkdir -m 700 "$state"
nix run .#deploy-ec2 -- "$profile" inventory "$file" > "$record/inventory.json"
fleet() { nix run .#deploy-ec2 -- "$profile" fleet "$file" "$state" "$@"; }
```

Review the inventory. Use one operator, no concurrent edits, mode 0700 directories and 0600 files. Each numbered step is a checkpoint, not a batch script.

1. Run `fleet credentials` **once**. Back up the inputs, signing keys and HA PKI securely off-host. Place the matching **protected, unencrypted** Ed25519 private key in `identity` (no SSH agent or prompts), independently verified `PRIVATE_IP ssh-ed25519 BASE64` pins for exactly the application hosts in `known_hosts`, and the approved lowercase Azure subscription UUID or Google project ID in `expected-account` (no newline), all under `$state`. HA uses separate `database/identity` and `database/known_hosts` for its three members, same authorized client key but distinct host keys.
2. For HA only run `fleet install databases` **once**. The installer checks all three running VMs, pinned SSH connections and unused OS disks before importing any closure. It rechecks the voters after transfer, sends credentials only after all three imports verify, then switches concurrently for etcd quorum. Preserve `databases-started.json`: it records intent, not success. On interruption, stop and reconcile all three hosts; never retry a partial install. For either profile run `fleet install NAME` once per application host in the inventory. Check the generation, IP, firewall, service and disk on each. Do not use an additional data volume. The [host installer](../modules/ec2/ec2_boot.py) uses the persistent OS disk.
3. For HA perform the [Patroni writer checks](ec2.md#grouped-patroni-routing) with private-IP SSH instead of SSM. For managed VMs follow the provider DBA guide above, putting the verified CA in `$state/inputs/ca.pem` and temporary `hydra_admin` password in `$state/admin-password` without a newline. In another shell repeat only the variables and function definition, run `fleet forward control1` in the foreground, and verify the TLS writer through `127.0.0.1:15432` with its **logical** name. Finish the HA temporary-login check now. Keep the verified forward for the installation.
4. With the DBA present run `fleet bootstrap` once, then revoke temporary access and remove the admin password **even on failure**. After confirmed success perform `fleet prepare`, `fleet finalize` and `fleet grants` individually. Verify the [observer grants](ec2.md#observer-provisioning), including the owners' ability to call `pg_control_system()` on this provider. Follow the [same interruption rules](ec2.md#action-order-and-retry-rules); never initialize a replacement under an old name.
5. Run `fleet checkpoint`, `fleet verify` and `fleet verify-settled` separately and archive the verified unused installation. Run `fleet first-start`, then `fleet activate`. Once advertised, save `fleet admissions` and compare every invocation and route to the original worker. For `managed` only, perform `fleet track` once before dispatch. Complete [both canaries and independent cold recovery](cloud-recovery.md), including the release audit.
6. Managed only: close the bootstrap forward. On two trusted machines in independent failure domains at the `site.supervisors` addresses, prepare the same release and direct pinned root SSH to the application VMs. Each needs a noninteractive `az` or `gcloud` on `PATH`, authenticated by its attached identity, with [fleet read access](cloud-identities.md) and power rights **only** to start/deallocate Azure workers or start/stop GCE workers. No AWS role, SSM or competing power automation.

   With work settled and all routes healthy, run `fleet replica DESTINATION` on the installer once per supervisor (distinct nonexistent paths). Transfer each [private seed](ec2.md#starting-replicas) confidentially, never DBA or signing keys. For the wrapper, also transfer the verified `$file` (**not** the seed's `inventory.json`), set the same `profile`, point `state` at the local seed and define `fleet` as above. Check `fleet capacity` individually, then supervise `fleet watch` on both. Verify elected takeover and cold workers rejoining with fresh boot and invocation IDs. [Reconcile uncertain effects](ec2.md#decisions-and-recovery); standby is not permission to replay a write.

## Install AKS or GKE

Use the same [Helm 4 release and recovery rules](../examples/eks-fleet/README.md#helm-release-ownership) as EKS. Use the `kubernetes` sample and read [pool sizing, listener growth and maintenance](cloud-scaling.md) before planning. Use a private supported cluster (Kubernetes 1.33+ with native sidecars), working metrics and enforced network policies. Use only trusted builds: the sandboxed Nix worker itself is a **privileged Pod**. Require network and admission policies on **every** pool before bootstrap. Block access to the AKS node identity; on GKE use the restricted Pod metadata service. Preserve required DNS, API, PostgreSQL, staging and storage routes. The namespace's ingress policies do not enforce outbound restrictions. Do not mistake GKE Pod identity for per-container isolation.

Use a clean x86_64 Linux builder and the provider's registry guide above. Build **these three archives**, not `eks-fleet-image`. Verify the three distinct published digests by role before installation: portable controller, sandboxed worker and site storage adapter. Only the adapter runs the cache sidecar.

```bash
set -euo pipefail
umask 077
control_image=$(nix build --no-link --print-out-paths .#cloud-fleet-image)
worker_image=$(nix build --no-link --print-out-paths .#eks-fleet-worker-image)
cache_image=$(nix build --no-link --print-out-paths .#cloud-cache-image)
cache_source="docker-archive:$cache_image"
control_source="docker-archive:$control_image"
worker_source="oci-archive:$worker_image"
```

Publish all three, verify each digest and the private API endpoint. The portable controller provides Pod-local Nix and input staging. Pin the image provenance; a capability probe is not authentication. Use the matching checkout and initialized backend; the command reads the current `deployment` output in `examples/$cloud/fleet`. Select `cloud=azure` or `cloud=gcp`, an authenticated `context` and the protected registry `record` containing all three digests. From the checkout root:

```bash
set -euo pipefail
umask 077
state="$record/installer"
mkdir -m 700 "$state"
repo=$(jq -er '.repository' "$record/deployment.json")
control="$repo@$(cat "$record/control.digest")"
worker="$repo@$(cat "$record/worker.digest")"
cache="$repo@$(cat "$record/cache.digest")"
cluster_op=(nix run .#deploy-eks-fleet -- --cloud "$cloud" --context "$context" --state-dir "$state")
```

1. Confirm an unused namespace name `hydra-fleet` and an empty installation. Follow the provider DBA guide. Place the verified PEM bundle in `$state/ca.pem` and a one-time `hydra_admin` password (64 lowercase hex characters, mode 0600, no newline) in `$state/admin-password`. Run `"${cluster_op[@]}" db-bootstrap --image "$control"` once. It waits up to 60 seconds for the new namespace’s default ServiceAccount before the first Pod. A timeout leaves the bootstrap intent, not permission to retry. Revoke that login and remove the temporary file even on failure. Check the Pod, Secret cleanup and seven databases. Keep both `database.started` and `database.complete`: they bind the namespace UID returned by creation, cluster, endpoint and writer. All commands except status and fresh bootstrap require both. A missing or mismatched receipt, replaced namespace, or ambiguous response requires independent reconciliation, not rerunning bootstrap. Keep namespace administration fenced throughout; a UID read is not a lock.
2. Generate a fresh protected Nix signing key, back up the operator directory independently and run the installer. For listener growth add the required external staging arguments from the scaling guide to the install command. Do not change the roster or secrets of a running installation.

```bash
set -euo pipefail
umask 077
(set -C; nix key generate-secret --key-name "${cloud}-artifacts-1" > "$state/signing-key")
# Pause here to verify and securely back up the inputs before installation.
```

```bash
"${cluster_op[@]}" install --image "$control" --worker-image "$worker" --cache-image "$cache" --signing-key "$state/signing-key"
```

3. Check that each evaluator passes both the gRPC and local Nix daemon readiness probes. A broken daemon withdraws readiness without killing an active producer; investigate before replacement. Verify the [staged receipts](../examples/eks-fleet/README.md#staged-bootstrap), original namespace UID, immutable Secrets, worker UIDs, HPA metrics (elastic profiles), listener placement and service readiness (`"${cluster_op[@]}" status`). Preserve the exact installer directory after each step. On failure follow the [receipt rules](../examples/eks-fleet/README.md#receipts-and-worker-checkpoints). No automatic recovery of a failed setup writer.
4. Provision and pin the [restricted database reader](cloud-reader.md) in addition to the provider cache reader. Verify all configured pools before **new work**. Capture the trigger IDs from stderr and the results from stdout privately. Run `"${cluster_op[@]}" smoke --image "$control" --cache-image "$cache" --signing-key "$state/signing-key"` once. Require the two exact replays and cold confirmations on distinct managed requests, followed by the [settlement audit](../examples/eks-fleet/README.md#verify-settlement). Never repeat a burst to repair a lost reply. For readback use `recover-cache` with the original lane, trigger, public key, `--image "$control"` and `--cache-image "$cache"`. Keep the same operator prefix for [read-only assignment inspection](../examples/eks-fleet/README.md#inspect-an-assignment); never use a missing Pod as sole evidence of physical termination.
5. Verify placement and release through controlled node loss, service failover and scale-down before [opening private TLS](cloud-ingress.md#aks-or-gke). Leave `site.ingress` false on Kubernetes: the reviewed overlay owns this LB, not the VM root. Use no AWS add-ons, RDS bootstrap, S3 credentials or Route 53 commands.

## Release gates

Infrastructure alone does not install Hydra. Keep ingress and delivery closed until the grouped installation, capacity, two-lane canary, replay, release, independent signed recovery and service-loss checks have passed. For managed VMs the [queue consumer](cloud-delivery.md) uses the same durable receipt rule as Lambda. The source is enabled only after a separate review of `ingress`, `delivery`, the exact installed `history` and a separate `sender`. No automation can deduce approval from those values. Never rely on an empty queue as evidence of settlement.
