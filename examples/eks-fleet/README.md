# EKS fleet

**Candidate only.** The commands show the stock project `demo` and selection `ci.job/out`. For a [custom site](../../docs/consumer.md#site-handoff), use the original `lib.identity.workload` for routes, ordered selection, limits, sources and expected output names. The catalog template uses `catalog`, `release.artifact/out`, `catalog-manual` and `catalog-index`. Wire lanes remain `a` and `b`, not job labels.

Use this [fresh profile](example.tfvars.json) for independent service autoscaling and cold On-Demand and Spot builders. OpenTofu creates EKS, Multi-AZ RDS PostgreSQL 18, ECR, a private versioned cache, Pod Identity associations and separate service and builder node groups across two zones. The sample has **two always-on service nodes, four logical worker slots and no ALB**. No EBS PVCs. [Local K3s drills](../../docs/testing.md) do not certify hosted failover.

## Fresh installation

Use an isolated account boundary, cluster, databases, cache and state. This guide is for `registration-v2`, not changing an installed fleet. See the [support policy](../../docs/support.md) for historical operations. Every provider action needs separate authorization.

1. Review [service headroom](#service-capacity) and [builder limits](#builder-pools-and-cost-ceilings). Keep the example's explicit `"shared_evaluation": true` and `builder_pools`; do not infer these choices from omitted variables.
2. [Review a plan, prepare access, publish both images and install](#provision-and-install). Keep all caller paths fenced. For an interruption, preserve the original Pods, keys, receipts and checkpoints; follow [staged bootstrap](#staged-bootstrap), not another fresh setup.
3. [Check readiness and run both installed jobsets](#observe-a-burst-and-run-live-aws-drills). Require exact replay, [independent cold recovery](#cold-recovery) and [settlement](#verify-settlement) before [opening traffic](#open-traffic). Optional private DNS has a [separate OpenTofu root](./dns/README.md).
4. For a stalled build [inspect the assignment](#inspect-an-assignment) first. To [retire](#teardown), fence submissions and retries, drain, verify and archive before reviewing destruction.

| Part | Deployment and ownership |
| --- | --- |
| State and journals | RDS PostgreSQL 18 Multi-AZ (`sslmode=verify-full` with AWS RDS CA bundle) hosting 7 databases isolated across 4 least-privilege roles (`hydra_control`, `hydra_worker` for `managed`-only privileged workers/scaler, `hydra_eval_a` for `journal_a`, `hydra_eval_b` for `journal_b`; `REVOKE ALL ON DATABASE ... FROM PUBLIC`). Zero EBS PVCs. |
| Gateway and ingress | Two to three non-root `gateway` Pods with zone spread (`PodDisruptionBudget`, `/api/v1/ready`, portfolio `managedWarmQueues`). With both `hydra_hostname` and `certificate_arn`, the cluster root creates a private zone and `install` installs the checksum-pinned [AWS Load Balancer Controller](alb-values.json) chart and internal HTTPS ALB `Ingress`. Only the separate DNS root owns the Route 53 A alias. |
| Coordination | Two to three active non-root `coordinator` Pods with zone spread (serializing safely through PostgreSQL; occasional transient contention retries in logs are expected) running `schedule-managed-warm-shared-group` (HiGHS over DNS), `advertise-managed-warm-group` (worker DNS route observation), and per-lane `hydra-evaluation-reconciler-postgres --poll-roster` (`trustDirectSuccess: true`; `managedSuccessorPolicy` enables `repair` and `autoSelect`, with `autoSettle: false`). |
| Placement & scaling | Two to three non-root HiGHS gRPC replicas behind `highs.hydra-fleet.svc.cluster.local:50080` and two non-root leader-elected `hydra-managed-warm-scaler-postgres` replicas with minimal RBAC. |
| Evaluation | Two Iets evaluator Deployments backed by PostgreSQL. All initial evaluations use `eval-a`; only authorized successors use `eval-b`. Neither is dedicated to a jobset. Delivery and [explicit release](../../docs/architecture.md#evaluation-recovery-and-release) are separate. |
| Builds & input staging | Stock sandboxed PostgreSQL worker Pods (`.#eks-fleet-worker-image`, `hydra-managed-warm-worker-postgres-pod`) in configurable On-Demand and Spot pools with Pod-local Nix stores and ephemeral `emptyDir` `/execution` (no host Nix daemon on builder nodes). Cold workers pull signed derivations via `advertisedDerivationCaches` (`require-sigs = true`) from either the built-in 2-replica `staging-cache` or `--staging-cache-url`. |
| Durable S3 custody | Workers use Hydra's native `publicationCache.privateS3Cache` with `hydra-cache-writer` EKS Pod Identity and an immutable signing-key Secret outside the Nix sandbox. Cold recovery (`recover-cache`) uses the separate read-only `hydra-cache-reader` EKS Pod Identity role. |

## Service capacity

The [example](example.tfvars.json) sets `service_instance_type`, `control_cpu_targets` and `manage_metrics_server` together. Omitting them selects the smaller fixed profile, not this fleet.

Budget **1,460 instance-hours/month** (730-hour month) at the regional `c7i.4xlarge` rate: two service node groups, each with one always-on On-Demand node in a different zone, 32 vCPU and 64 GiB total, plus disks and add-ons. The [smaller budget](service-capacity.json) for On-Demand `c7i.2xlarge` service nodes is **not** the sample. Changing instance types can replace nodes before the installer can refuse. Verify regional availability of the [required EKS version](main.tf) (1.37), the matching Cluster Autoscaler and the `metrics-server` EKS community add-on before provisioning. Stop if unavailable; don’t substitute versions. The example requests it after the service nodes and CNI, without overwriting conflicting resources. For independently managed metrics, set `"manage_metrics_server": false` from the start and supply a compatible `metrics.k8s.io/v1beta1` API. In both cases verify redundancy, actual Pod CPU samples and the platform budget before relying on automatic growth. Loss of metrics can prevent scaling; the service floor must stand on its own. Reserve this namespace exclusively for the fleet.

| Deployment | Replicas | CPU request per Pod | Example CPU target |
| --- | ---: | ---: | ---: |
| `gateway` including proxy | 2–3 | 600m | 65% (390m) |
| `highs` planner | 2–3 | 250m | 70% (175m) |
| `coordinator` including both reconcilers, observer and scheduler | 2–3 | 1,000m | 75% (750m) |

These are three independent `autoscaling/v2` HPAs, **not** queue-length or latency controllers. Specify all three target percentages as integers from 40 to 90. Each uses average CPU utilization relative to requests across the entire Pod, not a CPU limit or a per-container target. Allow at most one additional Pod per minute, one removal per two minutes after 10 minutes of downscale stabilization. Keep at least two replicas, a one-available disruption budget and a one-Pod rollout surge with no planned unavailability. The leader-elected scaler and optional staging cache remain at two replicas each. Workers remain under Hydra alone. Check database connections, contention and client retries under load before tuning. Low CPU does not prove idle work or a clean shutdown.

**Choose routing before bootstrap.** The [fresh example](example.tfvars.json) sets `"shared_evaluation": true`. Both Services load both profiles. `eval-a` is the shared primary; `eval-b` is the shared recovery authority, not spare capacity for ordinary work. The installer binds both physical authorities even though both initial receipts name only the primary. Keep the same choice on reinstall. See [routing and admission](../../docs/architecture.md#routing-by-attempt-not-jobset).

**Listener replication.** Each authority starts with two peers using that journal's epoch, protected identity, service file and immutable profiles. Provision each authority once. A surviving peer can accept new attempts and read committed reports; it cannot resume an arbitrary producer. Pod, node or route loss does not establish producer termination. Keep the [original release requirements](../../docs/architecture.md#evaluation-recovery-and-release).

**Optional listener growth.** By default both evaluator pools stay at two in the elastic profile. For a **fresh** fleet with an independently provisioned HTTPS staging cache, add `"listener_cpu_targets": {"eval-a": 55, "eval-b": 70}` to the JSON object alongside the service settings.

The two additional HPAs can each add a third 500m, 1 GiB listener, at most one per minute. The thresholds are percentages of CPU requests, not proof of evaluation demand. Neither the authority count nor admission budget increases. `scaleDown.selectPolicy = Disabled` prevents a low-CPU signal from removing a producer: once a third listener starts, expect it to stay. A PDB alone does **not** stop replica-count decreases. The installer rejects conflicting autoscalers, an unsafe scale-down policy and a running built-in cache. Do not lower the ceiling, change profiles in place or use manual scaling.

Pass `--staging-cache-url https://cache.example.org/nix --staging-public-key "$STAGING_PUBLIC_KEY"` to `install`, using the actual cache endpoint and Nix public key. Short names and Kubernetes Service aliases are not external staging. Independently check the cache, trust, DNS and network path from the workers; the URL and key preflight does not contact it. With built-in staging **and** six listeners the surviving node would need 14,250m CPU plus 2,400m overhead, more than its 16 vCPUs. With external staging and both pools at three, the rollout peak is **13,250m, 24,192 MiB, 25 Pods** before overhead.

Both elastic profiles disallow voluntary evaluator Pod eviction (`maxUnavailable: 0`, not safe for Cluster Autoscaler eviction). This can **block node drains and managed upgrades**. It cannot prevent forced eviction, process failure or instance loss. The [installer](control-install.py) refuses to adopt leftover evaluator ReplicaSets or Pods on creation. It compares existing templates after API defaulting without writing a changed template or replica count. A different control image also changes the evaluator image: plan a separate fenced maintenance procedure, not a rolling `install`. Stop admissions and starts, prove every affected producer quiescent, reconcile outstanding attempts independently and preserve original profiles and authorities before any replacement. Never force a drain to work around an unresolved producer.

**Placement and headroom.** The [overlay](control-scaling.nix) restricts service Pods to the two service node groups and uses `maxSkew: 1` across eligible zones, honoring affinity and taints. With both AZs eligible the initial pairs spread; after an AZ becomes ineligible its absence does not constrain placement. A full but still eligible zone can block scheduling; this is not automatic rebalancing when a node returns. [Per surviving node](control-capacity.json) budget 2,400m CPU and 6,144 MiB for platform overhead. At all ceilings with built-in staging the fleet requests 8,550m and 15,744 MiB for 17 Pods. Counting **one surge and one terminating Pod per rolling Deployment** gives 13,250m and 24,192 MiB for 27 Pods (external staging: 12,250m, 22,144 MiB, 23 Pods). Verify actual allocatable CPU, memory, Pod/IP limits and add-on consumption; terminating Pods may overlap longer. These are requests, not measured usage or a bound on memory pressure.

**Installation and retry.** Use the normal commands below. After `rds-bootstrap`, `install` probes node CPU metrics before creating a Hydra history and checks for conflicting autoscalers before activation. The receipt binds the profile and service groups, not the target percentages. On first creation it seeds two replicas **before** attaching each HPA. On interruption retain all receipts and worker checkpoints; the normal recovery rules still apply. A retry can attach a missing HPA to its marked Deployment. Subsequent installs patch stateless Pod templates without writing the replica count, wait serially for rollouts and require `ScalingActive` for each HPA. Do not use a generic `kubectl apply` on the elastic Deployment lists. The installer’s ability to accept different target percentages is not approval to change a [site baseline](../../docs/lifecycle.md#offline-change-review), history, worker deployment or evaluator.

Use `status` and `kubectl --context "$cluster" -n hydra-fleet get hpa -o wide`. Check current metrics, each target, ready listeners and actual placement across zones. Do not infer application progress from CPU utilization.

## Builder pools and cost ceilings

This recipe requires at least **two** logical workers and a combined `max_nodes` of at least **two**. A single two-slot pool capped at one node cannot run both workers because they must use different hosts. Neither the cap nor an installed placement guarantees available capacity or zone spread.

Use [`example.tfvars.json`](example.tfvars.json) for a **new** fleet. It has two `steady` On-Demand slots and two `burst` Spot slots, all cold at idle. Each slot has one stable claimant, one operation, one DNS Service and a `Recreate` Deployment with **zero or one** Pod. The elected Hydra scaler activates those Deployments. The [Cluster Autoscaler](autoscaler-values.json) changes the physical size of each EKS managed node group. A pool label and taint constrain placement; required hostname anti-affinity prevents sharing a builder node. These are different controls:

- `worker_slots` defines the installed logical roster. Choose **2–32 total** before bootstrapping. Pool names and numeric `id` values (unique, 1–999) must remain stable. Slots are numbered from one within each pool; placement order is by ID then slot, not map order. `status` lists their claimants. Do not add slots, change IDs or rename pools. The installer does not resize an installed roster. Check **before** applying infrastructure: installer rejection cannot undo an EKS group replacement.
- `min_nodes` and `max_nodes` bound physical capacity; `warm_workers` keeps the first slots active even without work. The expected idle node count is `max(min_nodes, warm_workers)`. Both baselines can be zero. A node minimum alone does not start any worker. `1 <= max_nodes <= worker_slots`; if slots outnumber nodes, activation can queue behind other workers until they retire. Keep `warm_workers < max_nodes` in that case. To saturate the roster, use one node per slot. Drain work before shrinking groups; do not manually edit Deployment replicas.
- Set `capacity_type` to `ON_DEMAND` or `SPOT`, `instance_types` to x86_64 types of equal vCPU and memory size per pool, and optionally `zone_indexes` to a subset of `[0, 1]` (both by default). At least one On-Demand pool must span both private subnets. Subnet eligibility is not evidence of available capacity in either AZ. Autoscaler discovery and scale-from-zero tags are generated per group.

Review `builder_budget` in the **plan**, per capacity type, before applying. The example caps steady-state builder demand at **2 On-Demand + 2 Spot instances and 400 GiB of root disks** at the 100 GiB default. The [load fixture](load.tfvars.json) doubles those caps to **4 + 4 and 800 GiB**. For that new installation, add `-var-file="$(realpath examples/eks-fleet/load.tfvars.json)"` **after** the deployment variable file on the `plan` command and use the same override on subsequent plans and destroy. Multiply each pool's cap by the applicable regional rate and hours, plus storage. These limits exclude the two service nodes and their 200 GiB of disks, managed upgrade surge, Multi-AZ RDS, NAT, EKS fees and persistent data. They are not a dollar limit.

## Provision and install

Run Bash from the matching Recipes repository root inside `nix develop` (OpenTofu, AWS CLI, `skopeo`, `kubectl`, `psql` and `jq`). Build both images on a trusted **x86_64-linux** Nix builder; the package names below are exported for that system. Run each phase separately and stop on error. Arrange access **before** provisioning:

- Replace the sample name, `eks_admin_principal_arn` and `eks_admin_cidrs`. The specified principal gets cluster admin, not automatically the cluster creator. Use private connectivity (omit `eks_admin_cidrs` or use `[]`); a nonempty list enables a public API endpoint and needs explicit authorization for those trusted source CIDRs. Protect the namespace: builders are privileged, and creating Pods or running `exec` can expose credentials.
- Separate infrastructure provisioning from operator rights: read the selected state, describe the cluster, push ECR images and temporarily read the RDS administrator Secret for bootstrap. For signature verification the **operator** needs independent [cache read permission](../../modules/terraform/binary-cache/main.tf) (`s3:GetBucketLocation`, `s3:ListBucket`, `s3:GetObject` on the appropriate bucket and objects). Pod Identity for the worker and recovery helper does not grant this. Arrange a private [observer route](#verify-settlement) and approved database audit access separately.
- The sample uses `kubectl` port-forwarding. For optional internal HTTPS choose both `hydra_hostname` and `certificate_arn` **before** planning. Use an issued ACM certificate for that hostname in the same AWS account, region and partition as the ALB. Restrict clients independently, including inside the VPC: `install` can create a reachable ALB before DNS publication. Do not let old clients or retries reach the cluster.

**Choose the infrastructure state and operator state separately.** The [operator](../../scripts/deploy-eks-fleet.sh) reads `tofu -chdir="$cluster_root" output -json eks_fleet` from the currently selected backend and workspace on **every** command. Without `--root` it defaults to `examples/eks-fleet` relative to the current directory. `aws.json` is just a snapshot for the shell commands below. `--state-dir "$fleet"` selects the private operator files, not OpenTofu state or a cluster. Its default is `.aws-local/eks-fleet`. Verify the account, region, backend, workspace, cluster/context and writer before continuing. Choose a fresh absolute `$fleet` outside the checkout. Protect plans, credentials, kubeconfig, digests and receipts; retain encrypted backups independently at each boundary.

- **Independent OpenTofu caller:** substitute the absolute [caller root](../../docs/tofu-aws.md) containing `main.tf` for `cluster_root` below. Re-export `eks_fleet` and `builder_budget` unchanged. Use that root for every plan, operator command, [DNS observation](dns/README.md) and teardown. Never select the child module or rebind a standalone state.
- **Custom workload:** set `site` to the absolute path of the clean, locked consumer checkout. Use `nix run "$site#kubernetes" --` instead of the stock `deploy-eks-fleet` invocation **everywhere**, including bootstrap, status, inspection and recovery. Keep `--root` and `--state-dir` before the command. For the two builds use `"$site#controller-image"` (portable even on EKS) and `"$site#worker-image"` respectively; keep the archive formats shown. EKS takes neither `--cloud` nor `--cache-image`. Do not put the site workload in OpenTofu outputs.

```sh
umask 077
set -eo pipefail
cluster_root=$(realpath examples/eks-fleet)  # standalone; substitute the caller root otherwise
fleet=/private/new-eks-fleet
[[ ! -e "$fleet" && ! -L "$fleet" ]] || exit 1
install -d -m 0700 "$fleet"
cp examples/eks-fleet/example.tfvars.json "$fleet/deployment.tfvars.json"
"${EDITOR:-vi}" "$fleet/deployment.tfvars.json"

# Optional: configure an isolated backend using backend.s3.tf.example.
tofu -chdir="$cluster_root" init
# Select and verify the intended workspace before planning.
tofu -chdir="$cluster_root" workspace show
tofu -chdir="$cluster_root" plan -var-file="$fleet/deployment.tfvars.json" -out="$fleet/deployment.tfplan"
tofu -chdir="$cluster_root" show "$fleet/deployment.tfplan"
```

Review the saved plan and costs before authorizing `apply`. Use clean reviewed sources and unique image tags. Record both Git revisions and locks for a site. Push both images and preserve their **distinct registry manifest digests**, not tags or archive hashes. Verify the role of each digest against the archive you published: `--image` is the controller and `--worker-image` is the sandboxed builder. The installer rejects duplicate digests; it cannot tell whether an operator swapped two different digests. Never put real credentials under version control or use a Nix path input that includes private state.

```sh
tofu -chdir="$cluster_root" apply "$fleet/deployment.tfplan" || exit 1
tofu -chdir="$cluster_root" output -json eks_fleet > "$fleet/aws.json"

AWS_REGION="$(jq -er .region "$fleet/aws.json")"
export AWS_REGION KUBECONFIG="$fleet/kubeconfig"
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

Verify the account, selected cluster, TLS writer and both pushed digests against the new deployment. Supply the independently verified RDS CA bundle in `$fleet/ca.pem` before the next command; otherwise the operator downloads it. **`rds-bootstrap` writes first**: it creates the namespace, waits for its default ServiceAccount, then creates four application logins and **all seven PostgreSQL databases** and verifies the logins. It is not a dry run. Bootstrap once. Withdraw temporary Secret access **even on failure** and verify cleanup of the `hydra-rds-bootstrap` Pod and `hydra-rds-bootstrap-tmp` Secret. Only on success generate the artifact signing key once and back up the private files off-host. If bootstrap was interrupted, preserve the password files, reconcile all roles, grants, databases and temporary credentials with the DBA; do not rerun it blindly.

```sh
nix run .#deploy-eks-fleet -- --context "$cluster" --root "$cluster_root" --state-dir "$fleet" rds-bootstrap \
  --image "$repo@$(cat "$fleet/control.digest")"

(umask 077; set -o noclobber; nix --extra-experimental-features nix-command key generate-secret --key-name "$cluster-1" > "$fleet/signing-key")
nix --extra-experimental-features nix-command key convert-secret-to-public < "$fleet/signing-key" > "$fleet/signing-key.pub"
```

`install` now writes Hydra state into those databases. For external staging include both [staging options](#service-capacity). The command below also starts runtime services. An optional pause **on the first install only** is described under [staged bootstrap](#staged-bootstrap); decide before running.

```sh
nix run .#deploy-eks-fleet -- --context "$cluster" --root "$cluster_root" --state-dir "$fleet" install \
  --image "$repo@$(cat "$fleet/control.digest")" \
  --worker-image "$repo@$(cat "$fleet/worker.digest")" \
  --signing-key "$fleet/signing-key"
```

### Helm release ownership

The installer invokes Helm 4 with the [chart from the locked Hydra revision](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/helm/hydra-grouped/README.md). It installs the network first, then individual services and, where configured, separate `-scale` releases after their targets are ready. It checks history, revision, manifest, live ownership and rollout separately. An HPA becoming active does not mean the requested Pods are ready. The same process applies to AKS and GKE. The controller image includes the workload sources. Publishing either image does not provision Hydra state.

Use a dedicated namespace and context with permission for Helm release storage and reads. Permit the privileged worker only on reviewed, isolated builder nodes. Protect release Secrets: they contain public runtime configuration including schedule receipts and worker UIDs, **not** private keys, database passwords or the independent operator journal. Keep immutable ConfigMaps from prior releases until all references can be excluded. A pending, unknown, ambiguous or failed release requires reconciliation. Never force, uninstall, roll back, reset history or take ownership as a retry. A missing scaler requires the original release, retained configuration and independently pinned live workers. A missing HPA requires its verified release and surviving target.

### Reinstall, upgrade and restore

**No in-place upgrade.** Keep `database.started` and `database.complete` together. They bind the UID returned by namespace creation, writer, cluster, endpoint and, for a site, the packaged `workload`. Commands other than status and fresh bootstrap require these receipts and the original active namespace; never create them from a later lookup. Exclude concurrent changes to the namespace throughout deployment. For historical installations see [support](../../docs/support.md). A restore needs the original installation, not just matching cluster or jobset names. Verify the database backups, keys, receipts and [worker checkpoints](#receipts-and-worker-checkpoints) independently. Never run fresh bootstrap over a restore.

### Staged bootstrap

**Optional pause before activation:** append `--stop-after-roster` to the first `install` on a fresh, fenced namespace with no Helm history, Deployments or worker checkpoint. The databases already exist. This still provisions journals and both lanes, writes immutable Secrets and completes the receipt and roster witnesses using helper Pods. It returns before runtime Deployments, charts, Ingress or workers. Keep writers fenced, verify the intent, UID, completion and unused group, back up the files, then repeat the identical install without the pause to activate. Never try to pause a running fleet this way.

Use the staged control image built above. Before creating the temporary setup Secret, `install` checks worker bindings and existing writers; a fresh install also requires the credential-free `sources-v2 bootstrap-staged-v1` capability. It [checks](deploy.sh) for separate `a.nix` and `b.nix` sources in one store directory with the expected evaluator arguments. For a site, both `rds-bootstrap` (after namespace creation, before reading the admin Secret) and `install` require portable image capability and the exact packaged directory and arguments. This does not establish worker image provenance. Use matching, trusted digests for both images.

Use one installer at a time. Keep an encrypted backup of the **whole** state directory outside the workstation, together with any separately supplied signing key and external staging credentials. Retain the image digests, database backups and the deployment revision. Never commit these files. For a verified, completed installation only, restore the original directory and run **only** `install` with the original images, keys and staging options. Do not generate credentials again. For partial state follow the receipt boundaries below.

- Exclude concurrent operators, Pod replacement and namespace changes throughout installation and recovery. A name collision stops creation. A failed probe, attach or log transfer may leave a temporary Pod; inspect its UID and the independent operation records before separately authorized cleanup. Do not delete or replay a writer.
- `install` checks the candidate image's source paths, the four database Secrets and the cache/staging keys. A short-lived helper reads the seven PostgreSQL databases using the original service files. It compares both receipts against live journal authorities, jobset allocations, ledger policies, ordered placements, resource limits and shared history **before** applying workloads, charts or permanent Secrets. The helper uses the pinned public `fleet-inspect.sql` interface. It is not a lock against other installers or database restores.
- A fresh installation requires no existing Deployments in the namespace and no Hydra schemas in the seven databases. Provisioning before `fleet-receipts.pending.json` is **not** automatically resumable. If schemas exist without the pending or completed record, stop and restore or reconcile. Deleting the local record is not a reset. Keep a single trusted operator; do not run two installers or restore a database during installation.
- **Setup:** `hydra-fleet-bootstrap-a` provisions both physical journals and A. An independent read through the temporary application services (not the later `hydra_observer` login) must confirm A's endpoint, policy, group and history, empty work, and a fresh B before `hydra-fleet-bootstrap-b` may attach. A full check follows. Back up `fleet-bootstrap-a.started`, `fleet-bootstrap-b.started` and `fleet-bootstrap.complete` together with the receipts. The completion file binds the two intents and full v2 record to the observed Pod UIDs and commands. A pending or completed receipt alone is not permission to repeat a writer.
- **If setup stops:** preserve both named Pods and all operator files. Do **not** delete a writer or resend setup. A failed or unknown result, a missing receipt after an intent, or conflicting live evidence requires reconciliation. A completed Pod can eventually be garbage-collected; any remaining one must agree with the recorded evidence. A leftover roster Pod must also be the successful command matching the original roster intent. The operator trusts a complete backup and exclusive access to the namespace. If the original writer Pods have been collected, the original bootstrap files are still mandatory. A receipt alone cannot substitute for those files.
- **Rosters:** while the installation record is pending, use the original bootstrap image even if Kubernetes already collected both writer Pods. Retain `fleet-roster.started`, `fleet-roster.uid` and `fleet-roster.complete` with the pending or completed receipt. The [installer](installation.sh) checks that neither ledger already contains even a partial roster before saving an intent and issuing the six table-creation commands once. It uses one create-only `hydra-fleet-roster` Pod per namespace. Its name must not depend on the requested image or payload: an earlier writer may still be running without visible tables. Before attaching stdin, the operator persists the UID from creation. The writer compares it to its own Downward API UID before passing input to Hydra. Recovery requires the same physical UID as well as the same logical command. A lost create response or missing UID requires independent reconciliation, not a lookup by name. The Pod records the input and observed scope digests in its termination message after all six commands. A retry with the same pending record, image and inputs requires this successful original helper and matching live scopes, or an already verified completion checkpoint. It must not run the write again. Only then can it rename `fleet-receipts.pending.json` to `fleet-receipts.json` and clean up the helper. Completed reinstalls compare the live scopes to the saved witness.
- **If interrupted:** preserve the named `hydra-fleet-roster` Pod and all operator files. A missing, failed, truncated or inconsistent receipt, unconfirmed start or partial installation requires operator investigation and consistent backups, **not** a blind retry or manual DDL. The namespace and operator files are trusted; a Pod name or local digest is not outside attestation. After confirming there is no concurrent installer, reconcile and remove only the verified leftover temporary `hydra-postgres-bootstrap` Secret before an authorized retry. This Secret is not the write receipt.

### Receipts and worker checkpoints

- The **EKS version 2** file format is distinct from the PostgreSQL registration stream. Reinstall and new submissions require the original version 2 record, bootstrap intents and proof, the Hydra revision and both image digests, and all three roster files. Compare `bindings.release` with the independently retained role digests. On a site also compare `bindings.workload` with the original identity and `sources` with both original paths and arguments; stock omits the workload binding. An older file is not upgraded or adopted. Historical `recover-cache` can still use an original compatible receipt without the signer or write witnesses. Compare the cluster endpoint, database writer, region, cache, keys, sources, receipts, authorities and successors to independent records. Do not edit, adopt or reconstruct a receipt from current observations.
- **Evaluation capacity:** keep the installed limits. Even a successful delivery can leave both assignments charged. Check [evaluation recovery and release](../../docs/architecture.md#evaluation-recovery-and-release) for the separate proof requirements. Single-process Iets (`--workers 1 --max-memory-size 0`) avoids timing-dependent report differences on replay. This disables process recycling, **not** the Pod memory limit.
- The **worker checkpoint**, `worker-deployments.json`, pins the Kubernetes **Deployment** UIDs by logical worker name. Back it up alongside `fleet-receipts.json`. It is written after worker creation and before scaler installation. If the scaler is lost but the workers and checkpoint agree, rerun `install`. If worker creation stopped partway or the checkpoint is missing, stop and reconcile. Even a matching live scaler cannot replace the original checkpoint. A new **Pod** UID after idle retirement is normal and does not change the Deployment UID.
- An unchanged worker template does not disturb running Pods. The installer compares API-defaulted templates and preserves Deployment UIDs, replica counts and the scaler's activation labels. Any permitted worker template maintenance requires zero desired and observed replicas and no remaining worker Pods. Pause new submissions and drain through Hydra first. This is not permission to substitute a different controller, worker digest or Hydra revision. Do not force `kubectl scale` or delete a worker Deployment. A worker UID that disagrees with the saved record or scaler requires lifecycle recovery, not reinstallation.

The fixed and elastic profiles both wait for one service Deployment to roll out before updating the next. The installer can correct replica drift on fixed stateless services only. After enabling an HPA, it waits for the resulting rollout as well as `ScalingActive`. Neither profile updates an existing evaluator template: a changed listener requires separate fenced maintenance. An unsuccessful or unconfirmed helper exit invalidates its log, even when the log looks complete.

### Database credentials

`fsGroup` can make a projected Secret group-readable. Non-root service Pods use a [non-root init container](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/kubernetes/private-postgres.nix) to copy the service file and CA into a memory-backed volume with mode `0400`, mounted read-only for the client. The [privileged worker](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/kubernetes/builders.nix) and [root recovery helper](helper.sh) instead mount database Secrets directly, read-only with mode `0400`. The recovery helper mounts only the [pinned receiver login](../../docs/cloud-reader.md) for PostgreSQL; a read-only cache role does not restrict database permissions. Trust the exact image and restrict Pod creation and Secret access. Plan controlled Pod replacement for credential changes; do not weaken file permissions or TLS validation.

`rds-bootstrap` creates four private password files (64 hexadecimal characters **without** a final newline). `install` does not generate replacement passwords and rejects immutable database Secrets that disagree with rendered service files. Restore missing files, not a new set of credentials.

## Observe a burst and run live AWS drills

These actions create work or affect infrastructure. Use only on a separately authorized installation.

[`smoke`](smoke.py) generates random IDs for **new work**. It is not a retry tool. Record stderr (the IDs before submission) and stdout securely. On a lost response reconcile the original lane, token and `force: false` with the same history; never rerun a burst to identify prior work. The [gateway proxy](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/kubernetes/control-plane.nix) forwards TCP; enforce the caller and history boundary externally.

```sh
# Inspect fleet health, worker Pod UIDs, and aggregate and per-jobset readiness
nix run .#deploy-eks-fleet -- --context "$cluster" --root "$cluster_root" --state-dir "$fleet" status
```

**Before submitting either smoke mode**, use the original state directory, including `worker-deployments.json`. The operator derives the public key **before** either trigger, matches it with the recorded cache key and compares the cluster, endpoint, region, writer and bucket with OpenTofu output. It checks both lane receipts and the [installation fingerprint](config.nix), refuses a conflicting pending install and verifies the saved Deployment UIDs, history and scope against Kubernetes. Keep the roster intent, Pod UID and completion for those **exact file bytes**. Do not reformat a backup. A missing witness, replaced worker or changed signing key requires investigation, not another burst. The operator renders the original roles again and compares live templates after server-side defaulting, rollout progress, immutable ConfigMaps and Helm release history. It needs permission for Deployment patch dry-runs and `exec` in the coordinator to read both ledger scopes using `observe-fleet roster`. It never repairs drift during smoke. These samples are not an atomic snapshot, a full seven-database audit, proof of image provenance or verification of a supplied `--url`.

`smoke` uses the installation worker check (original UIDs, matching claimant labels on the Deployment, selector and Pod template, unpaused `Recreate` strategy and any live scaler configuration). It also checks cache service account annotations, pool counts, schedulable Ready builder nodes and idle worker baselines, requires `hydra.io/registration=registration-v2` on all gateway Pods and at least one non-terminating Ready gateway. It submits **two** jobs, not one per slot. Verify any `--url` independently. Don't change the fleet during the check. This is not a saturation test.

**Before the following command**, provision the [separate database reader](../../docs/cloud-reader.md) once, preserve its original immutable Secret UID in `receiver.uid` and verify the read-only S3 Pod Identity. Do not give the reader the signing key. Check [cold recovery](#cold-recovery) prerequisites first.

```sh
# Resolve each trigger's run ID and epoch, verify signatures and exact replay.
# Include --image to recover each recorded output into a separate cold store.
nix run .#deploy-eks-fleet -- --context "$cluster" --root "$cluster_root" --state-dir "$fleet" smoke --signing-key "$fleet/signing-key" \
  --image "$repo@$(cat "$fleet/control.digest")"
```

### Cold recovery

Both `smoke --image` and `recover-cache` require that [separate read-only database login](../../docs/cloud-reader.md). Back up `receiver.uid` with your installer state. The operator requires the original controller image and mounts `hydra-postgres-receiver`, never the controller’s application login. Use the original revision, controller digest, site and signing public key even for a historical read. If those bindings are missing, do not guess them; use the original installation’s reviewed procedure.

Omitting `--image` intentionally skips the cold-recovery step of `smoke`; an explicitly empty or repeated image is an error. `recover-cache` and `smoke --image` check the saved lane names, grouped mode, routing fields, shared service file, scope, destination and wire history **before** recovery or burst submission. This is a local consistency check, not proof of a live binding or a substitute for installer verification. The [reader](smoke.py) expects a successful helper exit and one unambiguous cold confirmation with a store path, NAR hash and size, closure digest and matching receiver, registry directory and history. `smoke --image` additionally checks both paths against the selected builds and requires **two distinct realization request IDs**, not two attempts at the same request. Keep these identifiers as decimal strings. Neither a partial response nor a failed second helper yields a successful pair. The issuer verifies the trigger, winning result and signature. The operator checks the response, not an independent database snapshot. A lost response is not evidence that the helper did nothing. Reuse the original trigger for read-only recovery.

Standalone `recover-cache` is a historical read, not submission approval. Database and cache access are read-only, **Kubernetes is not**: authorize creation, attachment and removal of the temporary `hydra-cache-recover` Pod. Exclude concurrent helpers and namespace changes, including across `smoke --image`. An occupied name or an ambiguous operation requires independent investigation; never delete a Pod just to free the name.

Historical recovery needs the original `database.started` and `database.complete`, active namespace UID, `receiver.uid`, reader ServiceAccount, `fleet-receipts.json` with both receipts and release bindings, matching root and operator, public key and access to the history and cache. A site also requires the v2 workload and source bindings. It does not need the signer, bootstrap writer proofs, roster files or worker UIDs. Preserve those proofs for the installation; never reconstruct a missing binding.

For an existing successful request, use the original lane and ID. First compare `signing-key.pub` with the independently retained public key. This does not re-submit the request. Repeat for lane `b` with **its own** trigger. Unlike paired smoke, these separate reads cannot compare the two requests or expected paths for you. Require distinct requests and compare each `path`, `narHash`, `narSize`, `closureSha256` and decoded `reference` with independent records. Match `reference.key` (`published-HISTORY-REQUEST-GENERATION-ASSIGNMENT`) to the winner. A request ID is not a parent run ID; `winning` names an operation, not the assignment number.

```sh
# Cold S3 recovery using read-only hydra-cache-reader Pod Identity
nix run .#deploy-eks-fleet -- --context "$cluster" --root "$cluster_root" --state-dir "$fleet" recover-cache \
  --image "$repo@$(cat "$fleet/control.digest")" \
  --lane a --trigger-id "<TRIGGER_ID>" \
  --signing-public-key "$(cat "$fleet/signing-key.pub")"
```

### Verify settlement

**A cold signature check and idle nodes are not settlement.** Fence all client writes and redrive, let accepted work finish, then quiesce writers. Preserve operator-only read access to the gateway and coordinator. Keep the original receipts and an independent log of every intent and result, including the two smoke submissions. Reconcile uncertain replies first. Recheck each saved trigger body with `POST /api/v1/jobsets/<project>/<lane>/trigger/lookup` (HTTP 200, `replayed: true`, not submission's 202). Require the original epoch string and run ID; read `GET /api/v1/jobsets/<project>/<lane>/runs/<epoch>/<runId>`, never the latest. Require the installed project and lane, successful evaluation and exactly one successful build matching the ordered selection and expected output path. Use [inspect-assignment](#inspect-an-assignment) to match the original trigger, invocation, request and winning assignment against the [cold receipt](#cold-recovery). Any failed, missing or additional registration blocks cutover or teardown.

EKS does not install the EC2 observer automatically. Arrange a DBA-authorized audit **after the roster exists**, either on the fenced writer or on an independently verified, isolated, consistent restore of all seven databases at that boundary. The restore must not serve applications. Use the same [owner-provisioned observer](../../docs/ec2.md#observer-provisioning) as EC2. This is **separately authorized DDL**, once, not part of the read below. Don't assume the bootstrap login has these privileges, change application ownership or grant the observer access to raw requests, reports or results. Verify owners, definitions and grants before use.

On a trusted Linux audit host, prepare a private mode-0600 libpq file `/private/audit/observer.conf` outside the checkout, with one section per database below, matching `dbname`, verified host, `port=5432`, `user=hydra_observer`, protected authentication, `sslmode=verify-full` and the trusted CA. Verify the same writer, history and roster independently. Use the [native seven-service reader](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/postgres/README.md) from the matching clean Recipes checkout, not a running installer’s credentials. The setup binary isn't in `nix develop`; use only its read-only `--inspect-fleet` mode. Bound the whole operation separately. Collect **one** complete report before checking it:

```sh
(
  set -euo pipefail
  setup=$(nix build --no-update-lock-file --no-link --print-out-paths --impure --expr '
    let recipes = builtins.getFlake ("git+file://" + toString ./.);
    in recipes.inputs.hydra.packages.${builtins.currentSystem}.hydra-managed-warm-setup-postgres')
  report=$("$setup/bin/hydra-managed-warm-setup-postgres" --inspect-fleet /private/audit/observer.conf)
  jq -ces '
    ["journal_a","journal_b","ledger_a","ledger_b","managed","source_a","source_b"] as $names |
    if length == 1 and (.[0] | keys) == $names and (.[0] | to_entries | all(.[];
       .key == .value.installation.db and
       (.value.balances == (if (.key == "managed" or (.key | startswith("ledger_")))
         then {unfinished:0, held:0, unpaired:0} else {} end)) and
       (.value.delivery | .format == 7 and .invalid == 0 and (.tokens | type == "array"))))
    then .[0] else error("incomplete or unsettled fleet") end' <<< "$report"
)
```

Require successful exit and compare all seven installation identities, journal authorities and roster scopes against independently saved originals. Require every prior progress fact and directory entry: revisions are decimal strings; reject regressions or a different digest at the same revision. Do not accept a swapped pair of lanes just because they are internally consistent. **Then compare** `[identity, enrollment, selection, pages, extra]` tokens by identity, not just count. For shared evaluation with no transfers:

- Each saved invocation's identity is the SHA-256 of its decimal text without a newline. Require exactly these identities in each lane's source and ledger, matching enrollment digests and no overlap between lanes. Reject duplicates, missing digests or extras.
- `managed` must contain exactly the union, matching each ledger's selection digest. `journal_a` must contain that same union with matching pages and sealed attempt zero (`extra` starts with `[0,true]`). Both ledgers have null `extra`; `journal_b` must be empty.

A transfer needs a separate [winner, prefix and predecessor retirement audit](../../docs/ec2.md#release-audit) and [independent release proof](../../docs/architecture.md#evaluation-recovery-and-release); do not waive an unmatched journal.

Repeat the evidence reads under the fence and compare with independently retained results. Reads across seven databases are not a single snapshot or protection against rollback. If identity, release, delivery or recovery cannot be established, keep the fleet fenced and preserve the evidence.

### Open traffic

For optional HTTPS, follow the [separate DNS root](./dns/README.md) only after verifying the expected Ingress and ALB. Review its plan against its own isolated state. Check private DNS, certificate and target health. Use `status --url https://HOSTNAME` over the intended route instead of a local `--port` forward. Require `ready: true` from `/api/v1/ready` **and** `/api/v1/jobsets/<project>/a/ready` and `/api/v1/jobsets/<project>/b/ready` for the installed project. The aggregate endpoint can succeed with only one lane. Test an authorized caller's exact replay and repeat recovery and settlement for any new work before admitting general traffic. Otherwise keep access private through the verified cluster context. The ALB routes the `/api/v1/` prefix, **not** the EC2 guard. Independently authenticate callers and restrict routes, projects, methods and history before exposing it. DNS is not authentication or a submission fence.

### Inspect an assignment

**Read-only.** Use the original lane and trigger, not the latest run. The [operator](../../scripts/deploy-eks-fleet.sh) runs the scheduler in an existing coordinator via `kubectl exec`. It invokes `inspect-assignment-managed-warm-group` with the installed lane schedule and trigger. It uses the mounted control login, not an independent identity. For these dedicated jobsets, `--single-selection` requires the same registration before and after one managed-ledger read, checking the project, lane and trigger and refusing extra bindings or generations. If inspection fails, stop. Never retry without this guard.

```sh
nix run .#deploy-eks-fleet -- --context "$cluster" --root "$cluster_root" --state-dir "$fleet" inspect-assignment \
  --lane b --trigger-id "<TRIGGER_ID>"
```

The [adapter](assignment.py) verifies the project, removes it from the output and reports the jobset as `lane`. Record the verified project separately. Compare `invocation` and `request` as strings against the original run and realization. Check `winning` against `assignments`, including the operation, hold, claimant, launch, actor and quiet evidence. A refusal has `assignment: null`. `occupied` lists all charged claimants in the snapshot. A pending request without a hold is not evidence of worker loss.

**On a stall or uncertain result**, fence submissions, retries and redrive. Preserve charges, receipts and the original actor’s Pod UID. A read is not a lock; neither a timeout, missing Pod nor replacement UID proves termination. Treat a worker as lost only with independent proof of termination for that exact actor. Recovery requires separate authorization. The operator does not retire or reassign grants. Do not bypass it, edit the ledger or resubmit the trigger. Keep the fleet fenced until [settlement](#verify-settlement) and [signed recovery](#cold-recovery) are verified.

### Separate failure drills

On a separately approved disposable deployment with verified backups, rehearse RDS Multi-AZ promotion, loss of a coordinator or worker and an AZ outage. Record accepted work on **both** lanes first. After recovery check the original handles, winning assignments, signed outputs, release and new work. Neither a successful `smoke` nor [local test results](../../docs/testing.md) establish provider failover.

## Teardown

Only for separately authorized teardown: fence every caller, retries and external writers, let outstanding work drain, [verify settlement](#verify-settlement) and [recover the signed outputs](#cold-recovery). Preserve the histories, receipts, assignment and release evidence, trusted keys, operator state and database/cache backups off-host. Resolve uncertain writes and charges before stopping publishers. Returning to the configured idle baseline alone does not establish settlement.

1. If enabled, [review and destroy the separate DNS alias first](./dns/README.md), while the exact ALB is still discoverable. Verify the private zone has no unexpected records. Then remove the matching `gateway` Ingress while the AWS Load Balancer Controller is running and confirm ALB cleanup. A missing or replaced target requires reconciliation, not an unverified deletion.
2. Check retention requirements before emptying ECR and all S3 object versions and delete markers. Do not remove an archive, image or cache that another history still needs.
3. Save a destroy plan privately in the original backend and workspace, with the original inputs. For the load profile, also pass the [same load override](#builder-pools-and-cost-ceilings) after the deployment file.

```sh
tofu -chdir="$cluster_root" plan -destroy -input=false -var-file="$fleet/deployment.tfvars.json" -out="$fleet/teardown.tfplan"
tofu -chdir="$cluster_root" show "$fleet/teardown.tfplan"
```

Review the RDS final snapshot and other retained resources separately. Destruction requires separate approval of **that saved plan**. A new `tofu destroy` computes a different plan; if the inputs, state or resources change, replan and obtain fresh approval.
