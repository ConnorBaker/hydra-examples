# Hydra maintainer handoff

For `ConnorBaker/hydra` on `vibe-coding/denotational-design`. **Fix [H15](#h15-shared-admission) admission starvation first.** The shared budget exists, but eligible requests can wait with seven of eight units free. Also fix the cold receiver and backlog reporting, then [H13](#h13-installation-and-run-handles) database replacement. These four failures were reproduced, not inferred from source. The concurrent takeover race is still a test request.

Return the issue ID, public fix SHA, minimal invocation, before/after evidence and supported migration or explicit refusal. Keep the negative controls. [H12](#h12-evaluator-progress) sealed-page delivery and [H14](#h14-worker-incident-replay) incident migration now pass the cases below; preserve them. We own [downstream validation](../WIP.md), routing, operator records, provider verification and deployment pins.

## Revision boundaries

**Tested 2026-12-25 UTC:** [Hydra `d51f7ce16`](https://github.com/ConnorBaker/hydra/commit/d51f7ce16c86fa9eaac082c60b400a27babf4ace), published branch tip at review. We ran the probes on x86_64 Linux with PostgreSQL 18 and verified the production library against its Nix derivation. Use the [recovery instructions](testing.md#recovery-diagnostics) and [packaged trials](testing.md#packaged-candidate-probes) from `hydra-examples`. The Python runner can exit zero **with a `BLOCKER`**. Neither a local pass nor a source match certifies a deployment.

| Revision | Role in the comparison |
| --- | --- |
| [57fd6fd54](https://github.com/ConnorBaker/hydra/commit/57fd6fd54a3a5f9caa45639606a4cc288ccefe61) / [d289fb774](https://github.com/ConnorBaker/hydra/commit/d289fb7744b1b96fd493f43f8458244e10880e95) | Unchanged grouped `registration-v2` / fixed EC2 pins. The latter also tests the original registration stream. |
| `04b6476b61eb1333cbe70ded64b82ca7bba88f5d` | Earlier PostgreSQL comparison; writes the old H14 incident. |
| `6ba895d11954886390c43de3124fd38a3cda3b38` | Historical failures: interrupted second page, partial provisioning and incident upgrade. Fresh incident replay and listener fencing passed. |
| `b01985aeeb1ff326180a1b4903f48b1940a42fae` | Earlier H12 and gateway passes. The checked-in diagnostic still names this candidate. |
| `d51f7ce16c86fa9eaac082c60b400a27babf4ace` | Runtime evidence below. The nine commits since `9b9427c98` did not change the 16 reviewed budget, recovery, service and fixture files. These tests confirm earlier work, not nine new fixes. |

## H15 Shared admission

**Contract.** Opt in to `evaluationGroupBudget` only for a fresh group. Both jobsets already share [listener capacity](architecture.md#routing-by-attempt-not-jobset). Keep [non-overlapping invocation ranges](https://github.com/ConnorBaker/hydra/blob/57fd6fd54a3a5f9caa45639606a4cc288ccefe61/services/web-gateway/HydraWebGatewayMain.lean#L526-L556), separate source registries, ledger identities, report policies and attempt attribution. Don't alias the [first ledger](https://github.com/ConnorBaker/hydra/blob/57fd6fd54a3a5f9caa45639606a4cc288ccefe61/services/managed-warm-setup-postgres/HydraManagedWarmSetupPostgresMain.lean#L215-L223) during [attachment](https://github.com/ConnorBaker/hydra/blob/57fd6fd54a3a5f9caa45639606a4cc288ccefe61/services/managed-warm-setup-postgres/HydraManagedWarmSetupPostgresMain.lean#L338-L359). A third jobset must not implicitly add units, a journal or a deployment. Require an explicit policy and an unambiguous compatibility rule for older per-ledger histories.

**Reproduced on `d51f7ce16`.** Both [host and Pod trials](testing.md#shared-budget-trial) admitted five A requests with B idle, then timed out after 45 seconds waiting for **both** B/1001 and B/1002. They did **not** reach contention for unit eight, ninth-request delivery or final settlement. By contrast the [ordinary separate-limit control](../tests/fleet/shared_evaluation.py) passed: A held four, its fifth waited, B started on the same primary and all six delivered and replayed with no evaluation holds.

### 1. Eligible requests stall on even rosters

In [isolated host runs](testing.md#isolate-the-h15-failures), register every A trigger before visiting, leave B idle and hold producers after one unrelated report. Each attempt costs one unit. Give each lane eight local units, one shared budget of eight and no lane cap. After twelve complete roster cycles:

| A requests | Visits | Started with budget | Free units | A backlog seen from A / B | Matched control without budget |
| --- | ---: | --- | ---: | --- | --- |
| 2 | 24 | 1 only | 7 | 1 / 0 | Both started by visit 3 |
| 3 | 36 | 1, 2, 3 | 5 | 0 / 0 | Not run |
| 4 | 48 | 1, 3 only | 6 | 2 / 0 | All four started by visit 5 |

Both cursor revisions advanced. The [registration page](https://github.com/ConnorBaker/hydra/blob/d51f7ce16c86fa9eaac082c60b400a27babf4ace/packages/control/queue/core/HydraQueue/DurableQueue/RegistrationPage.lean#L44-L47) alternates evaluation and realization sources. The [group planner](https://github.com/ConnorBaker/hydra/blob/d51f7ce16c86fa9eaac082c60b400a27babf4ace/packages/control/queue/implementations/postgres/HydraQueuePostgres/NamedEvaluationMaterialization/Reconcile.lean#L45-L58) filters to the current trigger. Investigate whether this repeatedly pairs the same triggers with the wrong page. **Require actual Starts for every eligible request** within a bounded number of visits, without releasing another producer, padding the roster or submitting B work. Test both lanes.

### 2. Cold recovery rejects the setup receipt

Both modes reported `unsupported grouped issuer field: evaluationGroupBudget` before lookup. The [issuer allowlist](https://github.com/ConnorBaker/hydra/blob/d51f7ce16c86fa9eaac082c60b400a27babf4ace/services/managed-warm-issuer-postgres/HydraManagedWarmIssuerPostgresMain.lean#L100-L108) omits a field emitted by setup. Accept and validate the **unchanged** `managedWarmQueue` in `--recover-published-from-cache`. Do not strip policy or weaken validation.

The nonpooled controls distinguished two read-only refusals. Require the same with pooling: unknown trigger → [missing scheduled trigger](https://github.com/ConnorBaker/hydra/blob/d51f7ce16c86fa9eaac082c60b400a27babf4ace/packages/control/queue/implementations/postgres/HydraQueuePostgres/NamedEvaluationMaterialization/Scheduled.lean#L69-L75); registered before the first roster visit → [missing grouped realization](https://github.com/ConnorBaker/hydra/blob/d51f7ce16c86fa9eaac082c60b400a27babf4ace/services/managed-warm-issuer-postgres/HydraManagedWarmIssuerPostgresMain.lean#L320-L328). Check no writes. Separately recover a real completed signed output; the probe never reached a cache read.

### 3. A missing reader looks like an empty backlog

The table shows B reporting zero for A while A had one or two waiting. The [CLI supplies one reader](https://github.com/ConnorBaker/hydra/blob/d51f7ce16c86fa9eaac082c60b400a27babf4ace/services/evaluation-reconciler-postgres/HydraEvaluationReconcilerPostgresMain.lean#L429-L440); [inspection defaults to zero](https://github.com/ConnorBaker/hydra/blob/d51f7ce16c86fa9eaac082c60b400a27babf4ace/packages/control/queue/implementations/postgres/HydraQueuePostgres/GroupEvaluationBudget.lean#L882-L886). With a known waiting request, compare `--inspect-group-evaluation-budget` from both lanes to registry and ledger rows. Require the actual count or an explicit unavailable value. Reverse the lanes and retain a measured-zero control.

### Remaining acceptance tests

- **Finish the interrupted trials.** Race A and B for the last unit after five A and two B Starts. Require eight holds, one waiting, no children yet, and exact replay across restarts. After release require nine exact children, unchanged histories on replay and zero residual group and local charges. Reverse the skew; test lost replies, session loss and changed or omitted receipt policy.
- **Takeover cancellation is unverified, not a reproduced failure.** Pause two callers after staging the same exchange. Fail one local transaction and cancel before the other's successor exists locally. Let the other commit. Race new work at saturation and restart. Compare **every local hold** with group coverage, including predecessors and unrelated work. Check [staging and cancellation](https://github.com/ConnorBaker/hydra/blob/d51f7ce16c86fa9eaac082c60b400a27babf4ace/packages/control/queue/implementations/postgres/HydraQueuePostgres/NamedEvaluationMaterialization/Successor/Settlement.lean#L694-L792), `GroupEvaluationBudget.lean:479–489,618–648` and the repair scan at `712–754`. Never silently free capacity for running work.

## H13 Installation and run handles

**Blocker: interrupted installation accepted a different database in all four cases.** In [partial provisioning](../tests/upstream-recovery/partial.py), interrupt source or ledger precommit after the managed intent commits. Preserve the original under another name, then create an empty database with the original name on the same cluster. With unchanged configuration and a different database OID, inspection reported resumable and continuation installed on the replacement. After restoring the original route, receipt recovery failed there. Both fresh setup (`a_recreate_src`, `a_recreate_led`) and attachment (`b_recreate_src`, `b_recreate_led`) reproduced this on `d51f7ce16`.

[Planned identity](https://github.com/ConnorBaker/hydra/blob/d51f7ce16c86fa9eaac082c60b400a27babf4ace/services/managed-warm-setup-postgres/HydraManagedWarmSetupPostgresMain.lean#L288-L310) checks [database name and cluster identifier](https://github.com/ConnorBaker/hydra/blob/d51f7ce16c86fa9eaac082c60b400a27babf4ace/services/managed-warm-setup-postgres/HydraManagedWarmSetupPostgresMain.lean#L438-L442). Neither changed. **Require inspection and continuation to reject an unverified replacement before writes.** Compare dumps and receipt counts, restore the original, resume exactly once and recover the identical receipt after a lost reply. Define supported failover, backup restore and legacy-intent behavior; a changed OID distinguishes these cases, not all possible histories.

**Preserve these passing controls on `d51f7ce16`:**

- The other 13 interrupted-installation cases passed. Changed-name source, ledger and managed redirects failed without writes; original routes resumed. Missing policy history and its trigger were restored, and expansion retained the policy. With the journal offline, `--verify-journal` refused inspection and continuation without writes. Leased intake refused unsafe continuation.
- [After receipt persistence](../tests/upstream-recovery/redirect.py), twelve foreign redirects failed and restored routes replayed exactly, with eight unchanged dumps. Six reads against copies of the same history returned the same receipt without mutation. That is not authority to provision an empty replacement.
- [Two gateways](testing.md#packaged-candidate-probes) handled a lost reply: the surviving gateway returned the original `(epoch, runId)` for the same jobset, trigger ID and force flag, without resubmission. Three registrations replayed; six reads used terminal-ledger fallback, then six used live journals after restoration. Force conflicts, malformed and foreign lookups were refused. The [deployment pin](architecture.md#follow-one-request) is older.

## H12 Evaluator progress

**Sealed page fixed in the tested case.** [Interruptions](testing.md#recovery-diagnostics) after resolution or release on `04b6476b6` could leave a terminal evaluation without a child. Both ordinary cuts converged on `6ba895d11`, but [losing the first page reply](../tests/upstream-recovery/pages.lean.inc) left a sealed 129-report evaluation at `128/129`, successful, uncharged and childless even after twelve successful visits. On `b01985aee` and `d51f7ce16` both the uninterrupted and interrupted cases reached `129/129`, one child, no hold on the first revisit and unchanged binding after twelve. Keep 127/128/129, no match, transferred winner and late conflicting reports as controls. Verify child identity and release independently of terminal status.

**Open producer is a different failure.** On `57fd6fd54` the [outage test](../tests/fleet/outage.py) retains charges after durable Begin without report 0 and after selection without a seal, even after restart and twelve roster visits. A selected child can finish. Neither the [existing prefix predicate](https://github.com/ConnorBaker/hydra/blob/57fd6fd54a3a5f9caa45639606a4cc288ccefe61/packages/control/queue/implementations/postgres/HydraQueuePostgres/NamedEvaluationMaterialization/Successor.lean#L466-L486) nor [predecessor retirement](https://github.com/ConnorBaker/hydra/blob/57fd6fd54a3a5f9caa45639606a4cc288ccefe61/packages/control/queue/implementations/postgres/HydraQueuePostgres/NamedEvaluationMaterialization/Successor/Settlement.lean#L292-L307) solves every cut.

- Retain candidate `--takeover-grouped-evaluation` for eligible unselected work. Distinguish never started, unknown Start and durable Begin. Require affirmative fencing of the actual producer and reject takeover of an already selected prefix, even when its pending ticket has cleared. A transfer is not Start or delivery.
- For a selected abandoned winner verify `--dispose-abandoned-evaluation` separately. Preserve the existing child, original selection and build. Require audited terminal disposition, one release, no second delivery, exact replay and refusal of conflicting evidence. Propagate observation errors. Verify historical reads with the original authority absent and after its return. Do not turn terminal failure into success because a build finished.
- Hold the original producer offline and run enough same-lane requests to exceed its limit over time. Require no duplicates, forward progress after valid fencing and distinct worker and evaluator releases. Test both directions with saturation. A timeout, partition or dead listener isn't host termination evidence.

**Listener drain passed on `d51f7ce16`.** The [packaged drain](testing.md#packaged-candidate-probes) refused removal during pending Start and in-process capture and rejected stale identity after replacement. Reconciliation delivered the original child with one release and exact replay. Keep `--inspect-listener`, `--drain-listener`, `--expected-instance` from the first drain and the gRPC `withStartSlot` fence. In the separate [detached capture test](testing.md#recovery-diagnostics), the producer survived the drain receipt; the original owner finished it. This does not verify [three-proxy removal](testing.md#exact-evaluator-removal), settle charges or authorize host termination.

## H14 Worker incident replay

**Migration passed on `d51f7ce16`.** In the [retained-database comparison](../tests/upstream-recovery/cutover.py), retire unused operations 301 and 302 on claimant 22 with synthetic host-termination evidence. Restart, admit `worker-22-boot-2`, then replay the original proof, first idle and separately with grant 303. No early replay in process two.

All four cases passed: same-version restarts and `04b6476b6` → `d51f7ce16`, each idle and busy. Both upgrades migrated the legacy records to one `prejoin_incidents` row per fleet. Only 301/302 were reconciled. Exact retries and conflicting mode or `neverAdmitted` refusals preserved the replacement gate, live identity and original records. Busy 303 stayed `true:no-launch`. Keep the `04b6476b6` → `6ba895d11` negative control: the old upgrade closed the replacement gate and retired busy 303. Require separate evidence for a new incident. This is not provider proof or claimed-launch recovery.

**Election liveness is separate.** On `57fd6fd54` leave an idle peer powered off with its directory entry. During a targeted drain of the survivor, let a second routine timer run with `quietMs=2000`. We observed rejected epochs 17 and 18 followed by `uncertain warm gate write`; supersession wasn't proved. Test concurrent targeted drain under slow probes, distinguish pre-write refusal from uncertain dispatch and reject an unexpected incarnation or held slot. The [timer interlock](../modules/ec2/gate.nix) and [supervisor election](../modules/ec2/coordination.py) mitigate this downstream. Only inconsistent **read-only** charge observations are resampled; never repeat uncertain mutations.

## Other issues

Keep these as regression or investigation controls. No new request to weaken the [scheduler rules](https://github.com/ConnorBaker/hydra/blob/57fd6fd54a3a5f9caa45639606a4cc288ccefe61/docs/manual/HydraDocs/Deployment/Autoscaling.lean#L588-L610).

| ID | What to preserve or collect |
| --- | --- |
| H1, H3, H4, H6 | Delivered: elected host admission, deterministic parallel report prefixes, configuration diagnostics and the PostgreSQL TLS scaler fix. Keep identity checks, prefix mismatch refusals and real TLS coverage. |
| H2 | [Offline reads](https://github.com/ConnorBaker/hydra/blob/57fd6fd54a3a5f9caa45639606a4cc288ccefe61/docs/manual/HydraDocs/Deployment/Evaluators.lean#L178-L182) can return terminal ledger evidence, otherwise pending. A publication-time HTTP 500 remains unattributed. Preserve the exact response, handle, gateway classification and publication timeline on recurrence. |
| H5 | TERM can wait for a SQL pass. Capture process group, backend, locks and shutdown ordering for a hang. Exit zero is not settlement. See [shutdown controls](testing.md#additional-comparisons). |
| H7 | Refuse promotion past an incomplete WAL tail. Recover the authoritative complete timeline; never bypass the replay guard or rejoin a divergent writer. See [writer tests](testing.md#writer-loss). |
| H8, H9 | Preserve first-visit accounting under old holds, [no-ticket disposition](history-upgrade.md#when-v1-has-no-selection-ticket), and child transfer after expansion on predeclared resources. Not a live resize mechanism. |
| H10 | Record registration → delivery → placement → scaler timing on an activation delay. Distinguish scheduler conflicts from checkpoint races and verified-child polling from one-shot visits. Keep [both controls](testing.md#additional-comparisons). |
| H11 | Preserve a concurrent claim, recheck fallback capacity in the writer, require affirmative retirement and release for [quiesced placement](../examples/eks-fleet/README.md#choose-one-replan). Missing Pods are insufficient. |

The [archived adapter](upstream/ccef35f08-examples.patch) records the old `7b3457aec`-based comparison only. **Do not apply it** to this tree.
