# How a grouped Hydra fleet works

The [three examples](../README.md#choose-an-example) answer the same question: **if a machine disappears, which work can another machine safely do?** A gateway can look up another gateway's registration. A listener can serve another listener's committed reports. A worker cannot take over another worker's claim just because the old one stopped answering.

This guide describes fresh grouped deployments on the [locked Hydra release](../flake.lock). For commands use the [EC2 runbook](ec2.md) or [EKS guide](../examples/eks-fleet/README.md). Fixed `demo/hello` deployments are a separate design.

## Deployment boundaries

```mermaid
flowchart TB
    subgraph ec2[Grouped EC2]
        alb[Internal ALB] --> c[Three systemd controllers]
        c --> e[Four listeners on separate hosts]
        c --> w[Worker slots on independent hosts]
    end
    subgraph eks[Grouped EKS]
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
    w --> cache[Signed outputs in private S3]
    b --> cache
    cache --> r[Independent cold receiver]
```

These are alternatives, **not** two writers for one installation. Each fleet owns its own databases and cache. Arrows show dependencies, not every network hop. NixOS HA uses a Patroni writer and always-on workers. Managed EC2 uses RDS and elects one capacity supervisor to change slot power. EKS uses RDS; its worker scaler changes Pod demand separately from node supply. See [what scales](#what-scales).

## Follow one request

Suppose a client asks `demo/b` to build `ci.job` and loses its connection during submission.

1. **Register.** Before sending, the client saves the installation, jobset, opaque `triggerId` and Boolean `force`. The gateway records the intent in `source_b`. On an uncertain reply, first establish which history received the request. An exact retry against that history returns the registered run. A changed `force` conflicts. Never generate a replacement ID or search for the *latest* run to identify this one.
2. **Locate the run.** The [pinned trigger response](https://github.com/ConnorBaker/hydra/blob/57fd6fd54a3a5f9caa45639606a4cc288ccefe61/packages/gateways/web/implementations/local/HydraWebLocal/Http.lean#L136-L139) gives a run ID but no epoch. The [demo client](../modules/hydra/runner.py) recovers the epoch from the lane's history and checks `GET /api/v1/jobsets/demo/b/runs/<epoch>/<id>`. Keep the installation, lane, epoch and ID together. A different installation can legitimately assign the same number.
3. **Evaluate.** A reconciler observes the registration, reserves capacity on `ledger_b` and asks a listener in the shared primary pool to start the attempt. The producer evaluates B's Nix source. It commits an ordered sequence of reports to `journal_a`. The letter on the **journal** identifies a pool, not the originating jobset.
4. **Select.** The reconciler advances its saved position in the report stream. The [demo rule](../modules/hydra/demo.nix) selects `ci.job` and its `out` output. Delivery registers a *child*: a separate request to realize the selected derivation. Delivery can happen before the producer finishes the evaluation.
5. **Place and execute.** Both jobsets compete for the same build slots. The scheduler asks the HiGHS planner for placement. A plan is a proposal. The PostgreSQL grant, a matching live worker identity and a successful claim authorize execution. A cold worker may still need to start. Its Nix store is independent of every other worker's.
6. **Publish and verify.** The worker publishes signed content to a private S3 cache. A clean, read-only receiver can recover the winning output after all workers stop. It must identify the correct assignment, not merely find a cached path. The gateway's build status, terminal evaluation and resource balances must also agree.

The two demo jobsets can produce the same outputs on many runs. Six receipts may describe six legitimate assignments but only two distinct paths. Conversely, a valid signature on one path says nothing about which request won.

## What the platforms share

The [EKS adapter](../examples/eks-fleet/config.nix) and [grouped EC2 inventory](../modules/ec2/inventory.nix) both import [the same fleet model](../modules/hydra/default.nix). It defines placement, evaluation routing, setup and attachment, worker and recovery configuration and [installation checks](../modules/hydra/installation.nix). For example, the model selects the fields that bind B to A. The [EKS installer](../examples/eks-fleet/installation.sh) passes A's validated receipt to the Nix model to render B's seven group bindings. The [control image](../examples/eks-fleet/entrypoint.sh) has separate A and B commands. It never derives B from an unchecked A receipt.

Bind routes once, by name. `lib.mkHydraFleet` takes `endpoints` at construction; setup and reconciliation use the same inventory. `lib.eksFleet` uses cluster DNS and the mounted service file. Pass `deploymentUids` keyed by worker name, never as a positional list. Use `pgSecretControl` for the control Secret and `installationFingerprint` for both routing modes. Shared routing also requires the independent recovery authority. The private PostgreSQL tests supply [local routes](../tests/fleet/postgres/provision.py) without adding overrides to the deployment API.

Both transports execute the same [ordered roster plan](../modules/hydra/roster-plan.json). For A, then B, install the successors and selection without `managedSuccessorPolicy`, then install the full roster with that policy. Only the image and the NixOS controller installer need this plan. It is not a new operator input or part of the history fingerprint. A failed call stops the sequence; the [contract test](../tests/contracts/actions.py) checks that neither transport records completion after losing a selection reply.

The adapters still have different jobs. EKS maps slots to Kubernetes services and Deployment UIDs; EC2 binds them to hosts and systemd invocations. New EKS installations and [NixOS](../modules/nixos/static-plan.nix) check the first setup against live state **before** attaching B. The [A-only observation](../modules/hydra/observe.sh) requires both physical journals, an unused B source and ledger, and no work on A. EKS records each writer intent before a create-only Pod. It does not replay an uncertain setup. Keep the [operator evidence](../examples/eks-fleet/README.md#staged-bootstrap) separate from the application history.

## Where the state lives

The seven databases normally share **one** PostgreSQL HA installation. They are separate authorization and transaction boundaries, not seven independent failure domains. The [bootstrap SQL](../modules/hydra/bootstrap-rds.sql) separates application logins. The [installation validator](../modules/hydra/installation.nix) compares saved receipts, the requested policy and live state. Different stages can commit in different databases, so recovery cannot rely on a single status bit.

| State | Durable evidence | What can change independently |
| --- | --- | --- |
| `source_a`, `source_b` | Accepted intent and run identity, one registry per jobset | Gateway process and request route |
| `ledger_a`, `ledger_b` | Evaluation reservations, charged operations, reconciliation position, selection and transfer evidence | Which reconciler visits the request |
| `journal_a`, `journal_b` | Protected authority, attempt start, ordered report bytes and final seal when present | Listener process serving committed observations |
| `managed` | Shared realization requests, worker directory, reservations, claims, results and release records | Planner, scheduler, elected controller and running worker population, subject to identity checks |
| Signed stores | Input derivations from trusted staging; published outputs and closures in the artifact cache | Which eligible worker fetches inputs or which receiver checks a result |
| Operator backup | Original installation receipts, policy, keys, trusted inventory and independent progress or roster witnesses | Administrative machine; not the identity of the installation |

`hydra_control` operates the registries, evaluation ledgers and shared execution database. `hydra_worker` has access to `managed`, not the journal databases. Each evaluator login is restricted to its own journal. The EC2 observer reads projections, not raw reports. The managed capacity login controls a distinct capacity record; it must not acquire application-role membership.

PostgreSQL failover can restore access to committed state. It doesn't move open transactions or tell a client whether its last write committed. A newly connected client must check the intended writer, compare the exact saved evidence and determine which steps remain. A syntactically valid receipt from a different history is not a backup.

## Routing by attempt, not jobset

A **jobset** describes what to evaluate. A **lane** is its registration and accounting context. An **authority** is the persistent identity of the journal trusted for an attempt. A **listener** accepts requests and reads reports. A **producer** actually runs the evaluation. Two listeners may trust the same authority without sharing process memory.

With `shared_evaluation = true`, the [routing model](../modules/hydra/evaluation.nix) is:

| Jobset | Demo invocation range | First attempt | Authorized successor only | Evaluation charges |
| --- | --- | --- | --- | --- |
| `demo/a` | 1–1000 | `journal_a` | `journal_b` | `ledger_a` |
| `demo/b` | 1001–2000 | `journal_a` | `journal_b` | `ledger_b` |

Both pools load both profiles. Adding a source does not inherently require a new listener, database login or authority. The [three-profile rendering check](../tests/fleet/shared-routing.nix) demonstrates that distinction. The installers and delivery audits here still support **two demo jobsets**, not arbitrary multi-tenant installations.

The primary and recovery journals have distinct identities so that Hydra can authenticate a successor's work against the original prefix. The recovery pool is not an overflow pool. Losing the whole primary can block **both** jobsets. Do not route ordinary Starts to the recovery journal on a health-check failure.

Older paired installations omit the flag or set it false: A starts on A and can transfer to B; B starts on B and can transfer to A. Keep that mapping. In shared mode the two setup receipts can both name the primary, so the installation fingerprint separately binds both ordered physical authorities. `shared-v1` describes evaluator routing, **not** the registration stream. Neither a reinstall nor a [history handover](history-upgrade.md) reinterprets old attempts.

### Why PostgreSQL listeners?

Hydra [also supports a local journal](https://github.com/ConnorBaker/hydra/blob/57fd6fd54a3a5f9caa45639606a4cc288ccefe61/docs/manual/HydraDocs/Deployment/Evaluators.lean#L19-L35). These examples use [PostgreSQL peers](https://github.com/ConnorBaker/hydra/blob/57fd6fd54a3a5f9caa45639606a4cc288ccefe61/docs/manual/HydraDocs/Deployment/Evaluators.lean#L140-L168) so two machines can agree that an attempt has already begun. Provision a journal once. All its peers need the same protected identity, epoch, service binding, admission policy, executable, source inputs and profiles. A retry through a peer can return committed observations without launching another producer.

A journal is not a checkpoint of the evaluator's stack, heap or pending I/O. A lost producer can leave an open attempt with no reports, or an already selected child with no final seal. Restarting the listener only restores access. The [outage check](../tests/fleet/postgres/outage.py) distinguishes a listener missing *before* Start from a crash *after* durable Begin.

### Why a shared pool still has separate limits

In a fresh group each originating ledger admits up to **four logical CPU units**. Each demo attempt demands one. A successor charges the original ledger too, so takeover needs headroom. An older B ledger with a one-unit limit cannot fund overlap. These units are not physical cores, Pod requests or a count of listeners.

If A holds four units while B is idle, a fifth A request waits even though B could start. Raising both limits to eight could admit sixteen; it does not implement a shared budget. The [group budget experiment](testing.md#shared-budget-trial) is isolated from deployment.

## Scheduling and worker identity

The [topology](../modules/hydra/topology.nix) binds each slot to an ordered placement, resource, operation and claimant. A **claimant** identifies the logical worker seat. A Pod UID or systemd invocation identifies a particular actor. Neither a hostname nor an EC2 address is a substitute. A replacement at the same address must not inherit an old launch.

| Observation | What it means | What it does not mean |
| --- | --- | --- |
| Registered trigger | The installation accepted the intent | A build is runnable |
| Selected child | A realization request exists | A reservation or active worker exists |
| Reservation or held grant | Capacity has been assigned or charged | The worker has claimed or started |
| Live route | A process answered | It is admitted for this slot or authorized for this operation |
| Closed gate | New launches are blocked under that policy | The previous process exited or a charge was released |
| Published path | Content may be available | The recorded winner, evaluation and releases are all valid |

Independent schedulers can observe the same work. An optimistic conflict is not evidence of two launches. Verify the winning reservation and claim in PostgreSQL. On a missing reply, inspect before issuing another mutation. A previously unused assignment can become claimed between a read and an attempted retirement. The writer must preserve that claim. A pending request whose last assignment has already been released needs a new placement decision, not a second assertion of death.

Hosts use elected registration and advertisement; Kubernetes activates a separate worker Deployment per slot. An unavailable worker may still own a live build. Preserve the charge on a partition, timeout, missing Pod or disconnected SSM route. A provider must independently attest termination of the exact actor when the recovery path requires it. See [EC2 proof requirements](ec2.md#termination-evidence) and [EKS replan decisions](../examples/eks-fleet/README.md#choose-one-replan).

## What scales

| Layer | EC2 with NixOS | EKS |
| --- | --- | --- |
| Gateways | Active on every installed controller | Independent CPU autoscaler in the elastic profile |
| Reconciliation and planning | Two always active; additional processes on preinstalled controllers follow demand and peer health | Coordinator and planner scale independently. Scheduling and both reconcilers share a coordinator Pod. |
| Evaluator listeners | Fixed per journal, spread across zones | Fixed by default. Optional CPU-driven growth requires external staging. |
| Builds | Always on with Patroni; elected stop/start of EBS-backed slots on managed EC2 | Hydra elects a scaler for Pods. Cluster Autoscaler adjusts nodes within configured bounds. |
| Database | Three Patroni/etcd members or Multi-AZ RDS | Multi-AZ RDS |

Distribution means independent machines can do work. Availability means the system can keep making progress after failure. Elasticity means capacity follows demand. None implies the other two. For example, three gateways cannot unblock a missing evaluator producer, and a quorum database should not scale to zero because a queue is empty.

**No deployed evaluator scale-in.** An idle CPU can mean a producer is blocked on I/O. Safe planned removal must identify one listener, remove it from every route, refuse new Starts there, wait for pending and active work, then verify an instance-bound receipt and that exact process's exit. A detached producer may outlive the listener. A PodDisruptionBudget is not a drain receipt. The [retirement experiment](testing.md#exact-evaluator-removal) is not a host-termination mechanism.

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

The normal grouped policy enables repair and automatic selection, **not** automatic settlement. A peer can take over a suitable committed prefix using an authorized successor attempt. Compare report bytes, including newlines, not just job names or derivation paths. The [demo arguments](../modules/hydra/demo.nix) use single-process Iets with `--workers 1 --max-memory-size 0` to avoid variable timing fields. This disables process recycling, not system or Pod memory limits. A changed report cannot be fixed by editing an old journal.

For an incident, establish which state exists before taking action:

1. **No proven transfer.** Preserve registration, journal, assignment, cursor and charge. `--recover-selection` may repair a child without sealing its parent. Do not apply successor operations to an unsuperseded winner, start a duplicate or infer death from listener loss.
2. **Successful transfer.** Verify the original trigger, assignment chain, shared prefix, sealed successor, immutable selection and delivered child against both journals. A later original report cannot replace the winning selection. The following privileged commands use the originating lane's verified **standalone successor configuration**, not the poller's `managedSuccessorPolicy` object. They are not performed by the observer or ordinary activation.
3. **Missing or conflicting selection.** Do not fabricate a ticket. On v2 a sealed attempt with no requested job can release both obligations while the request still fails. If the job exists behind a changed prefix, refuse selection and investigate. Release alone does not prove prefix equality. For the original stream use the [v1 no-ticket procedure](history-upgrade.md#when-v1-has-no-selection-ticket).

For the verified transfer in case 2, check each result separately. [Executable release controls](../tests/fleet/release.py) show the expected identities and replay behavior.

- `hydra-evaluation-reconciler-postgres --settle-grouped-successor CONFIG TRIGGER` releases the validated successor. Check request, generation, operation and `released`. The original may still be charged.
- `hydra-evaluation-reconciler-postgres --retire-grouped-predecessor CONFIG TRIGGER --predecessor-quiescent` requires proof from the original quiescent journal. For an unsealed journal, `--host-termination PROVIDER INSTANCE PROOF` is an **alternative**, only with independently trusted proof for that exact producer. The examples do not establish a general EC2 or Kubernetes proof adapter. If uncertain, retain the charge.
- Preserve the original evidence. An identical replay of a confirmed release must report `released=false` without another mutation. Compare both transfers and assignments, checkpoint independently and verify delivery **and** release. See the [EC2 audits](ec2.md#release-audit).

## What counts as recovery

Ask four independent questions: Did the original trigger keep its handle? Did its evaluation finish and deliver the correct child? Did the authorized builder finish and release, with no stranded evaluation charges? Can an independent receiver recover that child's signed output?

The [artifact checks](../tests/fleet/artifacts.py) match the request, winning grant, actor, derivation, path, NAR hash and size, and closure digest. The staging keys authorize inputs; the artifact signing key authorizes outputs. A receiver needs read access and the trusted public key, not the signer. A successful HTTP readiness probe, a warm store or zero balances alone answers none of these questions completely. Consult the [test matrix](testing.md#fleet-drills) before relying on any particular failure scenario.
