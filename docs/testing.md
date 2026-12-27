# Testing the grouped AWS recipes

**Start with local checks.** These commands describe what to verify, not results for this checkout. A synthetic test checks the runner, a mock plan checks infrastructure choices, and neither exercises Hydra in a guest. Release review needs evidence from the exact recipes commit and [lock](../flake.lock), including the [fleet drills](#fleet-drills). Hosted AWS behavior is a separate question.

Test **fresh installations only**. The three recipes use [one public Hydra input](../flake.nix) and the same [recipe-local configuration](architecture.md#what-the-platforms-share) for `demo/a` and `demo/b`. No sibling checkout, deployment state or AWS account is required. No test establishes a migration path. See the [support policy](support.md) for existing installations.

## Start locally

Start at the root of a clean, disposable Git clone on x86_64 Linux with Bash, Python 3.12+ and Nix (`flakes`, `nix-command`). Keep live credentials, operator files and infrastructure state out of the environment and checkout.

```sh
umask 077
# Synthetic runner controls: receipt changes, incomplete logs and wrong cases
python3 -B -m unittest discover -s tests/acceptance

# Selected non-VM checks
nix build --no-link -L --no-update-lock-file --builders '' --max-jobs 1 --cores 1 \
  .#checks.x86_64-linux.{fleet-contracts,eks-fleet-config,distributed-ec2,lambda-trigger}

# Mock AWS plans, validation, installer guards and TFLint
nix run --no-update-lock-file --builders '' --max-jobs 1 --cores 1 .#test-terraform
```

`accept builds documentation` runs Lychee offline for local links and anchors. Markdown-it and shfmt extract examples for syntax checks and the [real argument parsers](../tests/guides.py); no snippet is executed. These checks do not verify external destinations or prose. Check capacity and costs against the actual plan, not a description.

The mock suites read the sample layouts directly from `example.tfvars.json` with OpenTofu’s `jsondecode(file(...))`. The Nix fixtures consume the same builder pools, with separate frozen expectations. The [plan script](../scripts/test-terraform.sh) initializes OpenTofu with the backend disabled. It writes local plugin and initialization files and may download providers. Use `plans` below for isolated mirror-only tests. The [EC2 cross-check](../tests/ec2/plan.nix) substitutes distinct synthetic instance and volume IDs, evaluates NixOS systems and checks proxy configurations. Both EC2 roots render paired and shared [recovery bundles](../tests/ec2/receiver.nix). The [canary check](../tests/ec2/test_canary.py) simulates a lost reply, replays the submission and feeds the operator’s actual saved files to the receiver reader. It does **not** build or boot an AMI.

**Reserve a local KVM builder before running the full suite.** On x86_64 Linux, `nix flake check --no-update-lock-file --builders '' --max-jobs 1 --cores 1` includes [PostgreSQL workloads](../nix/checks.nix) and three [VM suites](#fleet-drills). The other [integration scenarios](../nix/fixtures.nix) and private probes are opt-in. Direct Nix commands bypass the runner's lock and resource checks.

## Reproducible acceptance

The [package list](../nix/packages.nix) contains only the two EKS images. Run tests by name, not as deployment packages. For example, `accept builds roster-retry` runs a default check; `accept builds checkpoint-report` runs an opt-in test. The `builds` phase replaces `public`. The old package aliases and phase name are not supported. Use the original checkout for earlier evidence.

The [phase runner](../tests/acceptance/run.py) requires a clean, trusted commit, Python assertions, Git, jq, `ps` and Linux memory pressure metrics. Its own Nix evaluations and builds use `--offline`, one job/core and no remote builders or substitutes. The plan command also invokes nested Nix evaluations. A provider mirror does not prevent those from fetching missing flake inputs. Cache the inputs for the invoking user and isolate networking independently when that is required. Inventory writes derivation metadata to the normal store (`--eval-store auto`) so subsequent output checks can find it, even on systems using a separate evaluation cache. Prepare the packaged Hydra Lean prerequisites first; retain derivations, outputs and logs. Missing prerequisites or excessive build fan-out stop the run.

Reserve the machine first. Even a fresh inventory goes through [resource admission](../tests/acceptance/local.py): no other QEMU guests, over 24,000,000 KiB `MemAvailable`, low competing memory use and low pressure. The lock defaults to the Git common directory. Across clones, pass the **same** `--lock /absolute/path/to/shared-lock` to every invocation. Do not run other heavy work alongside it.

Create a private directory (0700) outside the checkout. Save its path and use the same `state` to resume:

```sh
umask 077
state=$(mktemp -d /tmp/hydra-acceptance.XXXXXXXX)
printf 'Evidence: %s\n' "$state"
accept() { python3 -IB tests/acceptance/run.py --state "$state" "$@"; }
accept inventory
```

Choose **one command at a time**. Every phase checks or reuses inventory first. Only `builds`, `probes` and `guests` take case names. Use exact, distinct names; **omitting names runs the entire phase**, including opt-ins.

| Example | What the phase checks |
| --- | --- |
| `accept inventory` | Evaluate the [inventory](../tests/baseline/outputs.nix) twice: public outputs on all advertised systems and opt-in Linux scenarios. Check the locked revision and source hash, unique targets, command paths and grouped contracts. No builds. |
| `accept cli` | Shortcut for `accept builds fleet-contracts`. The [packaged check](../tests/contracts/cli.sh) requires all three operator commands to exit 2 without arguments, usage on stderr only, and refuses invalid dispatch before provider calls or state creation. Both paths use the same receipt. |
| `accept plans --mirror /absolute/path/to/approved-mirror` | Run `test-terraform` in a disposable Git archive. Require validation and every declared mock case in both EC2 recipes, EKS, its DNS stage and the shared EC2 module, both installer guards and lint. |
| `accept builds fleet-contracts eks-fleet-credentials` | Build selected non-VM x86_64 Linux targets. Without names, this includes both images, all non-VM checks and the opt-in database tests. |
| `accept probes gateway drain` | Build private [PostgreSQL probes](../tests/acceptance/cases.py) with the same pin. No guest machines. |
| `accept guests systemd-fleet-patroni-shared` | Build a default or opt-in VM suite. Require the [case-specific events](../tests/acceptance/evidence.py) in order, positive duration, test completion and cleanup. |

For `plans`, supply an approved **unpacked** filesystem mirror with compatible `aws` and `archive` binaries under `registry.terraform.io/hashicorp/<provider>/<version>/linux_amd64/`. The [runner](../tests/acceptance/matrix.py) checks installed versions and digests against that mirror, not the mirror's provenance or hosted AWS behavior.

A phase stops at the first non-pass. Exit **75** means deferred, not passed or failed. Inspect logs under `$state/<examples-commit>/<phase>/` before starting a fresh run. Reuse checks `passed.json`, inputs, file hashes and applicable store registrations; it refuses to replay an interrupted or failed job. `already registered` and `newly registered` describe store state, not necessarily fresh execution. A receipt is local evidence, not a signed attestation. A subset is not a full pass.

### Refactor baseline

Inventory compares two evaluations of **this commit**, not two releases. It also checks the [frozen plan and ledger](../tests/baseline/compare.py), [synthetic projections](../tests/baseline/projection.nix) and [rendered profiles](../tests/baseline/profiles.nix). Reopening must preserve the installation and reject changed sources or foreign history. Investigate drift rather than refreshing snapshots to pass. Full EC2 system evaluation belongs to `plans`.

## PostgreSQL and protocol checks

Pass one or more names below to `accept builds`. See the [scenario registry](../tests/fleet/scenarios.json) for variants. Every negative control must **pass** by observing the intended refusal and checking its effects. A parser error, timeout or unrelated failure is not a substitute.

| Cases | Required distinction |
| --- | --- |
| `fleet-contracts`, `fixture-bridge` | Paired and shared routing, installer sequencing and driver arguments. Synthetic inputs and dispatch tests do not execute the selected fleets. |
| `lambda-trigger`, `ec2-termination` | With simulated replies, fail only affected batch records and never equate a missing instance with termination. |
| `bootstrap-contract`, `eks-fleet-credentials` | Private PostgreSQL bootstrap, role access and credential checks, not RDS provisioning. |
| `eks-fleet-postgres`, `eks-fleet-postgres-load` | Installation, scheduling and grants with controlled work and a simulated Kubernetes API, not worker execution. |
| `shared-evaluation` | [Separate limits](../tests/fleet/postgres/shared_evaluation.py): A's fifth request waits while B can start on the same primary. Require exact replay and zero remaining evaluator holds. |
| `evaluator-outage-safety`, `historical-reads` | Preserve request identity, history and unresolved charges across outages. Containment is not guaranteed progress. |
| `claim-fence`, `fallback-race` | Preserve a competing claim; stale [assignment preflight](architecture.md#scheduling-and-worker-identity) cannot authorize a write against an occupied replacement. |
| `roster-expansion`, `roster-retry`, `roster-held` | Exercise predeclared resources in disposable databases, not resizing a live installation. |

### Additional comparisons

`accept builds postgres-linkage` runs a [database-free diagnostic](../tests/fleet/postgres-linkage.nix) of the packaged commands. It reports which libraries the loader resolves. It neither connects to PostgreSQL nor proves that a client negotiated TLS.

Run the opt-in [checkpoint races](../tests/fleet/postgres/checkpoint.py) with `accept builds checkpoint-registration checkpoint-poll-registration checkpoint-poll-unavailable`. Check one cursor advance, the exact child and preserved grants **before retry**. A peer can commit even when the caller cannot verify the result.

The runner builds [private PostgreSQL fixtures](../tests/acceptance/fixture.nix) through `probes`, not as public outputs. `gateway` checks exact lookup after a lost reply and refuses conflicting requests. `drain` must reject busy or stale listeners. Neither proves process exit or signed delivery.

### Shared budget trial

`accept probes hosts-a-trial` tests an experimental **pooled** budget: require eight Starts, one waiter, then nine exact children and replays with no residual charge. This is not the recipe's separate-limit policy. Repeat with `hosts` or `pods`, lane `a` or `b`, and `trial`, `backlog`, `receiver` or `roster-2` through `roster-4`. Include matching `-unpooled` receiver and roster controls, e.g. `accept probes pods-b-roster-2 pods-b-roster-2-unpooled`. Check actual Starts, not just cursor movement.

## Fleet drills

Pass a name below to `accept guests` only on a local builder with KVM and sufficient disk and memory. Run **one suite at a time**. One Nix job can start many VMs; `--cores 1` does not cap guest vCPUs. Numbers below are runner admission thresholds in GiB, not guest sizes or guarantees of sufficient RAM.

| Selection | GiB | Failure or control |
| --- | ---: | --- |
| `grouped-patroni` | 28 | Writer crash, preserved commit, new write through proxies and former writer rejoin. |
| `systemd-fleet` | 44 | Paired routing, restore and independent signed recovery. |
| `eks-fleet-k3s` | 50 | Paired routing, evaluator succession and fenced execution. |
| `systemd-fleet-patroni-shared` | 52 | Shared routing: promote during a build, then require both lanes, exact replay and cold signed recovery. |
| `systemd-fleet-capacity` | 54 | Shared routing: supervisor takeover, worker power cycles and independent recovery with simulated EC2/SSM. |
| `eks-fleet-k3s-shared` | 50 | Shared routing: lose a claimed worker, replace it and verify both lanes, replay and cold signed recovery. |
| `systemd-fleet-peer-loss`, `systemd-fleet-patroni`, `systemd-fleet-patroni-boundaries` | 52 | Opposite controller loss or writer changes at different work boundaries. |
| `eks-fleet-k3s-controls` / `eks-fleet-k3s-load` | 58 / 76 | Service scaling and node loss **without builders** / separate multi-builder load and delayed Pod drill. |

Only the first three are standard checks. Keep the shared-routing drills separate from the paired controls. Local PostgreSQL, K3s, simulated providers and a test cache cannot certify AWS identity, S3, RDS failover, EKS or EC2 termination. Hosted drills require separate authorization and incur costs.

### Full shared application rosters

The following private guests use the same pinned services as the smaller drills. They are not extra flake packages. Both require work from each jobset, exact replay, settlement and independent signed recovery. These are acceptance requirements, not recorded VM results.

| Selection | GiB | What changes from the smaller shared drill |
| --- | ---: | --- |
| `accept guests ha-roster` | 68 | [NixOS HA](../examples/nixos-ha/example.tfvars.json): three controllers, four listeners across two journals and two workers. Promote a writer during a build and accept new work without the former writer. No capacity supervisor. |
| `accept guests eks-roster` | 60 | [EKS](../examples/eks-fleet/example.tfvars.json): two cold slots per builder pool. Evacuate services from one node, then require new work while the node remains cordoned. Use built-in staging, not the separate HPA or load test. |

Run `eks-fleet-k3s-shared` separately for claimed-Pod loss. A cordoned service node is neither a terminated builder nor a failed Kubernetes API. A four-slot roster does not demonstrate four simultaneous builds.

### Isolated permanent loss

Private `loss-controller`, `loss-producer`, `loss-worker` (44 GiB each), `loss-writer` (52) and `loss-supervisor` (54) each cut one role in a fresh fixture. Require progress and independent recovery **while it remains absent**. [Guest process identity](../tests/systemd-fleet/isolated.py) is local evidence, not provider fencing or tolerance of arbitrary machine loss.

### Exact evaluator removal

`accept builds listener-retirement` includes [counterexamples](../tests/probes/scale-in/test_ownership.py): independent owners can re-enable a route after withdrawal. `accept guests surge` (28 GiB) tests single-owner removal with controlled producers, exact identity, drain and exit. Neither authorizes distributed scale-in.

## Recovery diagnostics

<!-- Keep links from the frozen ledger pointed at the archive, not current procedures. -->
<a name="upstream-postgresql-evidence"></a>
<a name="packaged-candidate-probes"></a>
<a name="isolate-the-h15-failures"></a>
<a name="h15-takeover-at-saturation"></a>
<a name="h16-activation-and-supervisor-recovery"></a>
<a name="h16-conditional-replacement"></a>
<a name="writer-loss"></a>

The [former testing guide](https://github.com/ConnorBaker/hydra-examples/blob/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a/docs/testing.md) documents the retired comparisons referenced in the historical [plan](../PLAN.md) and [ledger](https://github.com/ConnorBaker/hydra-examples/blob/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a/WIP.md). Their results are not acceptance evidence for this release.
