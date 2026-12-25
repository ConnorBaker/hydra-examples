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
| A0 | Lead / baseline | Captured from `a1859a7`; see [A0](#a0--baseline). |
| A1 | Recovery | Pending. |
| A2 | Admission | Pending. |
| A3 | Contracts | Pending. |
| A4 | Documentation | Pending. |
| B1 | Runtime clients | Pending. |
| B2 | Database | Pending. |
| B3 | Lead / composition | Pending. |
| C0 | Lead / fixture interface | Pending. |
| C1 | Commands | Pending. |
| C2 | PostgreSQL | Pending. |
| C3 | Kubernetes tests | Pending. |
| C4 | Systemd tests | Pending. |
| C5 | Kubernetes adapter | Pending. |
| C6 | Roster contract | Pending. |
| C7 | Lead / parity and architecture | Pending. |
| D1 | Worker admission | Pending. |
| D2 | Listener retirement | Pending. |
| D3 | EKS bootstrap | Pending. |
| D4 | Lead / failure campaign | Pending. |

**E — External gates remain closed.** No pin change, new provider lifecycle or live infrastructure operation is authorized by these milestones. See [conditions](PLAN.md#e--external-gates).

## Evidence and deviations

### A0 — baseline

The last complete run before this plan covered 52 checks, 55 packages (94 distinct registered outputs), 51 mocked plan cases and nine unchanged fixed systems. These are historical results, not a rerun.

- Captured all five app types and names per system, `lib`, EKS renderer signatures, capacity module options, dev shells, targets (x86_64 Linux 52 checks / 55 packages; aarch64 Linux and Darwin 12 checks / no packages each). Nine fixed system derivations equal the historical set. All 55 packages unchanged. Verified 88 of 94 distinct outputs with their exact registered derivations; `apps-shellcheck`, `distributed-ec2`, `listener-retirement`, `nix-lint`, `terraform-lint`, `treefmt` changed since the historical run, not counted as passes.
- [Projection](tests/baseline/projection.nix) with the pre-extraction synthetic receipts: paired, shared, legacy arguments, jobs `ci.job`/`out`, two refusals and 43 resources. [Digests](tests/baseline/projection.json) cover full payloads, including generated names and both installation identities. Review the [renderer allowlist](nix/eks-renderer.nix) separately from its packaging path.
- Empty arguments in a disposable directory: both deployers, termination and history return 2, no stdout, usage on stderr. `test-terraform` is not a help command. All four disposable roots initialized offline (AWS 6.75.0, archive 2.8.1); mocked plan run initially deferred for capacity. PostgreSQL 18.7, KVM API 12 and exact registered production libraries verified for `04b6476b6`, `6ba895d11`, `b01985aee`, `d51f7ce16`.
- Run [the comparison](docs/testing.md#refactor-baseline) on every integration. Pin changes and live infrastructure remain excluded.
- Lead `20261221-192008-b07c13`, review `20261225-235518-6995fd`. Added formatter systems, option defaults and real saved legacy replay after review. Mutation controls caught changed defaults, systems, missing apps/checks and disabling legacy compatibility. Independent recheck passed.

### Design reviews only

Read-only D1 `20261225-235654-5a0fba`, D2 `20261225-235654-5a6f14`, D3 `20261225-235654-0373fb` on `a1859a7`. No D implementation before C integration.
