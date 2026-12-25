# Development plan and status

**2026-12-25 UTC · Plan, not completed work.** Start with **A0**, then dispatch **A1–A4** in parallel. Protect existing behavior before moving it. The [architecture](docs/architecture.md#what-the-platforms-share) describes what is already shared; [testing](docs/testing.md) has the commands. Keep this the single downstream work queue. Move verified behavior into the guides and remove completed cards.

## Deployment status

Keep [grouped `57fd6fd54` and fixed EC2 `d289fb774`](flake.lock). The three fresh examples share evaluator listeners, **not** admission budgets. NixOS HA keeps workers running; managed EC2 stops and starts persistent slots; EKS scales services and builders separately. No deployed evaluator retirement, live AWS acceptance or general permanent-machine-loss guarantee.

[Hydra `d51f7ce16`](docs/upstream.md#revision-boundaries) is a tested candidate, not a pin. H12 sealed pages and drain, H13 gateway/redirect controls and H14 idle/busy migration passed locally. H13 same-name database replacement and H15 admission starvation, cold recovery and incorrect backlog reporting remain blockers. Concurrent takeover cancellation is unverified. Keep [upstream requests](docs/upstream.md) separate from this plan.

## What grew and what to keep

Comparison of `0aee1b8` → `9b7f9d7` using `cloc` 2.12 over tracked files, treating `.lean.inc` as Lean and excluding Markdown and diffs:

| Code lines | Before | After | Interpretation |
| --- | ---: | ---: | --- |
| Repository | 7,178 | 36,761 | Includes 17,193 now under `tests/`. Directory names do not establish runtime dependencies. |
| `examples/eks-fleet/` | 4,176 | 8,734 | Includes the cross-platform PostgreSQL harness and the K3s drills. |
| Of which test files | 1,543 | 5,077 | File-level estimate including the plan tests and driver helpers; about 78% of the increase. |
| EKS `config.nix` | 626 | 321 | The model extraction worked. Keep it. |
| EKS `manifests.nix` | 1,215 | 1,235 | Primarily Kubernetes objects, not a second Hydra implementation. |

The reorganization shared configuration, but Nix still assembles programs. Five assignments account for **2,811 of 3,775 physical lines** in three files. These spans include delimiters, comments and Nix branches, not the contents of included files.

| Assignment | Before | After | What keeps it embedded |
| --- | ---: | ---: | --- |
| Three `text` bodies in [apps.nix](nix/apps.nix) | 810 | 1,018 | Store paths, shell helpers and runtime Nix queries mixed with command dispatch. |
| PostgreSQL [driver](examples/eks-fleet/test.nix) | 418 | 1,015 | Scenario selection injects Python branches, setup and exits. |
| K3s [testScript](examples/eks-fleet/k3s-test.nix) | 636 | 778 | Machine variables, fixtures and scenarios share one generated namespace. Moving fragments to files did not remove ordering dependencies. |

**Finish line:** Nix selects packages, renders data, provides store paths and binds test machines. Bash owns command dispatch. Importable Python functions take explicit inputs. A short wrapper or generated config is fine; a second source generator, a move-only directory shuffle or a smaller line count is not the goal.

## Delegation rules

- One component per ID unless assigned to the lead. The lead records a common integrated SHA per wave, freezes interfaces, prepares isolated worktrees and assigns only the named paths. Workers may suggest edits elsewhere, not make them. `E/` below means `examples/eks-fleet/`. Proposed destinations need not exist yet.
- The lead owns imports across assignments, compatibility entry points, [flake.nix](flake.nix), app wiring, docs, integration and publication. The lead updates **all** consumers, links and packaging in the same commit as each move. A worker returns the required wiring as a patch note. Integrate one card at a time, rerun its checks against combined `main`, commit each coherent milestone directly to `main`, push and verify the remote. No worker pushes. Refresh dependent worktrees after a change of contract.
- Give each component **ID, SHA, worktree, exact path list, contract below, tests and resource limit**. Record owner/session, base, result and integrated SHA here while active. Return changed files, before/after evidence, negative controls, commands, exit status, remaining gaps and rollback. A separate read-only reviewer checks the diff and counterexamples. Roll back a code-only milestone by reverting it, never by rolling back a live database or reissuing an uncertain write.
- Use disposable state and isolated ports. The lead schedules expensive checks offline, one job/core, no remote builders or lock writes, [one VM suite at a time](docs/testing.md#fleet-drills). Capacity deferral (75) is neither pass nor failure. Use synthetic fixtures only. No upstream edits, live infrastructure, deployment pin changes or live history changes.

## A — Protect the behavior

**A0 · Lead, before implementation.** From a clean SHA, save the public flake outputs by system, five app interfaces, library functions, module options, fixed systems, renderer inputs and synthetic paired/shared/legacy fixtures. Capture accepted and rejected receipts, identities, job paths, manifest names, CLI output/status and [derivation evidence](docs/testing.md#start-locally). Compare against the last complete local x86_64 Linux run: 52 checks, 55 packages, 94 distinct registered outputs, 51 mocked plan cases and nine unchanged fixed systems. These are historical results, not a fresh pass or a ceiling on new checks. Record which checks are cached, rerun or outstanding.

Preflight the trusted Git objects and registered Hydra production libraries (including `04b6476b6`), PostgreSQL 18 and KVM. Verify offline OpenTofu initialization with the approved providers in a disposable copy; a plugin cache alone need not suffice. Mark missing prerequisites outstanding for the affected cards. Do not block unrelated source work or claim a skipped gate passed.

| ID and owner | Exclusive scope and deliverable | Required evidence |
| --- | --- | --- |
| A1 Recovery | `tests/upstream-recovery/{diagnose,partial,cutover}.py`. Select an exact candidate and its supported fixtures without editing constants. Separate historical reproduction from strict acceptance. | Replay [H12–H14](docs/testing.md#recovery-diagnostics) including old failures. Keep extended cases on `d51f7ce16`, not just a new revision choice. Strict mode fails on any blocker, including all four replacements; a fix must refuse before writes and resume the original exactly once. |
| A2 Admission | `tests/upstream-recovery/{budget.py,budget-renderer.nix}` and new isolated cases there. Return the harness options to the lead; no production policy changes. | Turn [the private variants](docs/testing.md#isolate-the-h15-failures) into bounded 2/3/4-request pooled and matched unpooled cases. Reverse lanes, record actual Starts and both backlog views. Distinguish unknown trigger from missing realization with no writes. Reproduce blockers independently even if another test times out. Keep expected failures out of deployed checks; require strict mode for adoption. |
| A3 Contracts | New `tests/contracts/`. Compare grouped EC2 and EKS projections for the same logical inputs. Record independently expected actions and refusals, not snapshots generated by the renderer under test alone. | Detect changed group bindings, authority, placements, service privileges, roster order and config hashes. Include fixed/legacy cases, negative CLI controls and deliberate mutations. |
| A4 Documentation | New `tests/docs/`. Check tracked links, anchors, commands, shell/Nix syntax, target names and stated defaults against exported definitions. | Reject seeded broken links, unknown actions and stale defaults. No live commands or network in the check. Lead wires it into the flake and updates [testing](docs/testing.md). |

## B — Remove the dependency inversions

After A, run B1 and B2 in parallel and integrate serially. **B3 is lead-only after both.** Historical failures must still reproduce; do not wait for upstream fixes to start B.

For **both moves**, reserve `nix/apps.nix`, `modules/ec2/static-operator.nix`, `E/k3s-test.nix` and `tests/systemd-fleet/default.nix` for the lead. For B1 also update `E/test.nix`, the import path in `tests/fleet/model.nix` and the EC2 test environment. For B2 update `E/credentials-test.nix`. Change ownership only after integration.

| ID and owner | Scope and change | Acceptance |
| --- | --- | --- |
| B1 Client | Move [runner](tests/fleet/runner.py) to `modules/hydra/` and [smoke](tests/fleet/smoke.py) to `E/smoke.py`. Update `tests/fleet/test_runner.py`. | Both packaged canaries and recovery use the same client as tests. Preserve exact handles, replay and malformed-response refusals. No deployment command depends on a helper defined in `tests/`. |
| B2 Database | Move the [grouped bootstrap](examples/eks-fleet/bootstrap-rds.sql) to `modules/hydra/bootstrap-rds.sql`. Lead switches the EKS CLI input and EC2 include together. Keep [fixed EC2 SQL](examples/managed-ec2/bootstrap-rds.sql) distinct. | Compare SQL bytes, lock lifetime across reconnects, privileges, fresh install and occupied-cluster refusal. Check `static-operator`, `eks-fleet-credentials` and both VM consumers. |
| B3 Composition | Separate app, package, fixture and check declarations under `nix/` and move large flake assertions into `tests/`. Preserve [the restricted renderer](nix/eks-renderer.nix) and audit whole-flake source references separately. | Compare A0 by system. No group logic cloned, no installer importing EKS test fixtures, no ambient state copied. `test-terraform` remains a test application. Keep existing checks or replace source greps with equally strong behavioral controls **before** extraction. |

## C — Separate programs from packaging

**C0 · Lead, after B3.** Publish a tested bridge for explicit fixture inputs: immutable paths/flags as data, clients, evidence readers, machine handles and cleanup. Inventory fragment consumers and bind every existing scenario name to its expected checks. Lead owns multi-driver `tests/fleet/` helpers and the source allowlist. Keep the candidate VM’s packaged `settlement.py` usable as helpers change.

Run C1–C4 in parallel from C0; integrate in ID order. Then C5, C6 and C7 in order. Do not combine a path move with new protocol behavior.

| ID and owner | Exclusive scope and change | Acceptance |
| --- | --- | --- |
| C1 Commands | New `scripts/` for the three app bodies, plus `E/image.nix` entrypoint and its shell file. Reuse existing credential, helper and installation scripts. | Test packaged `$0` recursion, exit codes, quoting, stdin, traps, private permissions, pinned charts and interrupted transfers. `apps-shellcheck`, fixed smoke, EKS operator and [mock plans](docs/testing.md#configuration-and-controller-checks). |
| C2 PostgreSQL | `E/test.nix` → `tests/fleet/postgres/`. Convert generated Python, PostgreSQL-only `tests/fleet/` fragments and `tests/upstream-recovery/{budget,drain,gateways}.py` to imports. Keep derivation selection and isolated experimental overlays in Nix. | [Protocol matrix](docs/testing.md#postgresql-and-protocol-checks), A1/A2, old stream, two-process history, load, barrier release and process cleanup on failure. No generated Python control flow. |
| C3 Kubernetes tests | `E/k3s-test.nix` and its K3s-only helpers → `tests/eks/`. Pass VM objects through a thin bridge. Move the EKS operator, credential and scaling tests there too. Leave OpenTofu plans by their roots. | [Three K3s variants](docs/testing.md#kubernetes-services-and-execution), `eks-fleet-credentials`, `eks-fleet-config`. Preserve shared and paired coverage, service-node loss, real builds and independent signed recovery where applicable. |
| C4 Systemd tests | `tests/systemd-fleet/`. Replace concatenated globals with imports and explicit fixture state. | Default, peer loss, Patroni and its boundaries, managed capacity. Preserve promotion, recovery and refusal assertions, not just successful boots. |
| C5 Kubernetes adapter | `E/manifests.nix` and new `modules/eks/`. Separate resource constructors, workload rendering and networking. Keep the public facade and OpenTofu roots. | Compare serialized resources, ConfigMap names, selectors, UIDs, policies and capacity for every profile. Verify filtered renderer, old-stream and budget overlays after path changes. No new generic provider framework. |
| C6 Roster contract | `modules/hydra/`, `modules/nixos/install_role.py` and EKS entrypoint. Share the ordered successor, selection and roster plan; only the first two omit `managedSuccessorPolicy`. | Both transports produce identical ordered actions and payloads for the same inputs. Keep platform-specific checkpoints and lost-reply refusals. Do not silently change bootstrap timing. |
| C7 Lead review | Recount the five assignments, check for hidden concatenation, runtime imports from tests and remaining large embedded programs. Require all five bodies to become thin wrappers. Reject new embedded program bodies, test imports in deployed programs and implicit Python fragment dependencies with seeded negative tests. Record exceptions with reasons. Add deployment and failure diagrams to [architecture](docs/architecture.md); give each example a short install → verify → recover → teardown path to existing procedures. | Show the before/after inventory, negative controls and A0 comparison. Preserve exact fixed derivations and identity-sensitive outputs. Explain changed packaging paths; stop on unexplained drift. Rerun the full check, package, plan and VM matrix before declaring parity. |

## D — Independent implementation

These are **behavior changes**, not cleanup. Read-only design and baseline experiments can start after A0. Implement against integrated C, one feature per milestone. D1–D3 have distinct owners. The lead integrates D1 cases in `tests/systemd-fleet/capacity.py` and runs D4 last. Freeze the `modules/ec2/static_operator.py` persistence API used by D2; serialize incompatible changes. Stop at evidence or a concrete upstream request if a required guarantee is unavailable.

- **D1 Worker admission · `modules/ec2/`, `tests/ec2/`.** [Readmission evidence](docs/ec2.md#termination-evidence) must exist off-host before dispatch. Registration currently advertises the worker before inspection; another snapshot is insufficient. Prove an enforceable dispatch barrier and positive stored-route evidence even with cold peers. Retain the complete validated binding for each invocation, not just actor and revision. Test immediate demand, owner death, lost replies and identity substitution in the capacity VM. If the pin cannot enforce ordering, document the missing upstream primitive and keep replacement disabled. Never weaken the idle or peer checks.
- **D2 Listener retirement · `modules/evaluator-surge/`, `tests/upstream-recovery/scale-in/`.** Run the [three-proxy VM](docs/testing.md#exact-evaluator-removal) on `b01985aee`. The 23 offline controls and earlier single-proxy pass do not cover it. Require withdrawal, re-exposure refusal, exact exit, one delivery/release and replay. Then prove separate-host fencing, owner loss and signed output recovery with real producers. A local directory lock or drain receipt is not distributed ownership or host termination.
- **D3 EKS bootstrap · `E/installation.sh` and C1 image entrypoint.** Evaluate staged validation of A before attaching B, as on NixOS. Current EKS checks the full installation after attachment. First prove compatibility and interruption behavior; require no B write after a conflicting A, no repeated uncertain setup and explicit handling of older images. This is a design difference, not a demonstrated failure.
- **D4 Failure campaign · lead.** Keep each failed controller, producer, supervisor, worker and writer down separately. Check original and new requests, eventual progress, one result, no stranded charges, exact replay and independent signed recovery. Report unsupported cases, not just successful restarts.

## E — External gates

- **Hydra adoption:** rerun the [handoff](docs/upstream.md) against an exact published fix. Require H13 refusal and recovery, host and Pod trials through eight held/one waiting, nine deliveries, replay, zero charges, concurrent cancellation and cold signed recovery. Retain H12/H14 and ordinary routing controls. Repeat the full compatibility matrix before a separate pin decision. Until then keep separate jobset limits.
- **Provider lifecycle:** no dynamic managed EC2 membership, ASG/Spot replacement or automatic retirement until identities, provider fencing, delayed operations and retained charges are independently verified.
- **Separate authorization required:** plan cost, rollback and cleanup before AMI/SSM, RDS, ALB/DNS, SQS/DLQ, EKS metrics and Pod Identity, real Spot loss, hosted S3 and backup restoration drills. Fence old writers throughout [history handover](docs/history-upgrade.md).
