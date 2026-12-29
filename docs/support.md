# Support and compatibility

**Development status:** not a deployment release. The [flake](../flake.nix) and [lock](../flake.lock) pin [public Hydra](https://github.com/ConnorBaker/hydra/tree/67d9c6f4e08e9884d8e7da48c15219b19cf3e32a) directly. Do not substitute a local override, patch or unpublished build. Before release, verify [acceptance evidence](testing.md) for the exact recipes commit and lock, including the guest drills. Live operations need separate approval.

## What these recipes support

[The small Azure and Google Cloud demos](portable.md) use the upstream two-host scheduled greeting on fresh VMs or disposable Pods. Their purpose is to demonstrate private placement, identity exchange and a worker-local result. No grouped roster, PostgreSQL continuity, signed remote publication, rescheduling, provider failover or in-place migration is implied. Replacing either Pod ends that demonstration. Never transfer grouped receipts into this topology.

The [grouped cloud roots](cloud-fleet.md) target fresh fleets with native provider infrastructure. Their database, IAM, HA and recovery paths require separate live validation. Never reuse the greeting’s state or move an installation between clouds by changing a variable.

All [nine grouped recipes](../README.md#choose-a-recipe) target **new grouped `registration-v2` installations**. The independent EC2 receiver and EKS private DNS root are add-ons, not additional Hydra installations. Use the same locked Hydra services for hosts, images and tests. Never mix binaries from different trials or depend on a neighboring Hydra checkout.

Start with distinct infrastructure and state, empty application databases, new journal identities, new storage and an empty operator directory. Set routing, worker slots, history bindings and access policy before installation. Record the exact release, lock, deployment inputs and external evidence privately. The following recovery rules apply to all grouped fleets. The examples are pre-release; changing the public interface does not grant permission to change persisted data.

- **Restart or restore** preserves the original installation. Match the software, configuration, journal identities, receipts, signing policy, inventory and independent progress witnesses. Recheck pending work and power operations before allowing writes. A connection loss is not proof that a write failed.
- **Kubernetes installation and submission** require the original version 2 installation file and bootstrap and roster witnesses. Never convert older evidence. This is distinct from the shared model’s version 1 record on VMs, and from the `registration-v2` stream. Read-only artifact recovery is not permission for new work.
- **Changing routing, roster identity or registration history** is not a restart. Do not rebind a saved receipt to the new configuration or use a fresh setup to repair missing evidence. Stop on a mismatch. There is no automatic adoption, conversion or two-binary upgrade guarantee.
- **Retirement** needs separate authorization. Stop submissions, retries and redrive, account for outstanding work, verify delivery, settlement and signed recovery, and preserve backups and witnesses before reviewing teardown. Follow the [EC2](ec2.md#retiring-a-grouped-deployment), [EKS](../examples/eks-fleet/README.md) or [Azure and Google Cloud](cloud-fleet.md#release-gates) procedure for that installation. A fresh checkout must not be applied to an old infrastructure state.

**This is not an in-place transition from kubectl-managed service objects.** Keep older state directories on their original operator release. Do not synthesize missing image bindings, Pod UIDs, VM owner or roster seals from live state. Keep previous installations on their original revision, including the exact evaluator executable and checkpoint paths. Do not use Helm ownership adoption, change the evaluator selection or rewrite role or worker pins.

## If you already operate a fleet

Use the exact release and operator records that created it. The [last two-input tree](https://github.com/ConnorBaker/hydra-examples/tree/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a) preserves the former procedures; it is not a replacement for your own version or records.

| Existing system | What to preserve |
| --- | --- |
| Fixed EC2 `demo/hello` | Its original execution host, variables, tools, credentials and state. See the archived [HA](https://github.com/ConnorBaker/hydra-examples/blob/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a/examples/nixos-ha/README.md) and [managed](https://github.com/ConnorBaker/hydra-examples/blob/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a/examples/managed-ec2/README.md) instructions. An absent or null grouped layout is not a request to create a new fleet. |
| Grouped `registration-v1` | The old clients, histories and retry routing. See the [archived drain, archive and handover procedure](https://github.com/ConnorBaker/hydra-examples/blob/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a/docs/history-upgrade.md). Do not match by numeric run ID or replay a prior intent into a fresh installation. This procedure never imported fixed EC2. |
| Existing paired or shared `registration-v2` | Keep the original ordered physical authorities, routes, policy, databases and fleet. The sample's shared listener setting does not migrate paired histories. |

The [plan](../PLAN.md) and [progress ledger](https://github.com/ConnorBaker/hydra-examples/blob/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a/WIP.md) record the earlier scope and evidence, not current invocations or a release sign-off. Use that archived ledger for its links to retired files; the local copy is frozen. This decision retires development-version comparisons, fixed installation targets and scheduler source instrumentation from active recipes. It does not convert deferred or failing historical checks into passes. In particular, a retained strict H14 comparison receipt that checked only the candidate library on reuse is insufficient evidence for **both** binaries. This does not establish that the original run failed.

## Before adding an interface

Hydra owns the [grouped deployment model, roster writer, service roles, images and chart](architecture.md#what-the-platforms-share) as well as protocol decisions and native regressions. The recipes own provider infrastructure, site-specific settings, credential transport and independent platform evidence. Check Hydra’s [phase and service mapping](https://github.com/ConnorBaker/hydra/blob/67d9c6f4e08e9884d8e7da48c15219b19cf3e32a/deploy/grouped/observe.sh) against the published inspection contract at each pin change. Do not query private Hydra tables from deployment code. Use existing Hydra commands and ecosystem tools first. For a new controller, renderer, private schema dependency or compatibility path, record the existing alternative, the missing behavior, its owner, a counterexample and when to remove it. See the [maintainer map](upstream.md).

Do not extract private Lean source, edit it in a derivation or add another project revision for comparison. Test the packaged application at the recipe boundary. Keep independent failure tests: a mocked plan does not run Hydra, a successful retry does not establish the outcome of an earlier writer, and a published output does not prove release of charges.
