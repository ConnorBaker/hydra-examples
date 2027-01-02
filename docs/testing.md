# Test the deployment boundary

## Start locally

Use a clean, trusted Git checkout with flakes. Record the exact commit and lock. Keep credentials, state and evidence outside Git. No local check authorizes a deployment. Review the [support policy](support.md).

```sh
git status --short
nix flake show --no-update-lock-file
nix develop
# Check the single public pin, frozen AWS profiles and deployment boundaries.
python3 -IB tests/architecture.py
python3 -IB tests/baseline/compare.py
# Native provider mocks; run in a disposable checkout without real backends or credentials.
nix run --no-update-lock-file --builders '' --max-jobs 1 --cores 1 .#test-terraform
```

Each root needs nonempty native discovery, one passing result for every discovered test and an exact clean summary. An empty suite, a duplicate, a skipped run or an incomplete reply is a failure.

The [plan command](../scripts/test-terraform.sh) works on a disposable writable copy of its packaged source, not the caller’s files or state. It initializes providers with backends disabled, validates, runs `tofu test` in eleven roots (five fleet roots, four optional private network and managed delivery roots, EKS DNS and the EC2 module), evaluates all six VM profiles one NixOS system or small assertion group per process, compares activated delivery with each managed job, renders sample and custom AKS/GKE builder pools including private TLS, and runs TFLint. A separate [disposable caller](../tests/module-consumer.sh) exercises all five public module paths, a closed custom-project Lambda route and the actual caller-local ZIP. Its single plan is additional to the eleven standalone suites. Its default provider cache is disposable; set `TF_PLUGIN_CACHE_DIR` explicitly for a reviewed persistent cache. It needs network access to providers or a prepopulated filesystem mirror (`TF_CLI_CONFIG_FILE`, `registry.terraform.io/hashicorp/{aws,archive,azurerm,google}`). Preserve the shared Azure/Google fleet layout symlink and both EC2 roots' [relative test links](../tests/ec2/shared.tftest.hcl). No cloud account is required. For just one provider, run `tofu init -backend=false`, `tofu validate` and `tofu test` in its directory.

For a memory-constrained Linux workstation, use a cgroup for the **whole** plan command. Build `test-terraform` separately under an approved Nix builder budget (the Nix daemon is outside a caller’s cgroup); store the path to the installed program in `plan_check`. With a prepopulated provider mirror and Nix inputs, run from the checkout:

```sh
systemd-run --user --scope -p MemoryMax=4G -p MemorySwapMax=0 -p CPUQuota=100% -- \
  env NIX_CONFIG='max-jobs = 0
builders =
cores = 1
substituters =' GOMAXPROCS=1 "$plan_check"
```

A limit is not a guarantee that a run fits. Check the exit status, cgroup peak and OOM events. Stop on pressure; never count interrupted roots. Do not force all `systems` and `compact` outputs with one unrestricted evaluation.

The [flake checks](../nix/checks.nix) are ordinary Nix derivations, not steps in another runner. `nix flake check` on **aarch64-linux** runs native checks, including the guide checker against the x86_64 release target names; **x86_64-linux also includes three large guest tests**. Use `--no-build` for evaluation only. Select checks explicitly on a shared x86_64 builder:

```sh
nix flake check --no-build --no-update-lock-file
nix build --no-link --no-update-lock-file --builders '' --max-jobs 1 --cores 1 \
  .#checks.x86_64-linux.{recipe-contract,architecture,documentation,treefmt,nix-lint,terraform-lint,apps-shellcheck} \
  .#checks.x86_64-linux.{fleet-contracts,bootstrap-contract,eks-fleet-config,eks-fleet-credentials,kubernetes-releases,delivery-units,delivery-job,native-cache,static-checkpoints} \
  .#checks.x86_64-linux.{capacity-election,distributed-ec2,ec2-lifecycle,ec2-receiver,ec2-termination,static-operator,lambda-trigger}
```

