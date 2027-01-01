# How a grouped Hydra fleet works

The [grouped recipes on AWS, Azure and Google Cloud](../README.md#choose-a-recipe) answer the same question: **if a machine disappears, which work can another machine safely do?** A gateway can look up another gateway's registration. A listener can serve another listener's committed reports. A worker cannot take over another worker's claim just because the old one stopped answering.

Check [release status and compatibility](support.md) first. Use the [EC2](ec2.md), [EKS](../examples/eks-fleet/README.md) or [Azure and Google Cloud](cloud-fleet.md) installation guide for commands.

## Deployment boundaries

```mermaid
flowchart TB
    subgraph vm[Grouped NixOS VMs]
        lb[Private load balancer] --> c[Three systemd controllers]
        c --> e[Four listeners on separate hosts]
        c --> w[Worker slots on independent hosts]
    end
    subgraph k8s[Grouped Kubernetes]
        svc[Gateway Service] --> g[Gateway Pods]
        q[Coordinator Pods] --> j[Listeners behind two Services]
        q --> b[On-Demand and Spot worker Deployments]
    end
    c --> db[(PostgreSQL writer)]
    e --> db
    w --> db
    g --> db
    q --> db
    j --> db
    b --> db
    w --> cache[Private signed binary cache]
    b --> cache
    cache --> r[Independent cold receiver]
```

These are alternatives, **not** two writers for one installation. Each fleet owns its databases and cache. NixOS HA operates its own Patroni writer and always-on workers. Managed VMs elect one capacity supervisor to change worker power. On Kubernetes, Hydra changes the number of builder Pods; the cluster autoscaler supplies nodes. See [what scales](#what-scales).

## Workload and installation identity

The [site factory](../nix/site.nix) turns one [trusted consumer configuration](consumer.md#define-the-workload) into a public workload identity, matching applications and per-role packages. OpenTofu supplies infrastructure and endpoint information, **not** job definitions. Use the same Recipes revision and lock for both. The stock apps are not interchangeable with the consumer's apps.

| Binding | Stock | Catalog consumer |
| --- | --- | --- |
| Project and physical jobsets | `demo/a`, `demo/b` | `catalog/a`, `catalog/b` |
| Logical jobs | A, B | `manual → a`, `index → b` |
| Staging attribute → selected attribute | `ci.job → ci.job` | `ci.job → release.artifact` via Iets |
| Output names | `hydra-fleet-a`, `hydra-fleet-b` | `catalog-manual`, `catalog-index` |
| Evaluation admission limits | 4, 4 | 2, 3 |

The selected output is `out`. The two immutable source files, their declared dependencies, selection and limits must agree across the VM role, controller image, stage requests and recovered records. A logical name never determines an ordered slot implicitly. There is no arbitrary project count, per-lane selection or live rebinding at this pin.

Keep three kinds of evidence separate: [source and artifact provenance](releases.md#private-site-manifest), original platform and application installation records, and [independent progress witnesses](ec2.md#progress-floor). Re-evaluating a flake can reproduce a package identity, not a lost roster seal. Even an unchanged installation and roster can describe an older backup.

## Follow one request

Suppose a client asks `demo/b` to build `ci.job` and loses its connection during submission.

1. **Register.** Before sending, the client saves the installation, jobset, opaque `triggerId` and Boolean `force`. The gateway records the intent in `source_b`. On an uncertain reply, first establish which history received the request. An exact retry against that history returns the registered run. A changed `force` conflicts. Never generate a replacement ID or search for the *latest* run to identify this one.
2. **Locate the run.** The [demo client](../modules/hydra/runner.py) requires HTTP 202 with a durable submission receipt. It posts the original body to the read-only `POST /api/v1/jobsets/demo/b/trigger/lookup` and requires HTTP 200, `replayed: true` and the identical epoch and run ID. It then reads `GET /api/v1/jobsets/demo/b/runs/<epoch>/<id>`. Preserve the epoch as a string. A missing or conflicting lookup is not permission to invent a new trigger. Keep the installation, lane, epoch and ID together; a different installation can assign the same number.
3. **Evaluate.** A reconciler observes the registration, reserves capacity on `ledger_b` and asks a listener in the shared primary pool to start the attempt. The producer evaluates B's Nix source. It commits an ordered sequence of reports to `journal_a`. The letter on the **journal** identifies a pool, not the originating jobset.
4. **Select.** The reconciler advances its saved position in the report stream. The [demo rule](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/model/spec.nix) selects `ci.job` and its `out` output. Delivery registers a *child*: a separate request to realize the selected derivation. Delivery can happen before the producer finishes the evaluation.
5. **Place and execute.** Both jobsets compete for the same build slots. The scheduler asks the HiGHS planner for placement. A plan is a proposal. The PostgreSQL grant, a matching live worker identity and a successful claim authorize execution. A cold worker may still need to start. Its Nix store is independent of every other worker's.
6. **Publish and verify.** Workers publish to private S3, [Blob Storage or Cloud Storage](cloud-fleet.md#prepare-the-signed-cache). The publisher's metadata and signer checks don't prove that another machine can fetch every byte. Recover the winning output on a clean reader with read-only storage access. The [VM receiver](../examples/ec2-receiver/README.md) and [EKS, AKS and GKE issuers](cloud-reader.md) use a restricted database login in addition to separate read-only storage access. Check assignment identity, recovered contents, terminal evaluation and resource release separately.

The two demo jobsets can produce the same outputs on many runs. Six receipts may describe six legitimate assignments but only two distinct paths. Conversely, a valid signature on one path says nothing about which request won.

## What the platforms share

The [VM inventory](../modules/ec2/inventory.nix) and [Kubernetes adapter](../examples/eks-fleet/config.nix) use one [Hydra model](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/model/README.md). `journalSlots` names the physical pools; `mkFleet` binds the [site policy](../modules/hydra/policy.nix) or [stock policy](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/model/spec.nix) to endpoints for setup and reconciliation. The [pinned Hydra packages](../flake.nix) supply the services, images, observer definitions and installer. These recipes use its split-login stages; they retain the transport intent and independent platform evidence.

- **VMs:** The site’s `lib.mkVmFleet deployment` (or stock `lib.mkStaticEc2` on AWS and `lib.mkCloudFleet` on Azure and Google) returns the inventory and configured fleet. The [systemd units](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/nixos-modules/grouped-fleet.nix) run the gateway, HiGHS planner, scheduler and A/B reconcilers on controllers, with evaluators and workers on separate hosts. A worker admission is tied to its invocation, not just the host.
- **Kubernetes:** The site’s `lib.mkKubernetes` binds its workload and portable controller. Stock `lib.eksFleet` defaults to paired routing and two slots. The [cluster operator](../scripts/deploy-eks-fleet.sh) supplies `sharedEvaluation` and `builderPools` to the [renderer](../examples/eks-fleet/manifests.nix). Bind `deploymentUids` by worker name, not position. Use `pgSecretControl` for the control Secret and the configured renderer’s `installationFingerprint` for either routing mode. Shared routing must bind the recovery authority too.

Both [VM](../modules/nixos/static-plan.nix) and [Kubernetes](../examples/eks-fleet/installation.sh) installers set up A before attaching B. The [public phase reader](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/observe.sh) asks Hydra to verify both journals, no work on A and fresh B source and ledger databases. Before the first roster write, even on a resumed pending installation, it requires both lanes to remain unused. It checks the existing physical identities instead of replaying a started writer. The [installation validator](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/model/installation.nix) checks A’s receipt against live state before the [configuration](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/model/fleet.nix) takes seven group bindings from it for B. The Kubernetes installer records intent before each create-only writer Pod. Keep [operator evidence](../examples/eks-fleet/README.md#staged-bootstrap) separately; never replay an uncertain setup.

Both adapters call `hydra-fleet-initialize install-rosters` with both lane configurations. Hydra validates both before writing and follows one [roster plan](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/model/roster-plan.json). For A, then B, install successors and selection without `managedSuccessorPolicy`, then the full roster with that policy. The plan is not an operator input or part of the history fingerprint. The [transport checks](../tests/contracts/actions.py) compare the public requests, not Hydra’s internal SQL or command order. They exercise loss of the VM roster reply; [the Pod checks](../tests/eks/roster-test.sh) require the original UID and receipt after interruption.

### Where the cloud recipes differ

The [nine grouped recipes](../README.md#choose-a-recipe) share the two-jobset policy and sample roles, **not identical provisioning or verified availability**. Compare the sample inputs, not the defaults when fields are omitted.

| Decision | AWS | Azure and Google Cloud |
| --- | --- | --- |
| VM fleet | The root creates networking; SSM transports SSH. EC2 exposes per-role machine and disk settings. | Use the [private network roots](cloud-fleet.md) or an existing network, a sealed image and [pinned SSH and disk identities](cloud-identities.md). Choose from [reviewed VM sizes and disks](cloud-scaling.md#machine-and-disk-choices); database nodes are fixed. Self-managed HA needs a controller per zone. |
| Managed VM delivery | An SQS event-source mapping invokes Lambda. | [Container Apps Jobs and Cloud Run Jobs](cloud-delivery.md) poll private queues on a schedule, or run the same puller on a separate VM. This is not event-driven Lambda invocation. |
| Cluster placement | EKS supports fixed or elastic services and configurable pools. Stock controllers use host Nix; custom controllers use Pod-local Nix. | AKS and GKE use Pod-local Nix, fixed or elastic services and [stable custom builder pools](cloud-scaling.md). Choose regular or Spot burst nodes, slots, warm floors, sizes and disks. AKS needs system nodes; GKE node floors need zonal headroom. |
| Private cluster ingress | ALB and a [separate DNS root](../examples/eks-fleet/dns/README.md). | Release the [internal TLS overlay and private DNS](cloud-ingress.md#aks-or-gke) separately; `site.ingress` is VM-only. |
| Signed cache | Native Nix S3 publication. | Blob Storage or Cloud Storage via the [experimental loopback adapter](cloud-fleet.md#prepare-the-signed-cache). Test writer and reader identities and token renewal independently. |

A plan checks resource configuration, a render checks the Kubernetes objects, and a node-free API trial can check Helm ownership. None tests effective cloud permissions, signed reads from provider storage, zone loss or scaling from zero. See the [release gates](cloud-fleet.md#release-gates) before drawing conclusions about live parity.

### Deploying the application

On a single trusted provisioning host, [the coordinated initializer](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/README.md) owns the local journal as well as the database calls. These cloud recipes **do not run that independent installer on top of the site workflow**. They use the same native service commands behind role-specific SSH checkpoints or create-only Kubernetes writers. Never combine evidence from the two workflows. The [Lean step policy](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/packages/control/queue/core/HydraQueue/Installation.lean) proves when issue, read and restore are permitted for the coordinator's modeled evidence. Neither that theorem nor a successful Helm deployment authenticates cloud identities, proves external quiescence or replaces an independent progress witness.

On Kubernetes, [the checked chart](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/helm/hydra-grouped/README.md) owns service configuration, network policy, RBAC, Services, fixed stateless Deployments and individual autoscalers. The [release adapter](../examples/eks-fleet/control-install.py) serializes upgrades and verifies both retained history and live ownership. The site installer retains ownership of the namespace, private credentials, writer Pods and initial Deployment UIDs. Evaluators cannot be replaced implicitly. Only the HPA or Hydra scaler can modify the respective managed replica counts after creation.

## Where the state lives

The seven databases normally share **one** PostgreSQL HA installation. They are separate authorization and transaction boundaries, not seven independent failure domains. The [bootstrap SQL](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/postgres/bootstrap-grouped.sql) separates application logins. Both installers run this same fresh-only script as `hydra_admin` on `postgres`. It holds the session lock through database creation, refuses occupied names, and reports `initialized` only after removing temporary role privileges. An exit code alone is not confirmation. Different stages can commit in different databases, so recovery cannot rely on a single status bit.

**Budget connections per physical primary, not per logical database.** Before installation or scaling, sum the peak sessions of all clients of that writer, including simultaneous old and new replicas during rollout, failover overlap, operators and monitors. Compare with the writer’s actual `max_connections` less reserved slots, provider overhead and a safety margin. For example, seven databases each needing 12 simultaneous sessions exceed a shared budget of 80, although each fits separately. Measure under load and verify on the failover target, not just in the plan. [Hydra’s native PostgreSQL pools](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/packages/substrates/sql/implementations/postgres-ffi/HydraSqlPostgresFfi/Pool.lean) are lazy, per process and service-file/service pair; their slot counts are neither measured usage nor a cap across processes. The distinction between planned and observed capacity is informed by [Rio Build’s deployment checks](https://github.com/lovesegfault/rio-build/blob/59e832144d67c1b1973272ef394ffc6ef2629f4b/xtask/src/k8s/eks/deploy.rs#L216-L264), Bernardo Meurer, Jörg Thalheim and the Rio Contributors.

| State | Durable evidence | What can change independently |
| --- | --- | --- |
| `source_a`, `source_b` | Accepted intent and run identity, one registry per jobset | Gateway process and request route |
| `ledger_a`, `ledger_b` | Evaluation reservations, charged operations, reconciliation position, selection and transfer evidence | Which reconciler visits the request |
| `journal_a`, `journal_b` | Protected authority, attempt start, ordered report bytes and final seal when present | Listener process serving committed observations |
| `managed` | Shared realization requests, worker directory, reservations, claims, results and release records | Planner, scheduler, elected controller and running worker population, subject to identity checks |
| Signed stores | Input derivations from trusted staging; published outputs and closures in the artifact cache | Which eligible worker fetches inputs or which receiver checks a result |
| Operator backup | Original installation receipts, policy, keys, trusted inventory and independent progress or roster witnesses | Administrative machine; not the identity of the installation |

`hydra_control` operates the registries, evaluation ledgers and shared execution database. `hydra_worker` has access to `managed`, not the journal databases. Each evaluator login is restricted to its own journal. The VM observer reads projections, not raw reports. The managed capacity login controls a distinct capacity record; it must not acquire application-role membership.

PostgreSQL failover can restore access to committed state. It doesn't move open transactions or tell a client whether its last write committed. A newly connected client must check the intended writer, compare the exact saved evidence and determine which steps remain. A syntactically valid receipt from a different history is not a backup.

## Routing by attempt, not jobset

A **jobset** describes what to evaluate. A **lane** is its registration and accounting context. An **authority** is the persistent identity of the journal trusted for an attempt. A **listener** accepts requests and reads reports. A **producer** actually runs the evaluation. Two listeners may trust the same authority without sharing process memory.

With `shared_evaluation = true`, the routing for the [demo lanes](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/model/spec.nix) is:

| Jobset | Demo invocation range | First attempt | Authorized successor only | Evaluation charges |
| --- | --- | --- | --- | --- |
| `demo/a` | 1–1000 | `journal_a` | `journal_b` | `ledger_a` |
| `demo/b` | 1001–2000 | `journal_a` | `journal_b` | `ledger_b` |

Both pools load both profiles. The [routing check](../tests/fleet/shared-routing.nix) verifies the two installed jobsets in shared and paired modes, including worker placement and successor identity. The installers and delivery audits do not support arbitrary multi-tenant installations.

The primary and recovery journals have distinct identities so that Hydra can authenticate a successor's work against the original prefix. The recovery pool is not an overflow pool. Losing the whole primary can block **both** jobsets. Do not route ordinary Starts to the recovery journal on a health-check failure.

In paired mode (`shared_evaluation = false`), A starts on A and can transfer to B; B starts on B and can transfer to A. Keep that mapping. In shared mode the two setup receipts can both name the primary, so the installation fingerprint separately binds both ordered physical authorities. `shared-v1` describes evaluator routing, **not** the registration stream. Neither a reinstall nor a [change of installation](support.md) reinterprets old attempts.

### Why PostgreSQL listeners?

These examples use [Hydra’s shared PostgreSQL journal](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/docs/manual/HydraDocs/Deployment/Evaluators.lean#L33-L40) so two machines can agree that an attempt has already begun. Provision a journal once. All its peers need the same protected identity, epoch, service binding, admission policy, executable, source inputs and profiles. A retry through a peer can return committed observations without launching another producer.

A journal is not a checkpoint of the evaluator's stack, heap or pending I/O. A lost producer can leave an open attempt with no reports, or an already selected child with no final seal. Restarting the listener only restores access. Distinguish a listener missing *before* Start from a crash *after* durable Begin.

### Why a shared pool still has separate limits

In the **stock** group each originating ledger admits up to **four logical CPU units**. Site configuration sets the limits independently at initial provisioning. Each attempt demands one. A successor charges the original ledger too, so takeover needs headroom. An older B ledger with a one-unit limit cannot fund overlap. These units are not physical cores, Pod requests or a count of listeners.

If A holds four units while B is idle, a fifth A request waits even though B could start. Raising both limits to eight could admit sixteen; it does not implement a shared budget.

## Scheduling and worker identity

The [slot inventory](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/model/spec.nix) binds each slot to an ordered placement, resource, operation and claimant. A **claimant** identifies the logical worker seat. A Pod UID or systemd invocation identifies a particular actor. Neither a hostname nor an IP address is a substitute. A replacement at the same address must not inherit an old launch.

| Observation | What it means | What it does not mean |
| --- | --- | --- |
| Registered trigger | The installation accepted the intent | A build is runnable |
| Selected child | A realization request exists | A reservation or active worker exists |
| Reservation or held grant | Capacity has been assigned or charged | The worker has claimed or started |
| Live route | A process answered | It is admitted for this slot or authorized for this operation |
| Closed gate | New launches are blocked under that policy | The previous process exited or a charge was released |
| Published path | Content may be available | The recorded winner, evaluation and releases are all valid |

Independent schedulers can observe the same work. An optimistic conflict is not evidence of two launches. Verify the winning reservation and claim in PostgreSQL. On a missing reply, inspect before issuing another mutation. A previously unused assignment can become claimed between a read and an attempted retirement. The writer must preserve that claim. A pending request whose last assignment has already been released needs a new placement decision, not a second assertion of death.

On Kubernetes, [use `inspect-assignment`](../examples/eks-fleet/README.md#inspect-an-assignment) with the original lane and trigger. For these single-selection recipes, require the same registration in the lane’s `source_a` or `source_b` before and after one `managed` snapshot, with exactly one matching realization. Inspect the winner, holds, earlier retirements and launch identity. This operator never requests a retirement or replacement. If a read or check fails, stop. Never substitute the latest run, a different lane or an unchecked scheduler call. A successful read does not lock the assignment.

Hosts use elected registration and advertisement; Kubernetes activates a separate worker Deployment per slot. An unavailable worker may still own a live build. Preserve the charge on a partition, timeout, missing Pod or disconnected SSH or SSM route. A provider must independently attest termination of the exact actor when the recovery path requires it. See [EC2 proof requirements](ec2.md#termination-evidence), [Azure and GCE deletion evidence](cloud-identities.md#read-only-loss-preflight) and [Kubernetes assignment inspection](../examples/eks-fleet/README.md#inspect-an-assignment).

## What scales

| Layer | NixOS VMs | EKS, AKS and GKE |
| --- | --- | --- |
| Gateways | Active on every installed controller | Independent CPU autoscaler in the elastic profile |
| Reconciliation and planning | Active on every commissioned controller, including when idle | Coordinator and planner scale independently. Scheduling and both reconcilers share a coordinator Pod. |
| Evaluator listeners | Fixed per journal, spread across zones | Fixed by default. Optional CPU-driven growth requires external staging. |
| Builds | Always on with Patroni; elected stop/start of persistent slots on managed VMs | Hydra elects a scaler for Pods. Cluster Autoscaler adjusts nodes within configured bounds. |
| Database | Three Patroni/etcd members or the managed writer at right | Multi-AZ RDS, zone-redundant Flexible Server or regional Cloud SQL |

Distribution means independent machines can do work. Availability means the system can keep making progress after failure. Elasticity means capacity follows demand. None implies the other two. For example, three gateways cannot unblock a missing evaluator producer, and a quorum database should not scale to zero because a queue is empty.

**No deployed evaluator scale-in.** An idle CPU can mean a producer is blocked on I/O. Safe planned removal must identify one listener, remove it from every route, refuse new Starts there, wait for pending and active work, then verify an instance-bound receipt and that exact process's exit. A detached producer may outlive the listener. A PodDisruptionBudget is not a drain receipt.

## Evaluation recovery and release

```mermaid
flowchart TD
    loss[Lost contact] --> evidence{What is durable?}
    evidence -->|Registration| lookup[Look up the original run]
    evidence -->|Journal prefix| replay[Compare reports and authorize successor]
    evidence -->|Possibly used grant| hold[Retain the charge and fence the exact actor]
    evidence -->|Published result| cold[Verify identity and signature in a cold store]
    replay --> proof{Original producer settled?}
    proof -->|No or unknown| wait[Keep the original charge]
    proof -->|Yes| audit[Audit delivery and releases separately]
```

The branches can overlap. A verified signed output does not authorize releasing another producer or worker. A database promotion restores access, not evidence of process exit.

The normal grouped policy enables repair and automatic selection, **not** automatic settlement. A peer can take over a suitable committed prefix using an authorized successor attempt. Compare report bytes, including newlines, not just job names or derivation paths. The [demo arguments](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/model/spec.nix) use single-process Iets with `--workers 1 --max-memory-size 0` to avoid variable timing fields. This disables process recycling, not system or Pod memory limits. A changed report cannot be fixed by editing an old journal.

For an incident, establish which state exists before taking action:

1. **No proven transfer.** Preserve registration, journal, assignment, cursor and charge. `--recover-selection` may repair a child without sealing its parent. Do not apply successor operations to an unsuperseded winner, start a duplicate or infer death from listener loss.
2. **Successful transfer.** Verify the original trigger, assignment chain, shared prefix, sealed successor, immutable selection and delivered child against both journals. A later original report cannot replace the winning selection. The following privileged commands use the originating lane's verified **standalone successor configuration**, not the poller's `managedSuccessorPolicy` object. They are not performed by the observer or ordinary activation.
3. **Missing or conflicting selection.** Do not fabricate a ticket. On v2 a sealed attempt with no requested job can release both obligations while the request still fails. If the job exists behind a changed prefix, refuse selection and investigate. Release alone does not prove prefix equality. For the original stream use the [archived v1 procedure](support.md#if-you-already-operate-a-fleet).

For the verified transfer in case 2, check each result separately.

- `hydra-evaluation-reconciler-postgres --settle-grouped-successor CONFIG TRIGGER` releases the validated successor. Check request, generation, operation and `released`. The original may still be charged.
- `hydra-evaluation-reconciler-postgres --retire-grouped-predecessor CONFIG TRIGGER --predecessor-quiescent` requires proof from the original quiescent journal. For an unsealed journal, `--host-termination PROVIDER INSTANCE PROOF` is an **alternative**, only with independently trusted proof for that exact producer. The examples do not establish a general VM or Kubernetes producer-termination proof. If uncertain, retain the charge.
- Preserve the original evidence. An identical replay of a confirmed release must report `released=false` without another mutation. Compare both transfers and assignments, checkpoint independently and verify delivery **and** release. See the [VM](ec2.md#release-audit) and [Kubernetes](../examples/eks-fleet/README.md#verify-settlement) audits.

## What counts as recovery

Ask four independent questions: Did the original trigger keep its handle? Did its evaluation finish and deliver the correct child? Did the authorized builder finish and release, with no stranded evaluation charges? Can an independent receiver recover that child's signed output?

Use the [receiver](../examples/ec2-receiver/README.md) and [release audit](ec2.md#release-audit) to check the request, winning grant, actor, derivation, path, NAR hash and size, and closure digest. The staging keys authorize inputs; the artifact signing key authorizes outputs. A receiver needs read access and the trusted public key, not the signer. A successful HTTP readiness probe, a warm store or zero balances alone answers none of these questions completely. Consult the [deployment checks](testing.md) before relying on any particular failure scenario.
