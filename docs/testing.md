# Testing Hydra examples

Run from the repository root with Bash and Nix flakes. These commands use local fixtures and **do not require an AWS deployment**. Use a clean, private environment without live credentials. Mocked providers may still require downloading tools and plugins. Keep tests separate from operator state. [WIP](../WIP.md) records the last full run and what's unverified; this guide explains what to run and what constitutes a pass.

- [Start locally](#start-locally) · [PostgreSQL and protocol checks](#postgresql-and-protocol-checks) · [Fleet drills](#fleet-drills)
- [Candidate diagnostics](#recovery-diagnostics) · [Listener and gateway probes](#packaged-candidate-probes) · [Shared budget](#shared-budget-trial) · [Exact evaluator removal](#exact-evaluator-removal)

## Start locally

Use x86_64 Linux. The full suite requires KVM, sufficient disk and memory, and a builder that permits `kvm`. Run **one VM suite at a time**, not alongside another build or memory-heavy work. `--max-jobs 1` serializes Nix builds, not the guests inside a test. `--cores 1` doesn't limit their virtual CPUs. For cached inputs add `--offline --builders '' --no-write-lock-file` to build commands. An unavailable input is not a test result.

```sh
# Mocked OpenTofu tests, validation, TFLint and EC2 inventory/installer checks
nix run .#test-terraform
# Selected non-VM checks, without starting the full suite
nix build --no-link -L --max-jobs 1 --cores 1 \
  .#checks.x86_64-linux.{apps-shellcheck,ec2-config,distributed-ec2,lambda-trigger,static-operator,listener-retirement}
# Full standard checks, including the standard VM rows below
nix flake check --max-jobs 1 --cores 1 --no-write-lock-file -L
```

`nix fmt` **writes** formatted files. Use the `treefmt`, `terraform-lint` and `nix-lint` checks for verification. [The flake](../flake.nix) distinguishes [`checks.x86_64-linux`](../nix/checks.nix) from [opt-in packages](../nix/packages.nix). Building the checks alone doesn't run every package or the candidate experiments.

`nix build --no-link .#checks.x86_64-linux.architecture` checks the Git-filtered source. The [boundary test](../tests/architecture.py) parses Nix without evaluating it and limits remaining multiline strings by file, count and size. Read the reasons in `LIMITS` before reviewing an exception. Short store bindings, VM machine adapters, data and bounded shell fixtures are intentional. The guard also rejects examples imported by the common Hydra model, test dependencies in deployment code, inline Python assembly and implicit global state. The OpenTofu test app and two diagnostic package imports are explicit exceptions. Ruff checks undefined names in tests and ShellCheck checks the extracted credential, staging and VM cache scripts. These source checks catch common regressions, not arbitrary dynamic imports; keep the packaged and guest tests.

For release evidence record the input revision and local differences, lock file, command, machine resources, exit status, exact derivation and registered output. A cached result can be valid for identical inputs but isn't a fresh run. For example, after a successful check:

```sh
target=.#checks.x86_64-linux.shared-evaluation
drv=$(nix eval --offline --no-write-lock-file --raw "$target.drvPath") || exit 1
result=$(nix build --offline --no-write-lock-file --no-link --print-out-paths "$target") || exit 1
nix-store --check-validity "$result" && test "$(nix-store -q --deriver "$result")" = "$drv" || exit 1
nix log "$drv"                       # where the build log is retained
```

[Commands](../nix/commands.nix) export the five applications. Use a Git flake reference, never `path:.` on a checkout with local state. Only EC2 needs the full Git flake at deployment time; the EKS installer uses the [filtered renderer](../nix/eks-renderer.nix). `test-terraform` intentionally needs the full source for the EC2 plan comparison, as do repository-wide checks. [Protocol fixtures](../nix/fixtures.nix) select installed and transition revisions; the [fixed EC2 input](../nix/fixed-fleet.nix) is synthetic. The [EC2](../tests/ec2/config.nix) and [EKS](../tests/eks/config.nix) assertion sets remain checks, not installation inputs.

### Refactor baseline

Run `python3 -IB tests/baseline/compare.py` at the root to check the [plan](../PLAN.md), ledger card coverage, synthetic paired/shared/legacy configurations, identities, refusals and serialized resources. The [profile matrix](../tests/baseline/profiles.nix) exercises paired/shared routing, legacy/load pools and built-in/external staging via the restricted renderer, plus the fresh four-slot elastic and external listener-growth overlays (529 resources across ten profiles). The [receipt inputs](../tests/baseline/receipts.json) were captured before refactoring. Do **not** update snapshots to make a change pass. The restricted renderer's store path is reported separately; check its allowlist on packaging moves. The [A0 comparison](../tests/baseline/compare.py) expects exactly the five added checks and the [pre-release renderer changes](../WIP.md#pre-release-cleanup); other interface changes fail.

### Reproducible acceptance

Use the [phase runner](../tests/acceptance/run.py) instead of manually capturing and comparing two output maps. Run at the root of a clean, trusted clone containing `a1859a791e242a97aaa49de66d4771616bdbebed`. Use x86_64 Linux with Python 3.12+, Git, Bash, jq, Nix with the locked inputs cached, and the [diagnostic prerequisites](#recovery-diagnostics) for candidate work. Use a Python environment with `psycopg2` for `fenced` and `replan`. The tests do not request provider credentials.

```sh
umask 077
state=$(mktemp -d)
accept() { python3 -IB tests/acceptance/run.py --state "$state" "$@"; }
# Choose one command at a time. Save the path to $state to resume later.
accept inventory
accept public fleet-contracts eks-fleet-credentials
accept cli
accept plans --mirror /absolute/path/to/approved-unpacked-mirror
accept guests builder-cache
accept candidate --hydra ../hydra --candidate ca20fdf8d strict hosts-a-trial
accept admission --hydra ../hydra --candidate ca20fdf8d activation_setup fenced replan
```

| Phase | Complete selection when names are omitted |
| --- | --- |
| `inventory` | [Compare](../tests/baseline/compare.py) the plan, projections and ten profiles, nine system derivations, exports, options, application interfaces and [public targets](../tests/baseline/outputs.nix). Check 57 checks + 55 packages − 13 exact aliases = 99 distinct outputs. Inspect changed paths. Nothing is built. |
| `public` | All 89 non-VM outputs once each. Uses the same inventory as `guests`. |
| `cli` | Four packaged operator commands without arguments (exit 2, usage on stderr only) and the [negative dispatch contract](../tests/contracts/cli.sh) in empty directories. |
| `plans` | The fifth application in a disposable Git archive, with a private cache and only the supplied filesystem mirror. Validate all four named roots and 9 + 10 + 19 + 13 mocked cases, both installer guards and lint. Retain versions and digests of installed provider binaries, checked against the operator-approved mirror. |
| `guests` | [Ten public guests](#fleet-drills), `loss-controller`, `loss-producer`, `loss-worker`, `loss-writer`, `loss-supervisor` and `surge` (uses `b01985aee` in `--hydra`). Require [case-specific observations, complete test script and cleanup](../tests/acceptance/evidence.py), not just a store path. |
| `candidate` | [44 cases](../tests/acceptance/cases.py) per exact SHA: `strict` (H12–H14), `gateway`, `drain`, `basic`, then `hosts`/`pods` × `a`/`b` × `trial`, `backlog`, `receiver`, `roster-2`, `roster-3`, `roster-4`. Add `-unpooled` to receiver and each roster for the matching controls, e.g. `pods-b-roster-2-unpooled`. |
| `admission` | `takeover`, `activation_setup`, `fenced` and (only on `ca20fdf8d`) `replan`. These [standalone comparisons](#h16-activation-and-supervisor-recovery) do not count toward 44. |

The two candidate phases default to `ca20fdf8d`. Select `2d7e82797` separately. Full reviewed SHAs also work. Historical blockers **stop** the phase; select unaffected cases explicitly. A standalone comparison exiting 1 is not acceptance. See its log to distinguish a demonstrated blocker from an error.

Use a private state directory **outside** both repositories. Results are grouped by examples commit, phase, candidate where applicable, and case. Rerunning the same selection checks the recorded inputs, files, hashes and output registrations; it does not replay a failed or interrupted job. Inspect the original directory before choosing a fresh state directory. A retained receipt is local evidence, not a signed attestation. `already registered` and `newly registered` describe store state, not necessarily fresh execution. The `architecture` check runs the synthetic tests; they do not launch real guests or establish acceptance.

The [local scheduler](../tests/acceptance/local.py) uses one job/core, no remote builders or substitutions, a shared Git lock and host memory/guest checks. Use `--lock /absolute/path/to/shared-lock` to coordinate other clones and schedulers. Reserve resources with other users first. Exit 75 means **deferred**, not passed or failed. Each phase stops at its first non-pass. Never start an independent heavy command alongside it.

### Configuration and controller checks

- `documentation` runs the [offline guide audit](../tests/docs/) on the tracked flake source. It parses shell and Nix snippets without executing them, checks local links and anchors, compares examples with the app, package and check names, and verifies the documented operator forms and deployment defaults. Its in-memory mutations must fail for the intended reason. It doesn't fetch remote links or prove a cloud command works.
- `fleet-contracts` compares [paired and shared installations](../tests/contracts/) on grouped EC2 and EKS against independent expectations. It captures journal targets, setup and attachment, all six roster actions and the per-role privileges, with deliberate changes that must fail. It also checks legacy replay and both packaged deployers in disposable directories. [Mocked EC2 dispatch](../tests/contracts/command.sh) checks recursive inventory over stdin, state paths with spaces, private permissions, cleanup on failure and no activation after an interrupted transfer. It does not provision a real cluster.
- [Mocked plan driver](../scripts/test-terraform.sh): both EC2 roots, the shared EC2 module and EKS. [EC2 cross-check](../tests/ec2/plan.nix) substitutes distinct synthetic instance and disk IDs for repeated mock values. It evaluates complete NixOS derivations for the fresh 9/12-host and compact 8/11-host layouts, checks addresses, firewall, service selection and proxy syntax on controllers and workers, and checks refusal by the wrong installer. Evaluation does not build, import or boot an AMI.
- `fixture-bridge` checks the [allowlisted host helpers](../tests/fleet/fixture.nix), [immutable arguments and cleanup](../tests/fleet/fixture.py) and the [driver calls](../tests/fleet/scenarios.nix) selected by [69 names and 13 check aliases](../tests/fleet/scenarios.json). It checks the arguments passed to the driver constructors, not their execution. Run the [candidate-only](#packaged-candidate-probes) drain, gateway, separate-limit and host/Pod trials independently: they aren't public flake outputs.
- `bootstrap-contract` checks the [packaged EC2 preflights and shared SQL](../tests/ec2/bootstrap_contract.py) on private PostgreSQL 18. A separate session observes lock ownership through creation and release at reconnect. Test each reserved name in isolation, verify the seven owners and effective privileges, and repeat the shared installation. The single-jobset managed EC2 SQL remains separate.
- `distributed-ec2` and `lambda-trigger`: [HTTP framing, canary, queue replay, power and installer controls](../tests/ec2/test_distributed.py), [real spare child processes with controlled observations](../tests/ec2/test_service_pool.py) and [batch handling](../examples/managed-ec2/lambda/test_trigger.py). `static-checkpoints` and `static-operator` cover interrupted provisioning and missing, incompatible or regressed evidence. `capacity-election` uses separate PostgreSQL sessions, privileges, owner loss, stale versions, rollback and heartbeat checks.
- `eks-fleet-config` checks the rendered legacy and fresh fleets, resource budgets and invalid rosters. `eks-fleet-credentials` exercises actual bootstrap SQL over TLS/SCRAM, login repair and private service files. The operator tests with simulated OpenTofu and cluster replies check immutable keys, UIDs and refused submissions; they aren't a hosted install.
- `ec2-termination` uses [botocore stubs](../tests/ec2/test_termination.py). `ec2-lifecycle` is an [in-memory model](../tests/ec2/test_lifecycle.py), not an ASG. `ec2-actuator` feeds [real queue projections](../tests/fleet/postgres/queue_snapshot.py) into a [separate PostgreSQL election lab](../tests/ec2/elected.py). The provider is [simulated](../tests/ec2/simulated_provider.py). Require a version and owner check, a durable named intent, unchanged survivors across groups, and positive termination, not group absence. Check delayed arrival, takeover and lost replies. A model ticket is not an AWS idempotency key.

## PostgreSQL and protocol checks

Use fresh fixture databases. These tests use real Hydra clients and PostgreSQL, but several deliberately control reports or worker results. They check routing and accounting, not necessarily builds. Every ordinary Nix target is expected to **pass**: a refusal test must match the intended error and verify unchanged state, not fail the build on purpose.

```sh
nix build --no-link -L --max-jobs 1 --cores 1 \
  .#checks.x86_64-linux.{eks-fleet-postgres,eks-fleet-postgres-load,shared-evaluation,evaluator-outage-safety} \
  .#checks.x86_64-linux.{evaluator-transition,evaluator-transition-legacy,registration-guard,descriptor-wire} \
  .#checks.x86_64-linux.{claim-fence,fallback-race,historical-reads,reverse-succession,reverse-capacity-control,late-evaluator} \
  .#checks.x86_64-linux.roster-{cold,retry,held,held-zero,revisit,revisit-zero}
```

| Question | What to require |
| --- | --- |
| Does installation correspond to live state? | [PostgreSQL fixture](../tests/fleet/postgres): setup, attach, ordered roster and successor policies, private TLS logins, gateway, scheduling and issuer authentication. A rescued assignment reaches `missing successful grouped realization receipt` because there's no execution here. The load variant has ten requests, eight slots and a simulated Kubernetes API. |
| Can unrelated jobsets share listeners? | [Shared evaluation](../tests/fleet/postgres/shared_evaluation.py): two source profiles, one primary, recovery through the same second journal after a replayable prefix, both transfers authenticated, original charges explicitly retired, fresh work on the returning primary and exact replay. Include uneven demand: the **separate-limits control** on the pin must queue A's fifth request while B can start. |
| What happens without a replayable prefix? | [Outage safety](../tests/fleet/postgres/outage.py): compare absence before Start, death after selection and death after Begin but before the first report. Preserve registrations and child identity, original attempts and any unresolved charges. A passing containment test **does not** mean terminal progress. [Historical reads](../tests/fleet/postgres/historical.py) compare pending and terminal states while journals disappear and return. |
| Can a different registration stream take over? | [Transition](../tests/fleet/postgres/transition.py): each incompatible v2 visit to v1 must return `P0001: missing bound scheduler roster`, once per lane, with old evidence and cursors unchanged. Original clients then finish release and delivery checks. Neither a timeout nor unexpected acceptance passes. `registration-guard` and `descriptor-wire` also check bindings and the Boolean `requiresAuthority`. For archive checks use the [history test commands](history-upgrade.md#reproduce-the-local-check). |
| Can a claimant race retirement? | [Entry](../tests/fleet/postgres/entry.py) and [fallback](../tests/fleet/postgres/fallback.py): another transaction claims or occupies the replacement after preflight. The writer must preserve a live launch; with replacement required it must leave an unused grant intact if no replacement fits. Only a separate controlled journal fence permits the claimed-loss case. |
| Can the roster grow? | [Expansion](../tests/fleet/postgres/migration.py): four to eight placements on a **predeclared** resource set. Require old children and held operations intact, one-shot and continuous revisits still transferring, both layout variants and retry controls. `roster-expansion` isn't authorization to resize a deployed root. |

### Additional comparisons

Run groups separately as needed. These are package names; some are also standard checks.

```sh
nix build --no-link -L --max-jobs 1 .#evaluator-{accounting,exhaustion,headroom-control,auto-repair,auto-settle,interleaved}
nix build --no-link -L --max-jobs 1 .#evaluator-{prestart,repair-only,upgrade} .#parallel-{transfer,mismatch,unmatched,conflict}
nix build --no-link -L --max-jobs 1 .#checkpoint-{registration,report} .#checkpoint-poll-{registration,report,unavailable}
nix build --no-link -L --max-jobs 1 .#scheduler-stop .#charged-stop .#postgres-linkage .#roster-{before-install,native-refusal}
```

- [Evaluator release](../tests/fleet/release.py) and [headroom](../tests/fleet/postgres/exhaustion.py): reverse the source, retain previous charges, distinguish a fifth unit from retirement and require first-visit success even if older holds remain. Check late/conflicting reports. [Deterministic parallel replay](../tests/fleet/postgres/parallel_journal.py) compares the exact prefix, matching and missing selected outputs. The within-v1 [upgrade probe](../tests/fleet/postgres/upgrade.py) uses a test-only schema adapter, not an approved rollout.
- [Checkpoint races](../tests/fleet/postgres/checkpoint.py): two reconcilers visit the same work. A failed visit can coexist with one correct transfer by the peer. Verify one child, exact cursor advancement and preserved grants. Distinguish `--poll-roster` verifying the committed child from `--visit-roster` reporting failure. A blocked verification read must retain the original failure classification.
- [Scheduler shutdown](../tests/fleet/scheduler_stop.py): compare TERM to the main process versus the entire group during an idle wait and blocked SQL pass, both with and without charged work. Keep backend activity and transaction evidence. `postgres-linkage` checks runtime linkage; test TLS/SCRAM with the actual service files as well.

For performance investigations use the [scheduler driver](../tests/fleet/postgres/scheduler_profile.py). Compare same-demand and variable-roster cases separately from heavy contention. Keep per-pass timings, database activity, proposal, grants and stderr. The singleton case tests protocol support, not the deployment minimum.

```sh
nix build --no-link -L --max-jobs 1 --cores 1 \
  .#scheduler-profile-{cli,pilot,1,2,4,8,16,32,one-lane,demand,held,busy,native,recovery}
nix build --no-link -L --max-jobs 1 --cores 1 .#scheduler-profile-pair
```

## Fleet drills

**One command at a time.** The first four below are standard checks; the rest are separate packages. The table describes previously exercised local scenarios and the evidence to demand on rerun, not test results for every new checkout. Guest RAM excludes host, QEMU, Nix and filesystem overhead. Check the [systemd](../tests/systemd-fleet/default.nix) and [K3s](../tests/eks/k3s-test.nix) definitions before scheduling. In particular the eleven-guest run alone configures 58 GiB and 34 vCPUs.

| Command after `nix build --no-link -L --max-jobs 1` | Guests | Main boundary |
| --- | ---: | --- |
| `.#checks.x86_64-linux.builder-cache` | 1 | Fixed EC2 builder-side cache publisher, not native grouped publication |
| `.#checks.x86_64-linux.grouped-patroni` | 6 | Journal provisioning and SQL over synchronous promotion, three members and three clients |
| `.#checks.x86_64-linux.systemd-fleet` | 9 | Paired two-controller restore, real builds, operator and disk loss |
| `.#checks.x86_64-linux.eks-fleet-k3s` | 5 | Fixed service profile, paired routing, claims, joins and evaluator succession |
| `.#systemd-fleet-peer-loss` | 9 | Opposite controller, unclaimed delay, test-only named decrease |
| `.#systemd-fleet-patroni` | 12 | Crash the writer during concurrent builds |
| `.#systemd-fleet-patroni-boundaries` | 12 | Five writer transitions across registration, placement, publication and evaluation |
| `.#systemd-fleet-capacity` | 13 | Shared routing, actual worker power cycles, automatic supervisor takeover, simulated EC2/SSM |
| `.#eks-fleet-k3s-controls` | 3 | Shared routing, real metrics and service-node loss, no builds |
| `.#eks-fleet-k3s-load` | 11 | Eight parallel builds, two waiting requests, interruption and a separate no-show |

### Isolated permanent loss

Use one **fresh** scenario per role. These [private tests](../tests/acceptance/fixture.nix) do not replace the combined drills above. Use the [acceptance runner](#reproducible-acceptance) with KVM, the grouped pin and room for the whole guest set. For example, `accept guests loss-controller` selects just the first row.

| Role (`loss-` suffix) | Guests | Cut and required progress while absent |
| --- | ---: | --- |
| `controller` | 9 | Crash the primary during A's claimed build. Replay through its peer; require the new B derivation to be fetched from the peer by the actual winner. |
| `producer` | 9 | Kill the A evaluator VM after its first committed report. Verify exact successor bytes, one delivery and explicit release against the original QEMU exit. Then submit B. Not arbitrary same-lane recovery. |
| `worker` | 9 | Crash worker1 during B. Require the [same termination, late-result and replacement checks](../tests/systemd-fleet/worker_loss.py) as the longer campaign. Worker2 finishes B and fresh A. No machine replacement. |
| `writer` | 12 | Pause reconciliation, acknowledge A and confirm synchronous replay before cutting power. The named standby must promote, keep the exact registration and serve all clients. Release the barrier and finish A then B. Never bypass a WAL refusal. |
| `supervisor` | 13 | Lose only the elected supervisor after one accepted start with its reply withheld. Submit B after the standby sees the outstanding start for A, before simulated provider boot. No duplicate start. Require all six signed recoveries on three cold receiver disks. |

The [driver](../tests/systemd-fleet/isolated.py) checks the original process exited and other running guests kept their identities. The receiver starts separately; persistent worker slots cycle deliberately in the [supervisor case](../tests/systemd-fleet/capacity.py). Check original and new handles, exactly one winning result each, no stranded charges, unchanged replay and cold recovery against the exact assignment. A failure at any boundary is not repaired by restarting the victim. The VM process is the test authority; these drills do not prove provider termination.

### Systemd restore and worker loss

The [driver](../tests/systemd-fleet/driver.py) uses PostgreSQL 18 with TLS/SCRAM, Garage S3, two controllers, two PostgreSQL evaluators, two independent workers, a diskless operator and a separate cold receiver. It pins direct SSH identities and supplies disposable credentials. Keep preparation and recovery distinct:

1. Reject stale credentials and incomplete checkpoints **before** any host transfer. Recover dropped journal, setup and roster replies only through the original matching evidence. Require unchanged active reinstall and reboot. Prove positive elected worker admission, refusal of stale invocations and continued work through either controller.
2. Hold two independent builds, partition one route, deny publication and lose the controllers and operator. Do not release on silence. Restore controllers from an independent backup, restore write access and require original requests to finish. The [queue redelivery model](../tests/systemd-fleet/driver.py) discards a mixed Lambda response, checks exact retries and conflicts and simulates redrive. The legacy handler targets a fixture lane; the grouped handler is tested separately below. Neither is hosted SQS.
3. Confirm QEMU exit before operator-directed loss recovery. Check the **next** assignment, rejected late completion, diskless restart with a new invocation, original evaluator takeover after one unrelated report, and signed recovery without the worker or signer. The [full restore](../tests/systemd-fleet/restore.py) then discards all role disks, receiver and operator, **not** the databases or Garage. Reject same-history rollback and worker activation. Four original runs must remain recoverable.
4. In the peer variant check a [delayed unused grant](../tests/systemd-fleet/unused.py) and a fifth run. The [named decrease](../tests/systemd-fleet/scale_in.py) uses real routes and QEMU exit with a **fake** provider. Check positive admission plus a closed gate, no competing charge, a matching terminated target, unchanged survivors, a new controller epoch and no duplicate command. The model cannot authorize a real scale-in.

### Managed worker capacity

The [power drill](../tests/systemd-fleet/capacity.py) boots the services in advance; it uses the packaged installer from credentials through grants, admission, tracking and canary. The application owners install observer views after disabling the bootstrap login. Check raw access denial, a real database forward, two simultaneous claims, gated queue replay, refusal of a foreign history and delayed SSM without a repeated start. Preserve both the Nix database **and files** across worker shutdown (`writableStoreUseTmpfs = false`); verify hashes after reboot.

With a zero warm floor, require two workers → zero → two → zero. Observe the spare controller's processes under demand and peer loss, not just its gateway. Keep a controller and one listener per journal down. The evaluator loss is **after** selection and release, not an interrupted producer. Accept new work on the survivor. Lose the elected supervisor after a provider request was accepted but before acknowledgement. Require the same standby process to observe the original start, admit a fresh invocation, finish the work, settle and return to zero without reissuing the request. Verify all six initial attempts used the primary journal. Three cold receiver boots must confirm six assignment receipts for two distinct outputs. This tests actual power cycles and builds, not AMI rollout, real EC2 identity or RDS failover.

### Writer loss

[Grouped Patroni](../tests/ec2/database_drills.py) distinguishes `remote_apply` from `synchronous_commit=on`. Pause replay, require the readiness and promotion guards to refuse, resume and confirm catch-up. Verify both protected journal identities after promotion and read-only rejoin. Compare idle locks after losing a client proxy with and without server-side TCP probes.

The two [application drills](../tests/systemd-fleet/promotion.py) use the same three-member database cluster, independent operator and receiver routes, and real builds. Check active charges and report bytes across a writer crash. At the five boundaries distinguish a commit waiting for synchronous replication from a blocked insert. Test committed registration, placement before claim, denied publication and evaluator interruption. Rejoin each old writer before the next loss. Check rejected untrusted transitive input, no launch before the missing archive returns, discarded successful Garage replies, exact replay, one release per obligation and four independently recovered signed outputs. These tests do not establish exactly-once physical publication or promotion past an incomplete WAL tail.

### Kubernetes services and execution

`fleet-contracts` requires both retired combined commands to exit 2 without writes and runs [both staged routes](../tests/contracts/staged.sh) with the filtered Nix renderer, installer and image entry points. The test supplies simulated Kubernetes, database observations and Hydra processes. Require exactly two journal writes and one setup and attachment on success, zero new writes on pending/completed replay, and no attachment on an invalid or unavailable first observation. `eks-fleet-credentials` tests the packaged CLI, including old image and ambiguous Pod refusals before creating a temporary Secret. The [guest](../tests/eks/k3s_driver.py) additionally checks that a lost pending record cannot trigger setup and both successful writer UIDs survive roster recovery.

- [Three guests](../tests/eks/k3s_controls.py): real metrics-server, five HPAs and external staging. Require `SuccessfulRescale` events with original Pods preserved, rejection of a changed evaluator template and normal eviction after crashing the second service node. All six service roles must return on the survivor. The planner grows from two to three and returns to two after stabilization; the primary listener pool stays at three. Submit both jobsets, verify delivery on the primary with no recovery attempts. No builder or active producer was lost. This is not API-server or EKS add-on failover.
- [Five guests](../tests/eks/claim_race.py): fixed services, paired routing, built-in staging, two cold worker Deployments. Require both requests for a replica in one observation within 120 seconds. Keep `Activation +` and the sequential ledger observations if delayed. Race the actual operator against a late live claim. Preserve that launch. Inject a separate controlled journal fence, verify original container/cgroup exit and reject a wrong UID. Contrast a whole-action join and release before new placement. Roll coordinators on one service node. Require four recovered registrations, including a successor. In the [paired drill](../tests/eks/k3s_burst.py) keep evaluator A at zero with no Pods through fresh B and its recovery; only then restore A and replay all four handles. The earlier service-node fault makes this a combined drill.
- [Eleven guests](../tests/eks/k3s_load.py): fixed, paired fleet with [external HTTPS staging](../tests/fleet/external-staging.nix). Replace both scaler Pods; correlate eight running build processes with claims and leave two waiting. Terminate one claimed Pod, replan without a fallback, then place the released request with its verified original UID. Recover ten paths after scale-to-zero. On the surviving service node add a separate unscheduled eleventh job. Retire its unused grant, allow the original Pod to arrive late and require only the replacement to fetch the signed inputs and launch. Verify eleven outputs across thirteen assignments. Nodes already exist: no test of Spot supply or EC2 scale-out.

For both build drills check [signed artifacts](../tests/fleet/artifacts.py), native results, winner and assignment-specific reference, not only Pod or queue counts. `GET` failures under publication and simultaneous activation delays are [separate investigations](upstream.md#other-issues). Never resubmit a trigger to make the test progress. Do not publish mutable test sources as deployment images.

For the fixed service profiles, the [budget check](../tests/eks/service_budget.py) compares node allocatable resources and measured Pod requests, including init containers. The submitter reserves the unused share of the overhead allowance. Require the initial evaluators on separate zones, record which one moves, roll coordinators on the survivor and verify new submissions there. This tests placement, not actual EKS overhead.

### Upstream PostgreSQL evidence

To distinguish a Hydra fixture result from a fleet run, verify the exact registered shard and inspect the retained log. Use the absolute path to the trusted Hydra checkout. This command evaluates the derivation and reads local evidence only; an absent output or log is not a pass.

```sh
set -eo pipefail
rev=2d7e82797b49324a626f13d0dbf04c6288ab1939
ref="git+file://$(realpath ../hydra)?rev=$rev#checks.x86_64-linux.lean-laws.shards.postgres-core"
drv=$(nice -n19 nix eval --offline --builders '' --max-jobs 0 --cores 1 --no-write-lock-file --raw "$ref.drvPath")
out=$(nix-store -q --outputs "$drv")
nix-store --check-validity "$out"
test "$(nix-store -q --deriver "$out")" = "$drv"
nix log --offline "$drv"
```

Check the actual completion lines for `HostGroupFencedActivation`, `SharedGroupEvaluationBudget`, `SetupPrecommitRecovery`, `SealedMultiPageRecovery` and `PrejoinCrossVersionReplay`, not just their filenames. [H16](upstream.md#h16-worker-readmission-before-dispatch) lists the additional attachment, replacement and expansion cases; inspection is not an attach attempt. Run the downstream protocols separately.

## Recovery diagnostics

Use these **local candidate experiments**, not production databases, for the [Hydra handoff](upstream.md). The commands here and below assume x86_64 Linux, a trusted local Git clone at `../hydra`, the named commits, cached inputs and a private temporary directory. Don't substitute a checkout, edit a lock or deploy a candidate. Review the source anchors and expected observations before porting a diagnostic to another revision. A test pinned to a historical commit always tests that commit.

Run the [Python diagnostic](../tests/upstream-recovery/diagnose.py) as a non-root user with Python 3, Git, Bash, Nix and PostgreSQL 18 binaries on `PATH`. Put `chmod`, `cp` and `sleep` in the same coreutils bin directory. The runner checks the registered `hydra-lean-runtime.productionLibrary` deriver offline; build those libraries separately first. Cross-version H14 requires `04b6476b6` as well as the selected revision. The runner uses `git show`, a disposable socket-only PostgreSQL cluster and, for H14, ephemeral loopback RouteCheck listeners.

**Reproduction is not acceptance.** Choose a full reviewed commit or its exact nine-character alias, never a moving branch. The fixture table selects the extended H13 and H14 checks for `b01985aee`, `d51f7ce16`, `7a7eb9699`, `2d7e82797` and `ca20fdf8d`. Run one command at a time. `all` covers only H12–H14 here, not packaged probes or VMs.

```sh
umask 077
probe=tests/upstream-recovery/diagnose.py
rev=d51f7ce16c86fa9eaac082c60b400a27babf4ace
python3 -IB "$probe" ../hydra all --revision "$rev"
# Acceptance, separately, with fresh clusters. H13 should exit 1 on this SHA.
python3 -IB "$probe" ../hydra h12 --revision "$rev" --strict
python3 -IB "$probe" ../hydra h14 --revision "$rev" --strict
python3 -IB "$probe" ../hydra h13 --revision "$rev" --strict
# Separately, only with the registered candidate and migration baseline libraries:
python3 -IB "$probe" ../hydra all --revision 7a7eb96996a29741a6253fbf36b982a14815c2cf --strict
python3 -IB "$probe" ../hydra all --revision 2d7e82797b49324a626f13d0dbf04c6288ab1939 --strict
python3 -IB "$probe" ../hydra all --revision ca20fdf8ddb049569f4079b87b1ca5461ae75486 --strict
```

Check the full SHA in `Candidate`. `7a7eb9699`, `2d7e82797` and `ca20fdf8d` are strict-only; none has a historical failure allowance. Check the planned source, ledger and managed OIDs against independent connections at the original routes. By default, zero means the expected **historical observations**, including known blockers, were reproduced. `--strict` requires the selected acceptance fixtures and **zero** blockers. Check the summary and both output streams: a harness error, missing prerequisite or early assertion isn't a reproduced blocker. Keep these old controls:

```sh
umask 077
python3 -I -B tests/upstream-recovery/diagnose.py ../hydra all --revision b01985aee
python3 -I -B tests/upstream-recovery/diagnose.py ../hydra all --revision 6ba895d11
python3 -I -B tests/upstream-recovery/diagnose.py ../hydra all  # historical 04b6476b6 cases
python3 -I -B tests/upstream-recovery/draft_sql.py ../hydra  # SQL only, no Nix or Lean
```

The strict runs on `7a7eb9699` and `2d7e82797` both returned `{'h12': 0, 'h13': 0, 'h14': 0}`. Also check for two `129/129` cursors, 17 H13 controls (four replacement refusals followed by exact original recovery), twelve redirects, six separate same-history observations and four H14 restarts, two with migration. This does not exercise the packaged gateway, budget or listener trials.

Read every `BLOCKER` line and compare these invariants:

- **H12:** [interrupt](../tests/upstream-recovery/interrupt.lean.inc) after resolving or releasing on real PostgreSQL ledgers with in-memory reports. Compare to uninterrupted delivery. [Sealed pages](../tests/upstream-recovery/pages.lean.inc) use two 129-report attempts in the same real journal, only the last report matching. Lose the return after the first page commits. Compare cursor, parent, charges and full child binding after one and twelve visits. This doesn't kill a producer.
- **H12 drain:** [pending Start](../tests/upstream-recovery/pending.lean.inc) pauses before producer registration. Require one pending, none active, no receipt and no later Start. Resume and replay an existing Begin without a launch. [Detached capture](../tests/upstream-recovery/detached.lean.inc) uses a shell manager and an independent process. Drain and replace the listener after one report. Require stable receipts, a readable prefix, no duplicate Start and completion by the **original** producer owner. This is not systemd cgroup isolation.
- **H13:** [redirect after receipt](../tests/upstream-recovery/redirect.py) without changing config bytes. Require twelve precise refusals, exact replies after route restoration and eight unchanged dumps. Record the six read-only same-history copy observations separately. [Partial setup and attachment](../tests/upstream-recovery/partial.py) interrupt DDL without editing Hydra rows. Compare ordinary resumption, redirects, missing history and an offline journal. For `a_recreate_src`, `a_recreate_led`, `b_recreate_src` and `b_recreate_led`, preserve the original database under another name, create an empty namesake, confirm the OID changed and retry. On `d51f7ce16` all four **unsafe continuations** must be visible even when the observation run exits zero. For acceptance require a specific refusal from both inspection and continuation, unchanged dumps, then exactly one installation on the restored original and byte-identical replay. See [H13](upstream.md#h13-installation-and-run-handles).
- **H14:** [replay](../tests/upstream-recovery/replay.lean.inc) two unused holds with synthetic termination evidence, retry immediately, change the proof and retry with an idle and busy replacement. [Handover](../tests/upstream-recovery/cutover.py) compares a same-version restart with `04b6476b6` → candidate. Separate fleets for each trial; no early replay in process two. Check the original request, generation and operation for 301 and 302, replacement identity, migration, inconsistent proof refusal and unchanged operation 303. This is not provider truth or claimed-launch recovery.
- **SQL only:** [extracted SQL](../tests/upstream-recovery/draft_sql.py) checks hashes, keeps an earlier unqualified join as a negative control and compares the recovery transactions on a minimal schema. It doesn't test registration or election.

### H16 activation and supervisor recovery

Use disposable PostgreSQL 18 clusters with private sockets, the [local prerequisites](#recovery-diagnostics) and a registered library per candidate. The [H16](upstream.md#h16-worker-readmission-before-dispatch) setup and supervisor diagnostics default to `2d7e82797`. They also accept `ca20fdf8d` and the corresponding full SHAs. Run each command **separately** and check the printed SHA and library. No existing database or deployment inventory is an input.

```sh
umask 077
nice -n19 python3 -IB tests/upstream-recovery/activation_setup.py ../hydra --revision 2d7e82797
nice -n19 python3 -IB tests/upstream-recovery/activation_setup.py ../hydra --revision ca20fdf8d
```

The [setup comparison](../tests/upstream-recovery/activation_setup.py) creates a fresh A for each of six cases: barrier off/on × matching, omitted and conflicting B settings. Check the receipt against the effective setting, then recover and continue the committed installation without changing dumps. A mismatch must leave all three dumps, database identities (including OIDs) and intent counts unchanged. Require no B receipt, byte-identical A recovery and a successful corrected retry on the same databases. The incompatible intent must still fail to recover a receipt **after** the valid B receipt exists. Expansion must preserve the original roster and, when enabled, initialize the second activation row. Exit 1 means at least one **demonstrated** blocker after the comparison; exit 2 means a harness error or unexpected observation, not a confirmed blocker. Inspect both streams.

**Verified on `ca20fdf8d`:** all six attachment cases and both fresh expansions, both supervisor paths with exact winners and CPU charges, and the [conditional replacement](#h16-conditional-replacement) below. See [the comparison](upstream.md#h16-worker-readmission-before-dispatch) for what differed on `2d7e82797`.

For the supervisor and conditional replacement tests use Python with `psycopg2`:

```sh
umask 077
nice -n19 python3 -IB tests/upstream-recovery/fenced.py ../hydra --revision 2d7e82797
nice -n19 python3 -IB tests/upstream-recovery/fenced.py ../hydra --revision ca20fdf8d
```

The [readmission experiment](../modules/ec2/fenced_activation.py) is **not** called by the installer, operator or timer. It requires a fresh barrier-enabled fleet, a stopped persistent slot and a previously elected session. It joins the [pending opening](../modules/ec2/activation_evidence.py) to the boot, invocation, directory, inventory, policy and peer routes. It commits an [append-only record](../modules/ec2/activation-evidence.sql) off the worker, then commits its digest in the versioned capacity intent before sending the original activation binding. It never infers the missing proof from an active or held observation.

Before registration the supervisor saves the grant count observed on the closed slot. An idle pending worker must still have that count, even after a lost registration reply. Refuse an older intent that lacks it; a later inspection cannot supply the missing history. At archive, before activation and before checkpoint, compare the number of held slots against the independent database charge count. A mismatch allows up to three **read-only** samples, not a repeated write. A grant after activation can advance the count; replay still uses the original binding.

The [driver](../tests/upstream-recovery/fenced.py) uses the candidate's RouteCheck servers, PostgreSQL pool, scheduler commands and a [checkpoint bridge](../tests/upstream-recovery/fenced.lean.inc). Demand precedes readmission. Kill the owner after registration, after evidence retention and after activation; each successor gets the original local witness and must elect again. Check zero early grants and launches, refusal of uncommitted evidence, exactly one post-activation claim, immutable evidence and replay of generation 0 after the counter reaches 1. At each observation check the exact pending requests, winning operations and per-slot CPU charges, not just the number of held rows. A final, separate SQL reset tests refusal to claim a second, already granted request. It intentionally retains both charges; this is **not** settlement.

In a separate fresh cluster, keep the supervisor alive. Have the independent Lean pool attempt a grant immediately before activation and acquire the Start after the server commits but before the supervisor sees its reply. The instance, boot, supervisor checkpoint callback and selected request key are simulated. The scheduler CLI runs in separate processes; the Lean test controls grant timing. This does not prove a concurrent scheduler race, provider identity, physical execution, capacity VM failover or termination safety. Keep replacement disabled. The `distributed-ec2` check covers [identity substitutions](../tests/ec2/test_activation_evidence.py) and [controller interruptions](../tests/ec2/test_fenced_activation.py) with synthetic observations separately.

### H16 conditional replacement

```sh
umask 077
nice -n19 python3 -IB tests/upstream-recovery/replan.py ../hydra
```

The [observer](../tests/upstream-recovery/replan.py) instruments the published `ca20fdf8d` fenced-activation fixture with six pauses. Instead of returning unconditional eligibility, the callback uses the scheduler’s `groupRouteState` for the live route. It observes serving before draining and disabled after reopening pending, then returns the original decision. At each pause a new read-only session checks the original worker’s activation and stored route, the fallback opening, all requests, grants, held slots and launches. The conditional writer must return `fallbackUnavailable` without changing any of those records, including the original assignment and two unrelated holds. The fallback's own opening is supposed to change; this is not a comparison of whole database dumps.

After a different actor activates on that seat, check the successful transfer separately from the Start claim. Expect the original assignment to be retired unused and its charge released, one new held assignment and no new launch until `claimAt`. This is a controlled interleaving of the production adapter, not two competing schedulers, a CLI failover or settlement. The supervisor experiment above uses a separate cluster, with the other worker kept cold throughout.

Run `python3 -B -m unittest discover -s tests/upstream-recovery` for [offline evidence controls](../tests/upstream-recovery/test_readmission.py) and [attachment substitutions](../tests/upstream-recovery/test_activation_setup.py). They do not exercise PostgreSQL.

## Packaged candidate probes

Unlike the Python runner, this builds the [PostgreSQL fixture](../tests/fleet/postgres). Select **one** experiment per build. Leave `sharedEvaluation = true;` in each. The `--impure` expression reads local paths; use only trusted inputs.

```sh
nix build --offline --builders '' --max-jobs 1 --cores 1 --no-write-lock-file \
  --no-link -L --impure --expr '
  let
    rev = "d51f7ce16c86fa9eaac082c60b400a27babf4ace";
    hydra = builtins.getFlake "git+file://${toString ../hydra}?rev=${rev}";
  in assert hydra.rev == rev; import ./tests/fleet/postgres {
    inherit hydra;
    pkgs = hydra.inputs.nixpkgs.legacyPackages.x86_64-linux;
    sharedEvaluation = true;
    listenerDrain = true;
  }'
```

- **[In-flight drain](../tests/upstream-recovery/drain.py)** as written: block the producer's `RowExclusiveLock` with `SHARE` on the attempts table. Require a busy response during capture and an identical receipt on retry after seal. Stop that process and replace it on the same endpoint. The stale drain must fail without fencing the replacement. Only reconciliation releases the original grant and registers the child. No successor, changed replay or Nix build.
- **[Two gateways](../tests/upstream-recovery/gateways.py):** replace `listenerDrain = true;` with `gatewayLookup = true;`. Drop the trigger reply, witness commit independently and kill the first gateway. Recover `(epoch, runId)` using `POST /api/v1/jobsets/demo/a/trigger/lookup` through the survivor. Require isolation across lanes with the same ID, intervening work, restart, exact replay and refusal of conflicts. With the primary listener down after settlement, all six reads (three handles through two gateways) must explicitly use terminal-ledger fallback. On return require all six without fallback and no changed evidence. This is the internal API, not a new ALB route.

## Shared budget trial

Use the [packaged command](#packaged-candidate-probes) with the same revision and `sharedEvaluation = true;`. Change **only** the `listenerDrain = true;` line, one build at a time:

| Replacement | What it exercises |
| --- | --- |
| Delete the line | [Separate limits](../tests/fleet/postgres/shared_evaluation.py): four units per ledger. A's fifth waits, B starts, then all six deliver and replay. |
| `budgetTrial = "hosts";` | Elected reconciliation without cold reservation. |
| `budgetTrial = "pods";` | Cold reservation with election. |

The [trial overlay](../tests/upstream-recovery/budget-renderer.nix) gives each lane eight local units, **one** eight-unit pool and no per-lane cap. The [driver](../tests/upstream-recovery/budget.py) checks receipt bindings and calls the issuer before submitting work. Look for `H15: BLOCKER` **before** the timeout. On `d51f7ce16` both modes stopped at `fill('b', {1001, 1002})`, before contention for the last unit. Neither launches a fleet, builds a child or reads a cache.

For the staged candidate set `rev = "ca20fdf8ddb049569f4079b87b1ca5461ae75486";`. For the original activation candidate set `rev = "2d7e82797b49324a626f13d0dbf04c6288ab1939";` (or `rev = "7a7eb96996a29741a6253fbf36b982a14815c2cf";` for the previous comparison) in the same expression. For the full trial add `budgetProbe = { case = "trial"; lane = "a"; strict = true; };`, then reverse the lanes and repeat for both modes. Keep the old revision as a separate control. Record actual Starts and delivery before claiming acceptance.

**Verified on `2d7e82797`:** `hosts` and `pods` × lanes `a` and `b` each logged `H15: strict trial completed; blockers=0`. Also require the eight-Start snapshot, exactly one waiting request, `ninth admitted after release; nine exact children and replays; no local or common charges`, and two unchanged seven-dump comparisons. These are local PostgreSQL tests, not EC2 or Kubernetes guest launches. Run the isolated controls separately.

### Isolate the H15 failures

Add one [budgetProbe](../tests/upstream-recovery/budget-options.nix) set next to `budgetTrial` in the [packaged expression](#packaged-candidate-probes). Each variation is a fresh test, not a new deployment setting. For example:

```nix
{
  sharedEvaluation = true;
  budgetTrial = "hosts";
  budgetProbe = { case = "roster"; size = 2; lane = "a"; strict = true; };
}
```

Repeat with `lane = "b";` (the same primary journal), then `budgetTrial = "pods";`. Without `strict = true;` the [probe](../tests/upstream-recovery/budget.py) can log `H15: BLOCKER` and complete. Use **strict** for acceptance. A timeout in the full race doesn't run the isolated cases; select them separately. Keep per-lane CPU at eight in the matched `pooled = false;` controls, unlike the default four-unit routing test.

| `case` | Additional options and required observations |
| --- | --- |
| `"roster"` | Run `size = 2;`, `3`, `4` with and without pooling. Submit before visiting. For twelve full cycles record both cursor revisions, next source, grants, **actual** attempt prefixes and both backlog views when pooled. Require all Starts; [a moving cursor alone isn't progress](upstream.md#h15-shared-admission). |
| `"backlog"` | No size. One registration before any visit. Require the measured count locally and either that count or explicit null remotely, no hold, Start or child. |
| `"receiver"` | No size. With and without pooling. Before submission require `missing scheduled trigger`; after registration but before any visit require `missing grouped realization`. Both must exit 1 without stdout, changing the queue, writing artifacts or changing database dumps. Reject an earlier parser failure. |
| `"trial"` (default) | No size. Five Starts on one lane, then two on the other, then race the last two registrations for one unit. Require eight held and one waiting before release, nine exact children after release, unchanged replay and no residual charge. This does not test a signed download. |

The full trial finishes each cursor’s [retained window](https://github.com/ConnorBaker/hydra/blob/2d7e82797b49324a626f13d0dbf04c6288ab1939/packages/control/queue/implementations/postgres/HydraQueuePostgres/NamedEvaluationMaterialization/Roster.lean#L94-L111) and checks every invocation through at least twelve more simultaneous visits. A previously interrupted round may end in `1002` before the first full round with `1003`. An unconditional four visits to `1003` in twelve turns was an error in our test. Before releasing producers require exactly the eight expected physical attempts, not a ninth Begin without a report. Compare local slot charges and descriptors, claimant, assignment, per-lane and group CPU, no pending swap, and each child's placement enrollment keys before replay, immediately after it and after a reconciliation. [Negative controls](../tests/upstream-recovery/test_budget.py) also run in `fixture-bridge`.

### H15 takeover at saturation

Use the [same local prerequisites](#recovery-diagnostics) and the registered production library for each exact commit. These [three schedules](../tests/upstream-recovery/takeover.py) use separate PostgreSQL sessions and a new cluster per case. Run each command separately. Exit **1** reports a confirmed accounting blocker after all controls; exit **2** means the harness failed or encountered an unexpected result. Only **0** passes.

```sh
umask 077
python3 -IB tests/upstream-recovery/takeover.py ../hydra --revision 2d7e82797
python3 -IB tests/upstream-recovery/takeover.py ../hydra --revision ca20fdf8d
```

Fill all four units in B. Two callers stage B/1001 → assignment 1. In `before`, one transaction rolls back and cancels; the other commits locally **before** reconciliation. In `staged`, neither cancels and the second commits immediately after the local hold scan. In `between`, combine cancellation with that later commit. In each case pause before group completion. Require A to wait before the transfer and again while B still holds four. Compare each held request, generation, operation, assignment, claimant and CPU charge. Check the staged predecessor and caller tokens where applicable. Run repair once in a new client and verify exact coverage, then repeat in another client and check again. A zero release count does not prove no repair occurred.

The [driver](../tests/upstream-recovery/takeover.lean.inc) uses the real shared-budget adapter and upstream's local SQL swap fixture. It controls the interleaving at a completed read, not by delaying a network reply. These are **grants**, not physical Starts or a complete scheduler takeover. See [the comparison](upstream.md#h15-cancellation-during-reconciliation).

## Exact evaluator removal

This separate VM experiment still targets `b01985aee`, not the revision above. The first command runs local refusal controls, also packaged as `listener-retirement`. It doesn't invoke Hydra. The second uses the [private evidence directory](#reproducible-acceptance) to build the candidate-only [one-guest experiment](../tests/upstream-recovery/scale-in/default.nix) with KVM. It uses real PostgreSQL, K3s, containerd, systemd, HAProxy, [gRPC](../tests/upstream-recovery/scale-in/Client.lean), gateway, reconciler and ledger, but controlled producers. The old single-proxy result on `6ba895d11` doesn't cover the new three-proxy fixture, even if you select the older library.

```sh
PYTHONPATH=modules/evaluator-surge:modules/ec2 \
  python3 -B -m unittest discover -s tests/upstream-recovery/scale-in
python3 -IB tests/acceptance/run.py guests surge --state "$state" --hydra ../hydra
```

Use a dedicated namespace and one owner. No sidecars, concurrent template changes, detached producers, auto-restart or other writers. The [controllers](../modules/evaluator-surge/) are experimental. No ordinary HPA reduction, existing EC2 evaluator unit or host termination is authorized.

1. **[Kubernetes](../tests/upstream-recovery/scale-in/exercise.py):** two baseline listeners and one separately selected `restartPolicy: Never` Pod. Busy floor grows; quiet floor initiates withdrawal, not deletion. The test uses zero quiet interval. Remove the target from routing, wait for both baseline endpoints, use Pod exec to run `--drain-listener` over loopback with `--expected-instance` and confirm the [receipt](../modules/evaluator-surge/listener_drain.py) again live. Delete by UID **and** resource version. Discard successful replies to create, withdrawal, busy drain, receipt persistence and delete; recover by observation. Verify original baseline PIDs, seven direct attempts, byte-identical replay and process/container exit. On a second cycle reject stale identities even with the same name.
2. **[Charged request](../tests/upstream-recovery/scale-in/charged.py):** one extra gateway evaluation starts on the surge Pod. After Begin, both Services must point only to the baseline before drain. Hold direct attempt 3 after a report and managed invocation 101 before its first. Refuse fresh Starts while a peer serves work. Finishing 3 alone must not permit removal. Finish 101, remove exactly that Pod, verify the charge remains with no child and replay through both survivors. Only then reconcile, require one release and one [matching child](../tests/fleet/settlement.py), and repeat historical checks after another cycle. No child execution.
3. **[Systemd](../tests/upstream-recovery/scale-in/service_trial.py):** dedicated non-restarting unit with in-process producer. Verify invocation, PID, configuration, cgroup, exclusive socket owner and exact listener receipt, then signal via pidfd. Reject a shared port or wrong PID. This is not `systemctl stop` of a reusable name.
4. **[Three proxies](../tests/upstream-recovery/scale-in/proxy_trial.py):** on one guest, restart the controller after mutations, discard nine successful replies, stop one proxy during withdrawal and restore a route after receipt persistence. Wait on any unreachable proxy, check the floor and withdraw every route before draining, reconfirm all routes before removal and replay on survivors. Never repeat an uncertain start with no matching process. The [local lock](../tests/upstream-recovery/scale-in/test_local_pool.py) is not distributed ownership.

**What a passing local run does not prove.** Of 31 offline controls, eight [ownership cases](../tests/upstream-recovery/scale-in/test_ownership.py) cover one-directory exclusion and the limits of independent controllers. Two callers share a simulated route, not a lock. Delay one enable until after the other observes withdrawal. The trace is `observe(disabled) → expose(enabled) → fence(enabled)` or the same sequence ending in removal. Releasing earlier lets the owner withdraw again. A successor can also record `retired` with a re-enabled route, or on unit inactivity after the real removal method times out at a simulated pidfd poll. These tests **assert the counterexamples**, not safe retirement. No packet delivery, actual signal or machine loss is implied.

Keep the experiment single-owner. Before changing the tests to demand refusal, require an exclusive actuator that fences older requests at each proxy, accounts for outstanding writes on takeover and durably records exit of the exact listener incarnation. A second directory lock, another snapshot or a drain receipt alone supplies none of these guarantees. Then repeat with separate hosts, real producers and independent signed recovery.