These exercise the deployed parsers, installer receipts and refusals, credential isolation, controller election and transport, not live IAM or actual worker placement. `fleet-contracts` captures the requests at the public VM and Pod interfaces, using synthetic replies. It does not extract the upstream image entrypoint or simulate the initializer’s internal commands. Run [Hydra’s checks](#locked-hydra-checks) for provisioning behavior; validate both controller images separately for byte framing, duplicate rejection and termination-log behavior. The [grouped baseline](../tests/baseline/compare.py) and `eks-fleet-config` check the same ten profiles and five projections. The Nix check also exercises nondefault CPU targets, placement, capacity and invalid settings. The split-login check uses the same hash-checked paired and shared profiles as full object allowlists. It substitutes the expected staging key and the names of the seven content-addressed ConfigMaps, then checks the configuration payloads separately. Never refresh expected hashes to make a change pass without reviewing the rendered differences.

The [Patroni guest drill](#grouped-aws-guest-checks) exercises deployment routing and failover. The standalone [partial WAL counterexample](upstream.md#h7-incomplete-wal-before-promotion) and generic upstream `--help` checks are retired here; keep the recipe CLI checks and run native Hydra regressions separately.

## Catalog qualification

**Local Linux, no guests:** from a clean Recipes Git root, with the [offline prerequisites](ci.md#before-enabling-the-offline-job), run:

```bash
bash tests/consumer.sh
```

The [consumer test](../tests/consumer.sh) creates a separate catalog flake pinned to that Git commit. It compares the deployment identity to the x86_64 workload, then tests local-architecture builds. Iets must select exactly the staged `.drv` for each lane. A missing declared input must break the signed input closure. The manual and index must match independent bytes. A different signing key publishes the outputs to a disposable file cache. After removing both private output keys, the verifier must reject a wrong key with the same name and recover each signed result into a fresh local store with matching bytes and NAR hash. Check the daemon logs for cache reuse. This does **not** schedule a distributed build or exercise provider storage.

### Native catalog guests

Use the unmodified [catalog consumer](consumer.md#local-preflight), not the Recipes root. Verify both clean commits and the [site manifest](releases.md#private-site-manifest) first. The [same workload compiler](../tests/catalog.nix) checks the exported x86_64 site and the **native** workload against the pinned template. The default guest target remains `x86_64-linux`. On `aarch64-linux` this is a separate, opt-in development drill with ARM inputs, worker capabilities and installation fingerprint. It does **not** qualify x86_64, change any deployment or authorize reusing a backup, host, image or artifact across architectures.

On a trusted native Linux host with cached dependencies and a separately authorized resource budget, take a preview first. No emulation, substitutes or remote builders. Keep an empty, absolute, private `evidence` directory outside Git. A dry run can require substantial evaluation memory.

```bash
set -euo pipefail
umask 077
case $(uname -sm) in
  'Linux aarch64') system=aarch64-linux ;;
  'Linux x86_64') system=x86_64-linux ;;
  *) exit 1 ;;
esac
[[ $(nix eval --offline --impure --raw --expr builtins.currentSystem) == "$system" ]]
status=$(git status --porcelain)
[[ -z $status && ${evidence:?} == /* && -d $evidence && ! -L $evidence ]]
contents=$(ls -Ab -- "$evidence")
[[ -z $contents && ! -e $evidence/sources && ! -L $evidence/sources ]]
rev=$(git rev-parse --verify 'HEAD^{commit}')
export consumer="git+file://$PWD?rev=$rev"
opts=(--offline --builders '' --max-jobs 1 --cores 1 --no-update-lock-file --no-write-lock-file --option substitute false)
recipes=$(nix eval --offline --impure --raw --expr '(builtins.getFlake (builtins.getEnv "consumer")).inputs.recipes.outPath')
args=(--impure --arg consumer 'builtins.getFlake (builtins.getEnv "consumer")' --argstr system "$system")
catalog=(-f "$recipes/tests/catalog.nix" "${args[@]}")
guest=(-f "$recipes/tests/systemd-fleet/catalog.nix" "${args[@]}")
nix build "${opts[@]}" --dry-run --no-link "${catalog[@]}" sources
```

**Stop for resource approval.** Realize and root the matching source closure before evaluating the VM systems. Save the architecture and the two actual inputs, not just the x86_64 site identity. Keep the root for the entire drill.

```bash
nix build "${opts[@]}" --out-link "$evidence/sources" "${catalog[@]}" sources
nix eval --offline --json "${catalog[@]}" workload >"$evidence/workload.json"
printf '%s\n' "$system" >"$evidence/system"
actual=$(readlink -e "$evidence/sources")
expected=$(jq -er '.directory | strings' "$evidence/workload.json")
[[ -n $expected && $actual == "$expected" ]]
```

**Prepare the driver separately.** `driver` is the NixOS test's existing output. It builds the launcher and system closures, type-checks and lints the test script, but starts no VMs. Review its dry run and provision any missing dependencies separately under the site's normal cache trust policy. A cold offline preview can include a toolchain bootstrap. Do not authorize that implicitly or enable substitution for the actual test.

```bash
nix build "${opts[@]}" --dry-run --no-link "${guest[@]}" driver
```

With approval for the reviewed prerequisites only:

```bash
nix build "${opts[@]}" --out-link "$evidence/driver" "${guest[@]}" driver
nix build "${opts[@]}" --dry-run --no-link "${guest[@]}" 2>"$evidence/preview.log"
cat "$evidence/preview.log"
```

Stop unless the only pending build is `vm-test-run-hydra-systemd-fleet-catalog`. An already realized test output does not demonstrate a fresh run. Keep both roots until the trial ends. Never invoke the driver outside the Nix sandbox to bypass a failed preflight.

**Do not start a guest as part of routine checks.** Reserve the [systemd fleet budget](#grouped-aws-guest-checks) on a separate, idle KVM machine of the selected architecture. Do not use an operator host. There are nine guests (18 virtual CPUs and 26 GiB of configured RAM). Budget for QEMU, filesystem cache and host headroom too. The eight 6 GiB sparse disks and nine temporary read-only store images live in the builder's scratch space, not the evidence directory. This catalog's ARM image inputs totaled about 16.4 GiB before filesystem overhead. Reserve at least 80 GiB temporary disk and recheck for the exact inputs. The test requires hardware acceleration, uses only the private test VLAN and gives each machine a separate Nix store overlay. All fixture credentials are disposable; keep diagnostic logs private.

Only after explicit approval for the execution itself, in the same shell:

```bash
[[ -c /dev/kvm && -r /dev/kvm && -w /dev/kvm ]]
[[ $(nix config show sandbox) == true ]]
nix build "${opts[@]}" --no-link -L --json "${guest[@]}" >"$evidence/guest.json" 2>"$evidence/guest.log"
```

Use a checkout path without spaces or URL metacharacters. Record the exact derivation, build exit, fresh execution logs and cleanup. The [catalog entry point](../tests/systemd-fleet/catalog.nix) checks the consumer's identities and sources and reuses the [systemd drill](../tests/systemd-fleet/driver.py). Require all of the following:

- Both worker invocations are challenged before the controllers are armed. The installed timers advertise both routes; both jobsets must be ready on both gateways.
- The accepting controller is lost after the first HTTP 202 body is discarded. Before any retry or lookup, the surviving controller and independent observer must verify one registration in A and none in B. The same A fact must survive replay and settlement, with one final registration per lane.
- Neither worker starts with the catalog data, derivations or results. Check the native launch scopes, staged derivations, winning worker invocations, registered catalog input, exact output bytes and independent settlement.
- Anonymous reads of both published `.narinfo` objects fail. The separate reader recovers both signed results cold. A wrong key must also fail **after** retention, with empty receipt output. Rehash after rejection and exact replay.

The drill uses disposable PostgreSQL and Garage, not a hosted database or a provider-managed identity. It does not qualify other consumer workloads.

## Locked Hydra checks

When changing the Hydra pin or a deployment adapter, also run the dependency's own checks. The managed worker check exercises strict assignment, later-generation demand, both PostgreSQL transports, seven-service evidence, HiGHS and signed recovery. `postgres-replay-guard` checks the [partial-WAL promotion veto](upstream.md#h7-incomplete-wal-before-promotion). The two PostgreSQL shards cover [protocol regressions](upstream.md#recovery-cases), not the cloud operators. These are existing Hydra derivations, not a second copy of its tests. No cloud credentials are needed. Some Nix integration cases need a host with working nested namespaces or a separately approved guest. Do not weaken sandboxing to get a pass. Start from the clean Git checkout root on Linux; allow for a large first build and run serially on a shared machine.

```bash
nix build --no-link --no-update-lock-file --max-jobs 1 --cores 1 --builders '' --impure --expr '
  let
    recipes = builtins.getFlake ("git+file://" + toString ./.);
    checks = recipes.inputs.hydra.checks.${builtins.currentSystem};
  in [
    checks.grouped-installation
    checks.grouped-fleet
    checks.grouped-helm
    checks.managed-warm-worker-service
    checks.postgres-replay-guard
    checks.lean-laws.shards.postgres-core
    checks.lean-laws.shards.postgres-named
  ]'
```

Check exit status and the derivation logs, including whether the outputs were reused. A passing fixture is not a proof of database implementation correspondence, deployed failover or actual cloud storage durability.

## Cluster verification

Build `.#grouped-chart` for the versioned Helm archive. Verify serial releases with the [operator](../examples/eks-fleet/README.md#helm-release-ownership), not an unguarded upgrade. On a separately authorized disposable cluster, use the same pooled and elastic configuration as the deployment. Check that a three-replica HPA target stays at three across a no-change reinstall, that changing a live evaluator stops before mutation and that the controller and worker run their distinct approved images. On AKS/GKE also verify the separate `cloud-cache-image` digest on the `object-cache` sidecar of workers and cold readers. The controller is not the sidecar; EKS uses S3 directly.

The `kubernetes-releases` check runs the real Helm client and locked chart against disposable loopback etcd and kube-apiserver instances in a network-isolated Linux Nix sandbox. It exercises four renders: fixed EKS, elastic EKS, and portable fleets with growing listeners or fixed services and all-regular builders. Both portable profiles use native cache sidecars. It checks server defaults, release membership, UID continuity, scale preservation, interrupted upgrades and refusal of altered platform evidence. The worker installer creates the real objects. A concurrent scale change between server preview and a cold template repair must invalidate the patch; a drained repair must preserve the original activation marker. The trial supplies status updates instead of running nodes and controllers; it cannot establish actual readiness, IAM, autoscaling or node loss. Do not run its internal fixture directly on a workstation.

The `native-cache` check uses isolated HTTP fixtures for conditional puts, conflict readback, credential renewal, strict addressing and cold-reader refusal. The `delivery-job` check exercises the packaged one-shot entrypoint without an image build or broker. Neither establishes live identity or token behavior. Verify the actual x86_64 Linux archives, TLS, first execution, object recovery and effective provider grants separately.

The `delivery-units` check evaluates the [NixOS activation instructions](cloud-delivery.md#run-once-then-schedule) and inspects the packaged service and timer. On the intended receiver verify the installed units with `systemd-analyze verify cloud-delivery.service cloud-delivery.timer` before running the approved canary. These checks do not pull messages.

**Test design credit:** the production-profile overlay and image-role controls were informed by [Rio Build’s K3s fixture](https://github.com/lovesegfault/rio-build/blob/59e832144d67c1b1973272ef394ffc6ef2629f4b/nix/tests/fixtures/k3s-prod-parity.nix#L30-L52) and [image publication checks](https://github.com/lovesegfault/rio-build/blob/59e832144d67c1b1973272ef394ffc6ef2629f4b/xtask/src/k8s/eks/push.rs#L182-L205), Bernardo Meurer, Jörg Thalheim and the Rio Contributors. Design inspiration only; no Rio source, binaries or runtime dependency.

## Grouped AWS guest checks

Reserve an idle **x86_64-linux KVM** machine first. Run one at a time with ample free disk and memory, no other guests, no swapping or sustained pressure. As a starting budget allow 28 GiB for Patroni, 44 GiB for systemd and 60 GiB for K3s plus host headroom. One Nix job can start many guests. The `--cores` setting does not cap guest vCPU use. Check exact derivations and whether results were substituted or reused before reporting a fresh run.

```sh
nix build -L --no-link --no-update-lock-file --builders '' --max-jobs 1 --cores 1 .#checks.x86_64-linux.grouped-patroni
nix build -L --no-link --no-update-lock-file --builders '' --max-jobs 1 --cores 1 .#checks.x86_64-linux.systemd-fleet
nix build -L --no-link --no-update-lock-file --builders '' --max-jobs 1 --cores 1 .#checks.x86_64-linux.eks-fleet-k3s
```

- [Patroni](../tests/ec2/database_drills.py): TLS writer routing, paused replay, promotion, retained journal identity, former-primary rejoin and bounded peer detection.
- [systemd](../tests/systemd-fleet/driver.py): provision over SSH, refuse activation without a checkpoint, challenge worker identities, lose the accepting controller, replay via its peer and recover both signed outputs on a separate receiver.
- [K3s](../tests/eks/k3s_driver.py): resume an interrupted installation, check gateway isolation, evacuate a service node, wake and drain cold worker Pods, replay and recover the signed outputs using read-only credentials.

These checks use disposable machines and stores. They do not exercise AWS APIs. On a separately approved deployment verify access, failure handling, actual process exit, settlement and cold recovery per the [EC2](ec2.md) or [EKS](../examples/eks-fleet/README.md) guide. Save logs privately; do not infer release safety from the last log line.

## Scope

Hydra owns [protocol regressions](upstream.md) and proofs. There is no local scheduler interpreter, lock-step SQL mutation suite, private Lean probe or acceptance log parser. Experimental ASG actuation, externally fenced activation, pooled evaluation budgets, live roster expansion, internal scheduling interleavings and the exhaustive guest loss matrix are not covered by these checks. Retiring an experiment is **not** evidence that another suite covers it. Do not claim those guarantees without separate evidence.
