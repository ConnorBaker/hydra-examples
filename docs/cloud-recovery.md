# Cold recovery on Azure Linux VMs and Google Compute Engine

For a new grouped `nixos-ha` or `managed` VM fleet, **keep ingress fenced** through this drill. This verifies both original signed outputs, not infrastructure failover. No deployment is authorized or claimed. Use the same reviewed Git commit and public [Hydra lock](../flake.lock) throughout.

## Before installation

Provision a separate trusted x86_64 Linux VM in an independent private operator subnet in the same subscription/project. Reserve its primary private IP as `receiver_ipv4` before planning. Use fresh encrypted disks, a fresh local Nix store/database, Nix flakes and `jq`. No fleet host (including a database), shared storage, worker snapshot, installer state, signing key, concurrent users, builds or GC. Independently verify the host key, disk, account, region/zone, IP, immutable VM ID and effective identity grants. Budget for the VM, storage, reads and network.

- Azure: attach only the `cache.reader` managed identity, with [Storage Blob Data Reader](https://learn.microsoft.com/en-us/azure/storage/blobs/assign-azure-role-data-access) on the cache container. Set `RECEIVER_ID` to the lowercase [IMDS `vmId`](https://learn.microsoft.com/en-us/azure/virtual-machines/instance-metadata-service) UUID, not the ARM path.
- GCE: attach only the `cache.reader` service account with [Storage Object Viewer](https://docs.cloud.google.com/storage/docs/access-control/iam-roles) on the cache bucket and a storage read scope. Use the decimal [instance ID](https://docs.cloud.google.com/compute/docs/metadata/predefined-metadata-keys), not the instance name or project number, for `RECEIVER_ID`.
- Permit HTTPS to that native storage service. Check inherited permissions too: no write/delete, key retrieval, impersonation or publisher access. Require a direct link-local metadata route. The [receiver](../examples/ec2-receiver/recover.py) checks VM ID, subscription/project and primary IP, not effective permissions.
- Authorize private TCP 5432 only from this `/32` to the writer. On HA verify each Patroni member's `hostssl` rule for `hydra_receiver`, and independently pin the logical writer name to the current primary's private IP on the receiver. For managed PostgreSQL verify private DNS, server certificate name and CA for the installed writer; never weaken `verify-full` for a missing hostname. Stop on promotion or route uncertainty. Use the [restricted login and five database grants](../examples/ec2-receiver/README.md#restricted-database-login), not a controller password or bootstrap administrator. Apply the grants after the canary.

## Provisioner: preserve and export

Use the original [VM operator function](cloud-fleet.md#install-grouped-vms), including `vm_op`, and verified forward. Keep `file` set to the **original** `$record/pinned.json` on Azure or `$record/deployment.json` on Google. Keep `state` at `$record/operator` and set `private=$record` for the pair export (absolute paths).

1. Before dispatch check the saved `fleet admissions` output off-host. Verify every admitted invocation independently. Only on `managed`, run `fleet track` **once** with all hosts up; never repeat tracking.
2. Run `fleet canary`, then `fleet verify-settled`. These are forced triggers (`force: true`) on the installed project and lanes `a`, `b` in that order; the [operator](../modules/ec2/distributed.py) records the intent before submission. On interruption follow the [original-intent and read-only lookup checks](ec2.md#registration-and-canary); never infer freshness from an incomplete backup. Compare `wireHistory` in `canary-complete.json` with admissions.
3. With writers and supervisors quiescent, snapshot `$file` and all of `$state` together to encrypted off-host storage. Verify the backup against the original credentials, trust, inventory, receipts, progress and all four `canary*.json` files. Repeat after export because `fleet canary` advances the checkpoint. Retain consistent PostgreSQL backups and WAL/PITR coverage for all databases, HA quorum state where applicable, and versioned cache objects. Restore only the original matching installation, login and credentials; never repeat setup or manufacture a new nonce to repair missing evidence.

Follow [export the exact pair](../examples/ec2-receiver/README.md#export-the-exact-pair-on-the-provisioner) through hash verification. It requires all four canary files, checks the original handles and replays those same triggers against every controller. For stock, evaluate at the Recipes Git root (`lib.mkCloudReceiver`). For a [custom site](consumer.md#site-handoff) evaluate at the locked **consumer Git root** and replace the expression’s entire `receiver = …;` line with `receiver = recipes.lib.mkReceiver;` (`recipes` then denotes the consumer). Compare the resulting `profiles.json` top-level `workload` to the retained `lib.identity.workload` (absent for stock).

In addition to those five files, send the original **public** `$record/deployment.json` output (even on Azure) separately for the reader and authenticate its hash too. Never send state, plan, variables or credentials. Compare `provider`, `account`, `writer`, `receiver_ipv4` and the entire `cache` in `profiles.json` against that deployment and independent records. Check the instance ID, artifact public key and both selectors (`http://127.0.0.1:18082/cache`).

## Receiver: one cold run

Use clean administrative sessions in the trusted Recipes checkout (stock) or original locked consumer checkout (custom), with no ambient credential files, proxy, provider environment or fleet substituter. Reserve loopback 18082 exclusively. Set `bundle` to the absolute path of the verified five-file directory in both sessions and `deployment` to the separate public export. **Before supplying any database credentials**, prepare both packages, record and verify their store paths and confirm the exact cache binding. In the first session run the read-only adapter in the foreground:

```bash
set -euo pipefail
cache=$(nix build --no-update-lock-file --no-link --print-out-paths .#cloud-cache)
reader=$(nix build --no-update-lock-file --no-link --print-out-paths .#cloud-recover)
printf '%s\n' "$cache" "$reader"
jq -es 'length == 2 and (map({provider,account,writer,receiver_ipv4,cache}) | .[0] == .[1])' \
  "${deployment:?}" "${bundle:?}/profiles.json"
"$cache/bin/cloud-cache" "$deployment"
```

Confirm the listener and reader identity. In the second session **as root**, set `reader` to the independently verified `cloud-recover` store path above. Supply only `ca.pem` and `pgpass` separately [as for EC2](../examples/ec2-receiver/README.md#recover-once-on-the-receiver) in a new root-owned `/run/hydra-fleet` (0700). Use the exact private writer, five `hydra_receiver` entries and root-owned regular files mode 0600. No credentials on the command line. Run the prepared issuer adapter without credential variables, not the EC2 launch commands:

```bash
set -euo pipefail
umask 077
evidence=$(mktemp "${bundle:?}/evidence.XXXXXXXX")
"${reader:?}/bin/cloud-recover" "$bundle" >"$evidence"
```

Require the [same evidence checks](../examples/ec2-receiver/README.md#evidence-checks) for **both** lanes: absent → wrong-key rejection → confirmed exact output → retained wrong-key rejection → unchanged skipped receipt. For custom jobs compare the retained tree NAR and the project-specific outputs, not the demo bytes. Stop the adapter. Close temporary writer access and verify denial. Archive evidence and independent identity checks privately off-host. Recheck `fleet verify-settled` on the provisioner before cutover. On failure preserve disks and logs, keep traffic fenced and reconcile; never reset a registry or delete outputs to retry. Revoke temporary access and retire resources only after approval.
