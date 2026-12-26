# Fleet execution ledger

[Agreed plan](PLAN.md) · [Architecture](docs/architecture.md) · [Local checks](docs/testing.md) · [Upstream requests](docs/upstream.md)

The plan is frozen against [a1859a7](https://github.com/ConnorBaker/hydra-examples/blob/a1859a791e242a97aaa49de66d4771616bdbebed/WIP.md). Keep its twenty assignments here through completion, including failed experiments and open gates. `sha256sum PLAN.md` must report `a868c4f1ecc5e1eeee29e6f31da1018daac9a33d8fb69959092c12a2a4ad6271`. Check a proposed change against both the card and the evidence below. Record a scope or dependency change explicitly before acting on it. No amendments so far.

**Rules.** Start each wave at a common integrated commit. Record sessions and revisions below; `self` means the commit introducing that entry. Only a reviewed change with evidence can be marked verified. An expected blocker, a capacity deferral (exit 75), a cached result and a fresh pass are different outcomes. A code-only rollback reverts the milestone, not live state.

## Deployment status

Keep [grouped `57fd6fd54` and fixed EC2 `d289fb774`](flake.lock). The three fresh examples share evaluator listeners, **not** admission budgets. NixOS HA keeps workers running; managed EC2 stops and starts persistent slots; EKS scales services and builders separately. No deployed evaluator retirement, live AWS acceptance or general permanent-machine-loss guarantee.

[Hydra `d51f7ce16`](docs/upstream.md#revision-boundaries) is a tested candidate, not a pin. H12 sealed pages and drain, H13 gateway/redirect controls and H14 idle/busy migration passed locally. H13 same-name database replacement and H15 admission starvation, cold recovery and incorrect backlog reporting remain blockers. Concurrent takeover cancellation is unverified. Keep [upstream requests](docs/upstream.md) separate from this plan.

## Assignments

| ID | Owner / outcome | State and evidence |
| --- | --- | --- |
| A0 | Lead / baseline | Captured `a1859a7` in `5f559ad`; see [A0](#a0--baseline). |
| A1 | Recovery | Integrated `219a859` by `20261225-235854-ab660c`; strict and three historical runs confirmed. |
| A2 | Admission | Integrated `63a42d4` by `20261225-235854-9ddab8`; simulated only, candidate runs outstanding. |
| A3 | Contracts | Verified `1869308` by `20261225-235854-2fbd2f`, including packaged commands. |
| A4 | Documentation | Verified `d57ebcb` by `20261225-235854-980bf3`, including the sandbox at `1869308`. |
| B1 | Runtime clients | Integrated `85ce16d` by `20261226-002131-681567`; test and runtime now share one client. |
| B2 | Database | Integrated `e67083d` by `20261226-002131-52dd4f`; verified both wrappers on PostgreSQL; VMs pending. |
| B3 | Lead / composition | Integrated `4ca4be7` by lead; interface and payload comparison passed. All nine fixed derivations match; 64/97 outputs cached. |
| C0 | Lead / fixture interface | Integrated `87871b3` by lead; fixture bridge and selector controls passed locally. |
| C1 | Commands | Integrated `08d8f5d` by `20261226-004755-067c4d`; packaged command checks passed. |
| C2 | PostgreSQL | Integrated self by `20261226-004755-5d1d7f`; isolated tests passed. Real protocol matrix outstanding. |
| C3 | Kubernetes tests | Assigned `20261226-004756-ebc226` on `87871b3`. |
| C4 | Systemd tests | Assigned `20261226-004755-cbc3ea` on `87871b3`. |
| C5 | Kubernetes adapter | Pending. |
| C6 | Roster contract | Pending. |
| C7 | Lead / parity and architecture | Pending. |
| D1 | Worker admission | Design: [H16](docs/upstream.md#h16-worker-readmission-before-dispatch) requests a barrier; no VM proof. Replacement stays off. |
| D2 | Listener retirement | Design: 23 fresh local controls passed. Three-proxy VM and separate-host fencing outstanding. |
| D3 | EKS bootstrap | Design: fresh-image capability and a live A checkpoint before B. No behavior change yet. |
| D4 | Lead / failure campaign | Pending. |

**E — External gates remain closed.** No pin change, new provider lifecycle or live infrastructure operation is authorized by these milestones. See [conditions](PLAN.md#e--external-gates).

## Evidence and deviations

### A0 — baseline

The last complete run before this plan covered 52 checks, 55 packages (94 distinct registered outputs), 51 mocked plan cases and nine unchanged fixed systems. These are historical results, not a rerun.

- Captured all five app types and names per system, `lib`, EKS renderer signatures, capacity module options, dev shells, targets (x86_64 Linux 52 checks / 55 packages; aarch64 Linux and Darwin 12 checks / no packages each). Nine fixed system derivations equal the historical set. All 55 packages unchanged. Verified **94 of 94** distinct outputs with their exact registered derivations. 88 were cached; `apps-shellcheck`, `distributed-ec2`, `listener-retirement`, `nix-lint`, `terraform-lint`, `treefmt` changed since the historical run and passed on rebuild.
- [Projection](tests/baseline/projection.nix) with the pre-extraction synthetic receipts: paired, shared, legacy arguments, jobs `ci.job`/`out`, two refusals and 43 resources. [Digests](tests/baseline/projection.json) cover full payloads, including generated names and both installation identities. Review the [renderer allowlist](nix/eks-renderer.nix) separately from its packaging path.
- Empty arguments in a disposable directory: both deployers, termination and history return 2, no stdout, usage on stderr. `test-terraform` is not a help command. All four disposable roots initialized offline (AWS 6.75.0, archive 2.8.1); after capacity deferral all **51 mocked tests** passed (9 + 10 + 19 + 13). PostgreSQL 18.7, KVM API 12 and exact registered production libraries verified for `04b6476b6`, `6ba895d11`, `b01985aee`, `d51f7ce16`.
- Run [the comparison](docs/testing.md#refactor-baseline) on every integration. Pin changes and live infrastructure remain excluded.
- Lead `20261221-192008-b07c13`, review `20261225-235518-6995fd`. Added formatter systems, option defaults and real saved legacy replay after review. Mutation controls caught changed defaults, systems, missing apps/checks and disabling legacy compatibility. Independent recheck passed.

### Design reviews only

Read-only D1 `20261225-235654-5a0fba`, D2 `20261225-235654-5a6f14`, D3 `20261225-235654-0373fb` on `a1859a7`. No D implementation before C integration. Independent H16 review `20261226-000136-275158`: same-actor reopen can preserve both the grant count and directory revision. Require a separate activation token.

### Wave A — `5f559ad`

All four component checkouts start from this SHA. During setup the eight existing runner controls and 23 offline retirement tests passed. The latter do not cover a delayed stale proxy enable after withdrawal, owner death, or a missing process after an uncertain removal. D2 needs fencing of the actual route mutations, not another directory lock. D3 must positively negotiate image support before the first write and retain recoverable per-stage intents. Neither design has passed VM acceptance.

- **A1** — [Recovery diagnostics](docs/testing.md#recovery-diagnostics). Review `20261226-001014-d5bf73` and recheck: count all 17 interrupted-install cases, four cutovers and successful recovery states, not just absence of `BLOCKER`. Thirteen local tests passed including fixture selection, exact OID refusal, mutation and replay controls. Reviewer and lead rejected missing trials and unlabelled `128/129`. Normal mode verifies historical observations; `--strict` requires complete selected coverage without blockers. Real PostgreSQL 18.7: strict `d51f7ce16` exited 1 after all suites with four H13 blockers only. Historical `04b6476b6`, `6ba895d11` and `b01985aee` reproduced the original failure counts. Host deferred the remaining `d51f7ce16` historical run. A future fixed SHA needs separate fixture review; its database refusal is not yet runtime-verified.
- **A2** — [Isolated admission probes](docs/testing.md#isolate-the-h15-failures). Review `20261226-001014-1a7d28`: reject duplicate inspector fields and missing policy keys. Tested both in isolation; 40 supported and 320 invalid Nix option combinations classified correctly. Simulated roster, backlog, receiver and 16 race controls passed, including reversed lanes and a residual charge rejection. No production policy change. Host/Pod trials with real Starts and exact historical matrix still required. An observation with blockers is not a strict pass.
- **A4** — [Documentation check](tests/docs/) reviewed by `20261226-001014-3ed64c`. Ran the full parser on a private checkout of the index (including the new probe instructions). All 11 guides and 24 deliberate mistakes passed their positive/refusal expectations. Fixed a bare restore-guide `fleet install NAME` reference. In separate test copies, deleting D4 or changing both the plan and its ledger checksum failed for the intended reason. This is a check of documented conventions, not a general shell interpreter. No live operator snippets executed.
- **A3** — [Platform contract](tests/contracts/) reviewed by `20261226-001145-a694c0`. Paired and shared projections, ten ordered actions per platform, 35 + 39 refused inputs, both baseline packaged CLI refusal sets and 17 seeded changes checked. Reviewer rechecked the complete journal trace, login assignment and indirect credential paths. Also caught a change from mode `0400` to `0644` in the private PostgreSQL copy. These are rendered contracts with synthetic receipts, not live role or service acceptance.

Combined `1869308`: `documentation` and `fleet-contracts` both built in the offline sandbox. Verified each output against its registered derivation. These builds include the packaged fixed canary and real CLI dispatch refusals, not live installations.

### Wave B — `1869308`

The four Phase A components are integrated. Continue independent source work during host deferrals; do not treat upstream adoption, the runtime matrix or VM parity as implied by these contracts.
- **B1** — [Client](modules/hydra/runner.py) and [smoke](examples/eks-fleet/smoke.py) moved byte-for-byte. The EKS config check now imports the **packaged** smoke client. Verified its bytes, 23 fleet tests, 24 distributed-operator tests and nine service-pool tests, including crash after acceptance. Review `20261226-002539-5958dc`: added complete per-lane handle and replay checks. Dropping replay or substituting the other lane’s path or trigger now fails. The worker also compared eleven synthetic smoke CLI cases. No operator helper import from tests. `test-terraform` is deliberately a test command. VM and full packaged coverage tracked separately.
- **B2** — Moved [shared SQL](modules/hydra/bootstrap-rds.sql) unchanged (Git blob `8793db3e`); fixed managed EC2 remains distinct. The installer, credential check and both VM consumers now reference the same input. Rendered both wrappers; only the reserved observer and supervisor names differ. Review `20261226-003102-da630f` and recheck: added separate fresh installs, bounded prompts, membership/default ACL snapshots and explicit grants. The static wrapper must allow the two fleet-only names. [PostgreSQL contract](tests/ec2/bootstrap_contract.py) passed in the sandbox at `e67083d`, including both fresh clusters, occupied states, withdrawal of the final lock at reconnect and EKS replay on each. Verified all eight exact outputs including `static-operator`, `eks-fleet-credentials`, `eks-fleet-config`, `distributed-ec2`, `apps-shellcheck`, `fleet-contracts` and `documentation`. VM execution still pending.
- **B3** — [Flake](flake.nix) 993 → 197 physical lines. Review `20261226-003441-476e11` at `e67083d`: five commands, all 47 assertions, 13 aliases, old-stream gates and source controls retained. Compared target names on all three systems, paired/shared and saved legacy cases, both refusals and all 43 resources. `nix/eks-renderer.nix` unchanged. Full source consumers include EC2, `test-terraform` and tree checks. The EC2 test directory now includes `config.nix`. Use Git inputs, not a path flake over operator state. The pre-existing `ec2-actuator` workload reference is x86-only; non-x86 name parity is **not** a derivation test. No change to that contract in this move. Compared against A0 (`4ca4be7`): identical nine fixed systems, 55 packages and original 52 checks retained, three new checks. Verified 64 of 97 exact outputs from cache; **not** 97 passed. Changed inputs trace to test directories, PostgreSQL and VM drivers, packaged commands (including the whole source where required), lint and formatting. The two unaffected commands retained their paths. Rerun changed outputs on integrated C.

### C0 — explicit fixture boundary, base `4ca4be7`

- Common [modules](tests/fleet/fixture.nix): `runner`, `settlement`, `release` and `rescue` serve PostgreSQL and both VM drivers; `artifacts` and `bootstrap` serve both VM drivers, `late_report` serves PostgreSQL and systemd, `patroni` serves systemd and the separate database VM. The candidate removal VM retains the standalone settlement reader. No shared helper depends on source concatenation. Temporary VM aliases stay until C3/C4. [Inputs and lifetime](tests/fleet/fixture.py) pass explicit machine bindings, immutable paths/flags and per-run cleanup. Storage calls bind one machine; all 16 final comparisons take the caller's recovery book.
- The [registry](tests/fleet/scenarios.json) covers 61 PostgreSQL names (including client-only and two-process history), three K3s, five systemd and 13 aliases. The lead retains the source list and selection tests. Direct [candidate probes](docs/testing.md#packaged-candidate-probes) are not public outputs. Verified 28 unit cases, including five bridge controls, Ruff and ty on the nine packaged helpers, and all 69 selectors. Review `20261226-004308-a79b61`: added direct hash and gateway regex imports, conditional K3s import and revision-role refusals. Static name comparison using 69 cached programs (60 PG plus the eight fleet VMs and standalone Patroni) found no further missing names. Not a rerun of those scenarios. VM tests and full package checks remain open.

### Wave C — `87871b3`

- **C1** — [Commands](scripts/) and the [image entry point](examples/eks-fleet/entrypoint.sh) now consume immutable bindings. The EKS deployer gets ten allowlisted helpers, separate from the restricted renderer. No change to EKS bootstrap sequencing. Before/after normalized render comparison included both image variants, both chart pins, six runtime Nix queries and Terraform cleanup. Rendered the real three command bodies; ShellCheck with source helpers, identical usage and local dispatch passed. Five injected faults (omitted cleanup, ignored transfer interruption, unquoted inventory, permissive settings and crossed stdin) all failed against both the baseline and extracted EC2 commands; the latter preview reused the baseline operators. Review `20261226-005806-bedf3b` confirmed the matching scripts and found one mock selector relying on the old store filename. Updated that selector in the lead checkout for C1; carry it into the C3 move. See packaged replay below. Mocked plans are a separate gate.
- **C1 packaged evidence** — `08d8f5d`: seven registered outputs verified, including `apps-shellcheck` with interrupted activation, `eks-fleet-config`, `eks-fleet-credentials`, `fleet-contracts`, `documentation`, `fixture-bridge` and `bootstrap-contract`.
- **C2** — [PostgreSQL](tests/fleet/postgres/) loads immutable paths and flags, an explicit lab and optional candidate probes. All 23 fragments converted; no generated Python. Normalized comparison retained 766 assertion expressions, all 62 distinct failure texts in the cached drivers, 60 Python selections, both nested history legs and the client-only shell case. Review `20261226-010706-d83944` found the five-second timeout could expire while joining a blocked reader, before isolated groups were stopped. The reviewer confirmed the fixture now stops child groups before joining, even during launch. Filesystem cleanup requires unwinding the stack. 34 unit tests, isolated imports, type and selector checks passed. CLI refused a malformed observation and returned 143 on SIGTERM; each path released both producer barriers. These are local controls, not the [protocol matrix](docs/testing.md#postgresql-and-protocol-checks).
