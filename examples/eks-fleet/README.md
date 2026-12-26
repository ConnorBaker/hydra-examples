# EKS fleet

Use [the fresh profile](example.tfvars) for independent service autoscaling, cold On-Demand and Spot workers and native signed S3 publication. OpenTofu creates EKS, Multi-AZ RDS PostgreSQL 18, ECR, a private versioned cache, Pod Identity associations and separate service and builder node groups across two zones. No EBS PVCs. [Local K3s drills](../../docs/testing.md#kubernetes-services-and-execution) are not hosted EKS acceptance or a guarantee of uninterrupted service.

**Operator path:** [size services](#service-capacity) and [builders](#builder-pools-and-cost-ceilings) → [install](#provision-and-install) → [verify](#observe-a-burst-and-run-live-aws-drills). For existing groups use [restore](#reinstall-upgrade-and-restore), [assignment recovery](#choose-one-replan) or [teardown](#teardown). If replacing a v1 history, read the [handover procedure](../../docs/history-upgrade.md) **before** starting a new installation.

The table describes the [fresh example](example.tfvars). Without its settings the module retains the fixed service profile and paired routing. Choose service scaling (`control_cpu_targets`) and evaluation routing (`shared_evaluation`) independently before installation.

| Part | Deployment and ownership |
| --- | --- |
| State and journals | RDS PostgreSQL 18 Multi-AZ (`sslmode=verify-full` with AWS RDS CA bundle) hosting 7 databases isolated across 4 least-privilege roles (`hydra_control`, `hydra_worker` for `managed`-only privileged workers/scaler, `hydra_eval_a` for `journal_a`, `hydra_eval_b` for `journal_b`; `REVOKE ALL ON DATABASE ... FROM PUBLIC`). Zero EBS PVCs. |
| Gateway and ingress | Two to three non-root `gateway` Pods with zone spread (`PodDisruptionBudget`, `/api/v1/ready`, portfolio `managedWarmQueues`). When `hydra_hostname` and `certificate_arn` are set, OpenTofu provisions a private Route 53 hosted zone and `deploy-eks-fleet install` installs the checksum-pinned `aws-load-balancer-controller` Helm chart, creates the internal HTTPS ALB `Ingress`, and upserts the private Route 53 A alias record. |
| Coordination | Two to three active non-root `coordinator` Pods with zone spread (serializing safely through PostgreSQL; occasional transient contention retries in logs are expected) running `schedule-managed-warm-shared-group` (HiGHS over DNS), `advertise-managed-warm-group` (worker DNS route observation), and per-lane `hydra-evaluation-reconciler-postgres --poll-roster` (`trustDirectSuccess: true`; `managedSuccessorPolicy` enables `repair` and `autoSelect`, with `autoSettle: false`). |
| Placement & scaling | Two to three non-root HiGHS gRPC replicas behind `highs.hydra-fleet.svc.cluster.local:50080` and two non-root leader-elected `hydra-managed-warm-scaler-postgres` replicas with minimal RBAC. |
| Evaluation | Two Iets evaluator Deployments backed by PostgreSQL. All initial evaluations use `eval-a`; only authorized successors use `eval-b`. Neither is dedicated to a jobset. Delivery and [explicit release](../../docs/architecture.md#evaluation-recovery-and-release) are separate. |
| Builds & input staging | Stock sandboxed PostgreSQL worker Pods (`.#eks-fleet-worker-image`, `hydra-managed-warm-worker-postgres-pod`) in configurable On-Demand and Spot pools with Pod-local Nix stores and ephemeral `emptyDir` `/execution` (no host Nix daemon on builder nodes). Cold workers pull signed derivations via `advertisedDerivationCaches` (`require-sigs = true`) from either the built-in 2-replica `staging-cache` or `--staging-cache-url`. |
| Durable S3 custody | Workers use Hydra's native `publicationCache.privateS3Cache` with `hydra-cache-writer` EKS Pod Identity and an immutable signing-key Secret outside the Nix sandbox. Cold recovery (`recover-cache`) uses the separate read-only `hydra-cache-reader` EKS Pod Identity role. |

**Fresh deployment path:** [review service capacity](#service-capacity) and [worker costs](#builder-pools-and-cost-ceilings) → [provision and install](#provision-and-install) → [check readiness and run a burst](#observe-a-burst-and-run-live-aws-drills) → [recover the recorded output cold](#cold-recovery) → [drain and tear down](#teardown). If installation was interrupted, use the [restore rules](#reinstall-upgrade-and-restore), not the fresh path.

## Service capacity

**Fixed profile (module defaults, not the fresh example).** Two On-Demand `c7i.2xlarge` service nodes run continuously, one per AZ. Together they provide 16 vCPUs and 32 GiB. Budget for **1,460 instance-hours/month at the regional `c7i.2xlarge` rate** (730-hour month), even with no builders. Review the replacement plan for existing node groups before applying.

Each node must support all 12 service Pods during a zone outage. [The budget](service-capacity.json) reserves 1,200m CPU and 3,072 MiB for node overhead and platform add-ons. The built-in staging profile requests 5,700m and 10,496 MiB before one extra Pod for a rolling update. Only roll **one** Deployment at a time while degraded. The Nix check totals requests from the real manifests including init containers; OpenTofu rejects smaller or non-x86 service instance types. Before relying on this budget, compare `kubectl describe nodes` allocatable resources and actual add-on requests to the assumptions. Increase `service_instance_type` if needed. K3s exercises scheduling, not EKS-specific overhead.

### Optional elastic services (new installation only)

The **fresh** [`example.tfvars`](example.tfvars) selects larger service nodes, replicated listeners and elastic controls. Review all three settings before planning:

```hcl
service_instance_type = "c7i.4xlarge"
control_cpu_targets   = { gateway = 65, highs = 70, coordinator = 75 }
manage_metrics_server = true
```

Omit all three settings to retain the fixed profile and avoid a metrics API dependency. Do **not** switch a live fleet between profiles: changing instance types can replace nodes **before** installer checks. The elastic profile costs 1,460 instance-hours/month at the regional **`c7i.4xlarge`** rate (32 vCPU and 64 GiB total across two always-on service nodes), plus add-ons. Check that the `metrics-server` EKS community add-on is available in the selected region for the cluster version. The example requests it after the service nodes and CNI, without overwriting conflicting resources. For independently managed metrics, set `manage_metrics_server = false` from the start and supply a compatible `metrics.k8s.io/v1beta1` API. In both cases verify redundancy, actual Pod CPU samples and the platform budget before relying on automatic growth. Loss of metrics can prevent scaling; the service floor must stand on its own. Reserve this namespace exclusively for the fleet.

| Deployment | Replicas | CPU request per Pod | Example CPU target |
| --- | ---: | ---: | ---: |
| `gateway` including proxy | 2–3 | 600m | 65% (390m) |
| `highs` planner | 2–3 | 250m | 70% (175m) |
| `coordinator` including both reconcilers, observer and scheduler | 2–3 | 1,000m | 75% (750m) |

These are three independent `autoscaling/v2` HPAs, **not** queue-length or latency controllers. Specify all three target percentages as integers from 40 to 90. Each uses average CPU utilization relative to requests across the entire Pod, not a CPU limit or a per-container target. Allow at most one additional Pod per minute, one removal per two minutes after 10 minutes of downscale stabilization. Keep at least two replicas, a one-available disruption budget and a one-Pod rollout surge with no planned unavailability. The leader-elected scaler and optional staging cache remain at two replicas each. Workers remain under Hydra alone. Check database connections, contention and client retries under load before tuning. Low CPU does not prove idle work or a clean shutdown.

**Choose routing before bootstrap.** The [fresh example](example.tfvars) sets `shared_evaluation = true`. Both Services load both profiles. `eval-a` is the shared primary; `eval-b` is the shared recovery authority, not spare capacity for ordinary work. Use a staged-v1 control image for new installations in either routing mode. The installer binds both physical authorities even though both initial receipts name only the primary. Keep the same choice on reinstall. An absent or false setting preserves paired routing on older installations. Do not convert in place. See [routing and admission](../../docs/architecture.md#routing-by-attempt-not-jobset).

**Listener replication.** The fixed profile has one Pod per authority. With elastic services each authority starts with two peers using that journal's epoch, protected identity, service file and immutable profiles. Provision each authority once. A surviving peer can accept new attempts and read committed reports; it cannot resume an arbitrary producer. Pod, node or route loss does not establish producer termination. Keep the [original release requirements](../../docs/architecture.md#evaluation-recovery-and-release).

**Optional listener growth.** By default both evaluator pools stay at two in the elastic profile. For a **fresh** fleet with an independently provisioned HTTPS staging cache, add the following **in addition** to the service settings above:

```hcl
listener_cpu_targets = { eval-a = 55, eval-b = 70 }
```

The two additional HPAs can each add a third 500m, 1 GiB listener, at most one per minute. The thresholds are percentages of CPU requests, not proof of evaluation demand. Neither the authority count nor admission budget increases. `scaleDown.selectPolicy = Disabled` prevents a low-CPU signal from removing a producer: once a third listener starts, expect it to stay. A PDB alone does **not** stop replica-count decreases. The installer rejects conflicting autoscalers, an unsafe scale-down policy and a running built-in cache. Do not lower the ceiling, change profiles in place or use manual scaling.

Pass `--staging-cache-url https://cache.example.org/nix --staging-public-key "$STAGING_PUBLIC_KEY"` to `install`, using the actual cache endpoint and Nix public key. Short names and Kubernetes Service aliases are not external staging. Independently check the cache, trust, DNS and network path from the workers; the URL and key preflight does not contact it. With built-in staging **and** six listeners the surviving node would need 14,250m CPU plus 2,400m overhead, more than its 16 vCPUs. With external staging and both pools at three, the rollout peak is **13,250m, 24,192 MiB, 25 Pods** before overhead.

**Candidate-only comparison:** the [exact retirement drill](../../docs/testing.md#exact-evaluator-removal) uses a separate surge Pod and a newer listener API. This is not a setting for the deployed HPA. Do not reduce a Deployment to try to remove a particular listener.

Both elastic profiles disallow voluntary evaluator Pod eviction (`maxUnavailable: 0`, not safe for Cluster Autoscaler eviction). This can **block node drains and managed upgrades**. It cannot prevent forced eviction, process failure or instance loss. The [installer](control-install.py) refuses to adopt leftover evaluator ReplicaSets or Pods on creation. It compares existing templates after API defaulting without writing a changed template or replica count. A different control image also changes the evaluator image: plan a separate fenced maintenance procedure, not a rolling `install`. Stop admissions and starts, prove every affected producer quiescent, reconcile outstanding attempts independently and preserve original profiles and authorities before any replacement. Never force a drain to work around an unresolved producer.

**Placement and headroom.** The [overlay](control-scaling.nix) restricts service Pods to the two service node groups and uses `maxSkew: 1` across eligible zones, honoring affinity and taints. With both AZs eligible the initial pairs spread; after an AZ becomes ineligible its absence does not constrain placement. A full but still eligible zone can block scheduling; this is not automatic rebalancing when a node returns. [Per surviving node](control-capacity.json) budget 2,400m CPU and 6,144 MiB for platform overhead. At all ceilings with built-in staging the fleet requests 8,550m and 15,744 MiB for 17 Pods. Counting **one surge and one terminating Pod per rolling Deployment** gives 13,250m and 24,192 MiB for 27 Pods (external staging: 12,250m, 22,144 MiB, 23 Pods). Verify actual allocatable CPU, memory, Pod/IP limits and add-on consumption; terminating Pods may overlap longer. These are requests, not measured usage or a bound on memory pressure.

**Installation and retry.** Use the normal commands below. The installer probes node CPU metrics before bootstrap and checks for conflicting autoscalers before activation. The receipt binds the profile and service groups, not the target percentages. On first creation it seeds two replicas **before** attaching each HPA. On interruption retain all receipts and worker checkpoints; the normal recovery rules still apply. A retry can attach a missing HPA to its marked Deployment. Subsequent installs patch stateless Pod templates without writing the replica count, wait serially for rollouts and require `ScalingActive` for each HPA. Do not use a generic `kubectl apply` on the elastic Deployment lists. To tune targets, review and apply the OpenTofu change and rerun `install` with the original state. This does not authorize a history change, worker rollout, evaluator restart or legacy adoption.

Use `status` and `kubectl --context "$cluster" -n hydra-fleet get hpa -o wide`. Check current metrics, each target, ready listeners and actual placement across zones. The [build drills](../../docs/testing.md#kubernetes-services-and-execution) use fixed services and paired routing; the elastic shared-routing drill does not build.

## Builder pools and cost ceilings

The grouped protocol accepts **one** placement (`nix build --no-link .#scheduler-profile-1`); an empty pool remains invalid. The OpenTofu root and packaged deployment operator require at least **two** logical workers and a combined `max_nodes` of at least **two** across configured pools. The installer checks this even with older pooled outputs. A single two-slot pool capped at one node cannot run both workers because they must use different hosts. This check neither raises any cap nor guarantees actual placement across AZs. A logical placement is not a running node or a promise of spare capacity.

Use [`example.tfvars`](example.tfvars) for a **new** fleet. It has two `steady` On-Demand slots and two `burst` Spot slots, all cold at idle. Each slot has one stable claimant, one operation, one DNS Service and a `Recreate` Deployment with **zero or one** Pod. The elected Hydra scaler activates those Deployments. The Kubernetes Cluster Autoscaler changes the physical size of each EKS managed node group. A pool label and taint constrain placement; required hostname anti-affinity prevents sharing a builder node. These are different controls:

- `worker_slots` defines the installed logical roster. Choose **2–32 total** before bootstrapping. Pool names and numeric `id` values (unique, 1–999) must remain stable. Slots are numbered from one within each pool; placement order is by ID then slot, not map order. `status` lists their claimants. Do not add slots, change IDs, rename pools, or switch a live installation between legacy and pooled inventories. Use a new installation or a verified history migration. Check this **before** applying infrastructure: installer rejection cannot undo an EKS group replacement. The [expansion regression tests](../../docs/testing.md#postgresql-and-protocol-checks) reserve all resource names up front in a disposable fixture. This installer does not do that and does not resize an installed roster.
- `min_nodes` and `max_nodes` bound physical capacity; `warm_workers` keeps the first slots active even without work. The expected idle node count is `max(min_nodes, warm_workers)`. Both baselines can be zero. A node minimum alone does not start any worker. `1 <= max_nodes <= worker_slots`; if slots outnumber nodes, activation can queue behind other workers until they retire. Keep `warm_workers < max_nodes` in that case. To saturate the roster, use one node per slot. Drain work before shrinking groups; do not manually edit Deployment replicas.
- Set `capacity_type` to `ON_DEMAND` or `SPOT`, `instance_types` to x86_64 types of equal vCPU and memory size per pool, and optionally `zone_indexes` to a subset of `[0, 1]` (both by default). At least one On-Demand pool must span both private subnets. Subnet eligibility is not evidence of available capacity in either AZ. Autoscaler discovery and scale-from-zero tags are generated per group.

Review `builder_budget` in the **plan**, per capacity type, before applying. The example caps steady-state builder demand at **2 On-Demand + 2 Spot instances and 400 GiB of root disks** at the 100 GiB default. The [load fixture](load.tfvars.json) doubles those caps to **4 + 4 and 800 GiB**. For that new installation, add `-var-file=load.tfvars.json` **after** the deployment variable file on the `plan` command and use the same override on subsequent plans and destroy. Multiply each pool's cap by the applicable regional rate and hours, plus storage. These limits exclude service nodes, managed upgrade surge, RDS, NAT, EKS fees and persistent data. They are not a dollar limit.

**Original two-worker installations:** omit `builder_pools` entirely and retain the original legacy settings, including `fleet_keep_on_demand_warm`. Only this compatibility mode uses `worker-a`/`worker-b` and claimant IDs 19/20. Refresh `aws.json` from OpenTofu after any settings change. Reinstall with the original receipts. Never use the new example file as an upgrade template for this mode.

## Provision and install

For an authorized **fresh** installation, run from the repository root inside `nix develop` (for `tofu`, `aws`, `skopeo` and `jq`; the `nix run .#deploy-*` apps bundle their own runtime tools). Run each phase separately and stop on error. Do not use this sequence to reinstall over existing credentials.

**Choose the infrastructure state and operator state separately.** The [operator](../../scripts/deploy-eks-fleet.sh) reads `tofu -chdir=examples/eks-fleet output -json eks_fleet` from the currently selected backend and workspace on **every** command. `aws.json` is just a snapshot for the shell commands below. `--state-dir "$fleet"` selects the private operator files, not OpenTofu state or a cluster. Its default is `.aws-local/eks-fleet`. Verify the account, region, backend, workspace, cluster/context and writer before continuing. Side-by-side histories need separate infrastructure states, names, clusters, operator directories and backups. Use a fresh repository-relative `$fleet` for the `../../$fleet` paths below.

```sh
umask 077
set -eo pipefail
fleet=.aws-local/eks-fleet
[[ ! -e "$fleet" && ! -L "$fleet" ]] || exit 1
install -d -m 0700 "$fleet"
cp examples/eks-fleet/example.tfvars "$fleet/deployment.tfvars"
"${EDITOR:-vi}" "$fleet/deployment.tfvars"

# Optional: configure an isolated backend using backend.s3.tf.example.
tofu -chdir=examples/eks-fleet init
# Select and verify the intended workspace before planning.
tofu -chdir=examples/eks-fleet workspace show
tofu -chdir=examples/eks-fleet plan -var-file="../../$fleet/deployment.tfvars" -out="../../$fleet/deployment.tfplan"
tofu -chdir=examples/eks-fleet show "../../$fleet/deployment.tfplan"
```

Review the saved plan and costs before authorizing `apply`. Use a clean reviewed source and unique image tags. Push both images and preserve their digests. Never put real credentials under version control or use a Nix path input that includes private state.

```sh
tofu -chdir=examples/eks-fleet apply "../../$fleet/deployment.tfplan" || exit 1
tofu -chdir=examples/eks-fleet output -json eks_fleet > "$fleet/aws.json"

export AWS_REGION="$(jq -er .region "$fleet/aws.json")"
cluster="$(jq -er .cluster "$fleet/aws.json")"
repo="$(jq -er .repository "$fleet/aws.json")"
rev="$(git rev-parse --short HEAD)"
aws eks update-kubeconfig --name "$cluster" --alias "$cluster"

control_image="$(nix build --no-link --print-out-paths .#eks-fleet-image)"
worker_image="$(nix build --no-link --print-out-paths .#eks-fleet-worker-image)"
aws ecr get-login-password | skopeo login --username AWS --password-stdin "${repo%%/*}"
skopeo copy --digestfile "$fleet/control.digest" "docker-archive:$control_image" "docker://$repo:fleet-$rev-1"
skopeo copy --digestfile "$fleet/worker.digest" "oci-archive:$worker_image" "docker://$repo:worker-$rev-1"
```

Verify the account, selected cluster and writer against the new deployment. Bootstrap once, generate the cache signing key once and back up the private files off-host:

```sh
nix run .#deploy-eks-fleet -- --context "$cluster" --state-dir "$fleet" rds-bootstrap \
  --image "$repo@$(cat "$fleet/control.digest")"

(umask 077; set -o noclobber; nix --extra-experimental-features nix-command key generate-secret --key-name "$cluster-1" > "$fleet/signing-key")
nix --extra-experimental-features nix-command key convert-secret-to-public < "$fleet/signing-key" > "$fleet/signing-key.pub"
```

**Before running `install`:** for an unused history handover target append `--stop-after-roster` as [described below](#reinstall-upgrade-and-restore). For external staging include both [staging options](#optional-elastic-services-new-installation-only). Otherwise use this fresh activation command unchanged:

```sh
nix run .#deploy-eks-fleet -- --context "$cluster" --state-dir "$fleet" install \
  --image "$repo@$(cat "$fleet/control.digest")" \
  --worker-image "$repo@$(cat "$fleet/worker.digest")" \
  --signing-key "$fleet/signing-key"
```

### Reinstall, upgrade and restore

**History handover:** use the [side-by-side procedure](../../docs/history-upgrade.md#handover-inputs) for a drained group with both original roster witnesses. The separate `checkpoint-eks` command uses a trusted frozen backup. `--adopt-legacy` does not change the registration stream. Keep original and new queues, endpoints and state directories separate. A [v1 no-ticket transfer](../../docs/history-upgrade.md#when-v1-has-no-selection-ticket) still consumes a legacy evaluator slot after predecessor retirement. It is not eligible for the archive.

**Pause a new target before activation.** Only for a separate, fenced v2 history, append `--stop-after-roster` to the `install` command above. Use a dedicated cluster/context, state directory and database group. This still provisions databases and immutable Secrets, runs transient helpers and completes the receipt and both roster witnesses. It returns before applying runtime Deployments, charts, ingress or workers. It requires no existing Deployments or worker checkpoint, cannot be combined with `--adopt-legacy` and is **not** a way to stop a running fleet. Keep external writers fenced. Save the original files, take the [independent checkpoint and verify the handover](../../docs/history-upgrade.md#handover-inputs), then repeat the identical install without the pause to activate. Do not regenerate keys, change images, or run a smoke submission as an emptiness test.

**Do not upgrade a `registration-v1` ledger with this installer.** The grouped releases use `registration-v2` for fresh histories. The EKS receipt file version below is an independent backup format, **not** the PostgreSQL registration stream. The installer runs the pinned control image’s `sources-v2` command without a database Secret and [checks the response](sources.py) before creating the bootstrap Secret: exactly one manifest, separate `a.nix` and `b.nix` in the same demo store directory, and the expected evaluator arguments for both. Both old and new installers require their own image interface. Supply a trusted matching worker image digest separately; this probe does not attest to worker provenance. Reuse of stored state also requires both live policies, not just a compatible-looking image. Use the original installer and images for a v1 restore. The [transition checks](../../docs/testing.md#postgresql-and-protocol-checks) reproduce why adopting a receipt or changing only polling is insufficient.

### Staged bootstrap

For a **fresh** fleet use a matching staged control image. Before creating the temporary Secret, the installer checks the worker bindings, lists existing writer Pods and requires a separate, credential-free `sources-v2 bootstrap-staged-v1` capability response. An older image can pass the ordinary source check but cannot authorize a new setup. Reinstall from an original pending or saved record does not require this new capability. The control image now rejects the old combined commands (`bootstrap-fleet` and `bootstrap-fleet-shared-v1`) before provisioning. Use the staged installer and image together.

Use one installer at a time. Keep an encrypted backup of the **whole** state directory outside the workstation, together with any separately supplied signing key and external staging credentials. Retain the image digests, database backups and the deployment revision. Never commit these files. For a reinstall, restore the original directory and run **only** `install` with the original keys and staging options. Do not generate credentials again.

- `install` checks the candidate image's source paths, the four database Secrets and the cache/staging keys. A short-lived helper reads the seven PostgreSQL databases using the original service files. It compares both receipts against live journal authorities, jobset allocations, ledger policies, ordered placements, resource limits and shared history **before** applying workloads, charts or permanent Secrets. This check depends on the pinned Hydra schema. It is not a lock against other installers or database restores.
- A fresh installation requires no existing Deployments in the namespace and no Hydra schemas in the seven databases. Provisioning before `fleet-receipts.pending.json` is **not** automatically resumable. If schemas exist without the pending or completed record, stop and restore or reconcile. Deleting the local record is not a reset. Keep a single trusted operator; do not run two installers or restore a database during installation.
- **Setup:** `hydra-fleet-bootstrap-a` provisions both physical journals and A. A separate observer must confirm A's endpoint, policy, group and history, empty work, and a fresh B before `hydra-fleet-bootstrap-b` may attach. A full check follows. Back up `fleet-bootstrap-a.started`, `fleet-bootstrap-b.started` and `fleet-bootstrap.complete` together with the receipts. The completion file binds the two intents and full v2 record to the observed Pod UIDs and commands. A staged record cannot be downgraded to v1, even if both roster files are missing. A pending or completed receipt alone is not permission to repeat a writer.
- **If setup stops:** preserve both named Pods and all operator files. Do **not** delete a writer, resend setup or fall back to a one-shot image. A failed or unknown result, a missing receipt after an intent, or conflicting live evidence requires reconciliation. A completed Pod can eventually be garbage-collected; any remaining one must agree with the recorded evidence. A leftover roster Pod must also be the successful command matching the original roster intent. The operator trusts a complete backup and exclusive access to the namespace. Losing every stage file and both Pods cannot be distinguished from an older installation by its record version alone.
- **Rosters:** retain `fleet-roster.started` and `fleet-roster.complete` with the pending or completed receipt. The [installer](installation.sh) checks that neither ledger already contains even a partial roster before saving an intent and issuing the six table-creation commands once. It uses one create-only `hydra-fleet-roster` Pod per namespace. Its name must not depend on the requested image or payload: an earlier writer may still be running without visible tables. Verify the exact command separately. The Pod records the input and observed scope digests in its termination message after all six commands. A retry with the same pending record, image and inputs requires this successful original helper and matching live scopes, or an already verified completion checkpoint. It must not run the write again. Only then can it rename `fleet-receipts.pending.json` to `fleet-receipts.json` and clean up the helper. Completed reinstalls compare the live scopes to the saved witness; a pre-witness installation can only check structure, not retrospective identity.
- **If interrupted:** preserve the named `hydra-fleet-roster` Pod and all operator files. A missing, failed, truncated or inconsistent receipt, unconfirmed start or partial installation requires operator investigation and consistent backups, **not** a blind retry or manual DDL. The namespace and operator files are trusted; a Pod name or local digest is not outside attestation. After confirming there is no concurrent installer, remove a leftover temporary `hydra-postgres-bootstrap` Secret before retrying. This Secret is not the write receipt.

#### Receipt and worker compatibility

- New **EKS version 2** records require both roster files; losing both cannot silently switch to legacy verification. An unstarted version 1 pending record is upgraded only after checking the namespace and both ledgers for earlier roster work. Completed version 1 records remain version 1. Both versions bind receipts, authorities, successors and sources to the cluster endpoint, database writer, region, cache and public keys. To convert an **unversioned** `fleet-receipts.json`, first verify the original infrastructure and key identities independently (old records didn't contain these). Back up state, use the new control image and add `--adopt-legacy` to `install` **once**. Successful validation retains `fleet-receipts.legacy.json` and creates a version 1 record, **not** a retrospective witness. A different source, roster or history needs a migration, not adoption.
- **Evaluation capacity:** keep the installed limits. Even a successful delivery can leave both assignments charged. Older B attachments with one implicit unit cannot pay for a successor while the original is charged. Reinstall doesn't change this. For the two distinct steps and their proof requirements see [evaluation recovery and release](../../docs/architecture.md#evaluation-recovery-and-release).
- **Evaluator compatibility:** new installations use single-process Iets (`--workers 1 --max-memory-size 0`) for the two small demo sources. The normal process pool includes elapsed time in the report, which can prevent byte-for-byte replay by a successor. This setting disables process recycling, **not** the Pod memory limit. Reinstall and legacy adoption preserve the original arguments on both lanes if they match the previous profile exactly. Those histories remain susceptible to `invalid successor prefix`; a new image does not repair an existing history. Plan a new installation or a verified migration, not an edit to the saved record.
- The **worker checkpoint**, `worker-deployments.json`, pins the Kubernetes **Deployment** UIDs by logical worker name. Back it up alongside `fleet-receipts.json`. It is written after worker creation and before scaler installation. If the scaler is lost but the workers and checkpoint agree, rerun `install`. For an older installation without a checkpoint, the running scaler configuration must corroborate the UIDs. If worker creation stopped partway, or there is no independent record of existing workers, stop and reconcile; do not synthesize a checkpoint from current names. A new **Pod** UID after idle retirement is normal and does not change the Deployment UID.
- An unchanged worker template does not disturb running Pods. The installer compares API-defaulted templates and preserves Deployment UIDs, replica counts and the scaler's activation labels. A changed template requires zero desired and observed replicas and no remaining worker Pods. Pause new submissions and drain through Hydra first. For a warm baseline, plan a zero baseline, reapply with the **old worker template** and wait for retirement before changing the worker image. Restore the baseline afterwards. Do not force `kubectl scale` or delete a worker Deployment. A worker UID that disagrees with the saved record or scaler requires lifecycle recovery, not reinstallation.

### Database credentials and legacy repair

`fsGroup` can make a projected Secret group-readable. Each database client uses a [non-root init container](private-postgres.nix) to copy its service file and CA into a memory-backed volume with mode `0400`. The application sees the copy read-only. Replace Pods to use updated credentials; do not weaken file permissions or TLS validation.

`rds-bootstrap` creates four private password files (64 hexadecimal characters **without** a final newline) and verifies every application login. Back up the state directory securely. `install` does not generate replacement passwords and rejects immutable database Secrets that disagree with rendered service files. Restore missing files, not a new set of credentials.

Older bootstraps preserved a newline in role passwords that `install` removed. For an **already bootstrapped** database with those original files, pause competing deployments or rotations, back up the files and database, and run:

```sh
nix run .#deploy-eks-fleet -- --context "$cluster" --state-dir "$fleet" rds-bootstrap \
  --image "$repo@$(cat "$fleet/control.digest")" --repair-legacy-passwords
nix run .#deploy-eks-fleet -- --context "$cluster" --state-dir "$fleet" rds-bootstrap \
  --image "$repo@$(cat "$fleet/control.digest")"
```

Repair verifies each canonical login first. If necessary it authenticates as that role with the old value and changes **only its own** password. Files are normalized after all four logins work. A retry after partial completion is safe. This is not a reset mechanism for unknown passwords. After normal bootstrap passes, rerun `install` as above. If legacy files were generated but **no roles were ever provisioned**, archive the unused files and use fresh state instead of repair.

## Observe a burst and run live AWS drills

These actions create work or affect infrastructure. Use only on a separately authorized installation. The replan examples below are **alternatives**, not a sequence; inspect the exact assignment and its evidence first.

**Not a handover canary:** [`smoke`](smoke.py) generates unqualified random IDs. The EKS gateway proxy passes TCP traffic through; it does not enforce an archive or the v2 trigger namespace. If [history routing](../../docs/history-upgrade.md#route-retries-and-new-work) is required, skip both smoke modes. Enforce the routing decision on every caller path and send a qualified new request through that boundary. Do not open a bypass for testing.

```sh
# Inspect fleet health, worker Pod UIDs (for replan-lost), and /api/v1/ready
nix run .#deploy-eks-fleet -- --context "$cluster" --state-dir "$fleet" status
```

**Before submitting either smoke mode**, use the original state directory, including `worker-deployments.json`. The operator derives the public key **before** either trigger, matches it with the recorded cache key and compares the cluster, endpoint, region, writer and bucket with OpenTofu output. It checks both lane receipts and the [installation fingerprint](../../modules/hydra/default.nix), refuses a conflicting pending install and verifies the saved Deployment UIDs, history and scope against Kubernetes. A version 2 record also needs both roster witnesses for those **exact file bytes**. Do not reformat a backup. A completed version 1 EKS file can lack both witnesses; this is not a registration-v1 upgrade. A missing witness, replaced worker or changed signing key requires investigation, not another burst. The gate checks the trusted local backup and sampled Deployment state, not the live database or ownership of a supplied `--url`.

`smoke` checks the idle worker baselines, requires `hydra.io/registration=registration-v2` on all gateway Pods and at least one non-terminating Ready gateway. It submits **two** jobs, not one per slot. Verify any `--url` independently. Don't change the fleet during the check. This is not a saturation test.

```sh
# Resolve each trigger's run ID and epoch, verify signatures and exact replay.
# Include --image to recover each recorded output into a separate cold store.
nix run .#deploy-eks-fleet -- --context "$cluster" --state-dir "$fleet" smoke --signing-key "$fleet/signing-key" \
  --image "$repo@$(cat "$fleet/control.digest")"
```

### Cold recovery

Omitting `--image` intentionally skips the cold-recovery step of `smoke`; an explicitly empty or repeated image is an error. `recover-cache` and `smoke --image` check the saved lane names, grouped mode, routing fields, shared service file, scope, destination and wire history **before** recovery or burst submission. This is a local consistency check, not proof of a live binding or a substitute for installer verification. The [reader](smoke.py) expects a successful helper exit and one unambiguous cold confirmation with a store path, NAR hash and size, closure digest and matching receiver, registry directory and history. `smoke --image` additionally checks both paths against the selected builds and requires **two distinct realization request IDs**, not two attempts at the same request. Keep these identifiers as decimal strings. Neither a partial response nor a failed second helper yields a successful pair. The issuer verifies the trigger, winning result and signature. The operator checks the response, not an independent database snapshot; see the [VM audit](../../tests/fleet/artifacts.py). A lost response is not evidence that the helper did nothing. Reuse the original trigger for read-only recovery. Standalone `recover-cache` still needs the saved receipt pair, original public key and access to the history and cache, but not the secret signing key, roster files or worker UIDs.

For an existing successful request, use the original lane and ID. This doesn't re-submit it.

```sh
# Cold S3 recovery using read-only hydra-cache-reader Pod Identity
nix run .#deploy-eks-fleet -- --context "$cluster" --state-dir "$fleet" recover-cache \
  --image "$repo@$(cat "$fleet/control.digest")" \
  --lane a --trigger-id "<TRIGGER_ID>" \
  --signing-public-key "$(cat "$fleet/signing-key.pub")"
```

### Choose one replan

**Inspect before writing.** The [lookup](inspect-assignment.sh) runs via `kubectl exec` in an existing scheduler using the mounted control profile and read-only SQL, not a new provisioner. For the pinned single-selection jobsets it matches one immutable registration around one managed-ledger snapshot. `invocation` identifies the original run. `request` identifies its realization; keep both as strings. `assignments` includes recorded refusals (`assignment: null`). Match the winning operation, held flag, claimant, launch, actor and quiet evidence. `occupied` lists all charged execution claimants in the snapshot. A pending request with no held grant is **not** a lost-worker case. Neither an empty Pod list nor a UID in this response proves termination.

```sh
# Select the actual assigned claimant and an available On-Demand fallback
# from status and the grant for this trigger. These are examples for slot 1
# of burst (pool ID 2) and steady (pool ID 1), not universal IDs.
spot=1201
steady=1101
# Read-only. Use the trigger's lane, not the latest run.
nix run .#deploy-eks-fleet -- --context "$cluster" --state-dir "$fleet" inspect-assignment \
  --lane b --trigger-id "<TRIGGER_ID>"
```

**Mixed versions.** Check the [H11 guards](../../docs/upstream.md#other-issues): `hydra-scheduler-postgres --help` lists `--if-unclaimed` on the old stream but not on the grouped pin. Both versions advertise `--require-replacement`; that switch alone cannot identify the safe default. A failed probe or an unrecognized image is not evidence of compatibility.

The packaged replans repeat that lookup and use `/bin/hydra-replan-{unused,lost,quiesced}-v2` in the selected coordinator for the write. If the executable is absent, stop. Do not dispatch a bare scheduler command to an earlier image. Verify the operator’s context, lane, trigger, current winner, Pod and provider independently. The lookup uses a read-only transaction on the control login, not an independent identity or a lock. Reject an occupied or previously tried fallback. Choose **one** command according to the current evidence:

| Latest winning assignment, pending request | Action |
| --- | --- |
| Held, no launch | `replan-unused`. Dispatch through `/bin/hydra-replan-unused-v2` in the selected coordinator Pod. On `57fd6fd54` the writer always preserves claimed launches; with a fallback, the wrapper adds `--require-replacement`. A missing v2 executable is a refusal, never a reason to run the unflagged scheduler command on an older image. A racing claim must remain launchable; an occupied fallback must leave the original grant held. Never remove the guards to get past a refusal. |
| Held, exact actor claimed or fenced, that actor independently confirmed terminated | `replan-lost` with its original Pod UID. A missed heartbeat, drain or absent Pod is not positive evidence. |
| No held assignment, latest retirement `retired-unused` or `retired-claimed` with `whole-action-joined` | `replan-quiesced` with an untried fallback. This is a new placement decision, not another retirement. It does not assert that a Pod died. |
| No hold, `retired-claimed` with `pod-terminated:UID` | `replan-quiesced` with an untried fallback **and** `--vanished-pod-uid UID`. Independently verify that same original UID. It must match both the recorded actor and the prior termination. This local comparison does not issue a second termination claim. |
| Ambiguous or unsupported state | Stop and reconcile. Do not resubmit the trigger. |

These are **mutations**. Replace the placeholders and example claimant values using independent evidence. Execute at most one of the following for this observation.

**Unused grant:** Spot capacity unavailable, no claim.

```sh
# This is NOT a dry run. The packaged operator requires the writer
# to check both that the grant is still unused and the fallback can replace it.
nix run .#deploy-eks-fleet -- --context "$cluster" --state-dir "$fleet" replan-unused \
  --lane b --trigger-id "<TRIGGER_ID>" --claimant "$spot" --fallback "$steady"
```

**Lost worker:** establish that the exact original Pod terminated before join. API absence after a partition or force deletion alone is not evidence. Never substitute a replacement UID.

```sh
nix run .#deploy-eks-fleet -- --context "$cluster" --state-dir "$fleet" replan-lost \
  --lane b --trigger-id "<TRIGGER_ID>" --claimant "$spot" \
  --vanished-pod-uid "<VANISHED_POD_UID>" --fallback "$steady"
```

**Quiesced assignment:** already retired and released, request still pending. For a recorded `pod-terminated` reason, also pass `--vanished-pod-uid` with that independently confirmed UID.

```sh
nix run .#deploy-eks-fleet -- --context "$cluster" --state-dir "$fleet" replan-quiesced \
  --lane b --trigger-id "<TRIGGER_ID>" --claimant "$spot" --fallback "$steady"
```

Omit `--fallback` only to request retirement without replacement in `replan-unused` or `replan-lost`. If an earlier assignment lacks consistent retirement evidence, do not replan. A requested replacement must return **exactly** the next assignment, fallback claimant and operation. `claimed`, `unrecorded`, missing replies or a retirement without the requested replacement are not confirmations. Inspect again after an uncertain result. Never retry a write blindly. A confirmed replan is not build success.

**Why the guards matter:** the [two-slot control](../../tests/fleet/postgres/fallback.py) lets another request occupy the fallback after preflight. The guarded command leaves the grant unchanged. Omitting only `--require-replacement` retires the **unclaimed** assignment without replacing it, leaving a pending request with no hold. Neither form can retire a claimed launch. Reproduce locally with `nix build --no-link -L .#checks.x86_64-linux.fallback-race`.

### Separate failure drills

On an approved disposable deployment with verified backups, rehearse RDS Multi-AZ promotion, loss of each service Pod and an AZ outage. Check accepted and new work, signatures and accounting across recovery. Neither a successful `smoke` nor [local test results](../../docs/testing.md#fleet-drills) establish provider failover.

## Teardown

For an approved teardown, fence submissions and retries, drain outstanding work, verify settlement and recovery, preserve the required backups and stop publishers. Returning to the configured idle baseline alone does not establish settlement.

1. If internal ingress was installed, verify the exact private Route 53 A alias and ALB target against this cluster. Remove only that alias: [the operator](../../scripts/deploy-eks-fleet.sh) created it outside OpenTofu, and the hosted zone must be empty of non-default records before destruction. Delete the matching `Ingress` while the AWS Load Balancer Controller is running and confirm ALB cleanup.
2. Check retention requirements before emptying ECR and all S3 object versions and delete markers. Do not remove an archive, image or cache that another history still needs.
3. Review the destroy plan in the original backend/workspace and use the original inputs, including `-var-file=load.tfvars.json` if applicable. The base command is `tofu -chdir=examples/eks-fleet destroy -var-file="../../$fleet/deployment.tfvars"`. Account for the RDS final snapshot and other retained resources separately.
