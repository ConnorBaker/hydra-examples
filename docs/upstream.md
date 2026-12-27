# Where to test Hydra recovery

[Support policy](support.md): fresh grouped installations, one Hydra revision. `nodes.hydra.locked.rev` in [flake.lock](../flake.lock) selects the build, not a branch or a sibling checkout. The [frozen maintainer handoff](https://github.com/ConnorBaker/hydra-examples/blob/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a/docs/upstream.md) and [retired adapter patch](https://github.com/ConnorBaker/hydra-examples/blob/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a/docs/upstream/ccef35f08-examples.patch) record past comparisons, not current acceptance. Do not apply the patch to this release. In particular, an H14 receipt identifying only one library cannot establish both builds in an upgrade test.

## Revision boundaries

[Public Hydra `ce70b077b`](https://github.com/ConnorBaker/hydra/tree/ce70b077bea732e5d4a6668d5edbeb52f2855bae) supplies the unmodified services. The [deployment model, ordered roster and systemd roles](architecture.md#what-the-platforms-share) live here. Check the recipe’s [installation reads](../modules/hydra/observe.sh) and [EKS assignment preflight](architecture.md#scheduling-and-worker-identity) against the pinned schema. Neither requires an upstream patch.

## Recovery cases

These are test sources, **not pass reports**. The linked native cases run under Hydra’s [postgres-core shard](https://github.com/ConnorBaker/hydra/blob/ce70b077bea732e5d4a6668d5edbeb52f2855bae/lean-tests/default.nix#L927-L980) (`checks.x86_64-linux.lean-laws.shards.postgres-core`). Run the [recipe checks](testing.md) separately.

### H12 Evaluator progress

- **Hydra:** [SealedMultiPageRecovery](https://github.com/ConnorBaker/hydra/blob/ce70b077bea732e5d4a6668d5edbeb52f2855bae/lean-tests/gateways/SealedMultiPageRecovery.lean#L220-L267) drops the reply after committing 128 of 129 reports. Recovery must reach 129 with one stable child and no evaluation hold.
- **Recipes:** `evaluator-outage-safety` checks open, unsealed attempts separately. The `drain` probe must reject busy or stale listeners. A drain receipt proves neither producer exit nor release of charges.

### H13 Installation and run handles

- **Hydra:** [SetupPrecommitRecovery](https://github.com/ConnorBaker/hydra/blob/ce70b077bea732e5d4a6668d5edbeb52f2855bae/lean-tests/control/SetupPrecommitRecovery.lean#L246-L282) requires inspection and continuation to reject a same-name replacement database with a different OID. It restores the original before continuing and recovering the receipt. This is not permission to resume a recipe install.
- **Recipes:** The `gateway` probe loses a reply and a process. Require the peer to return the original `(epoch, runId)` for the exact jobset, token and force flag, never the latest run. Check conflicts, changed installation bindings and ingress restrictions separately.

### H14 Worker incident replay

- **Hydra:** [PrejoinCrossVersionReplay](https://github.com/ConnorBaker/hydra/blob/ce70b077bea732e5d4a6668d5edbeb52f2855bae/lean-tests/control/PrejoinCrossVersionReplay.lean#L209-L254) seeds old recovery rows. Replaying the old incident must reconcile only 301/302 and preserve replacement grant 303. A new incident retires 303. This is not a two-binary upgrade test.
- **Recipes:** `systemd-fleet-peer-loss` and `eks-fleet-k3s-load` require delayed workers to return after unused grants retire. Check that only the replacement executes. Synthetic incident evidence cannot establish EC2 termination.

### H15 Shared admission

- **Hydra:** [SharedGroupEvaluationBudget](https://github.com/ConnorBaker/hydra/blob/ce70b077bea732e5d4a6668d5edbeb52f2855bae/lean-tests/gateways/SharedGroupEvaluationBudget.lean#L434-L466) stages a takeover with two tokens. Cancelling one must not admit competing work at the four-unit limit.
- **Recipes:** Check actual Starts in the [pooled and unpooled trials](testing.md#shared-budget-trial) for both lanes on hosts and Pods. Unread backlog is `null`, not zero. Compare `shared-evaluation`: sharing a listener does not pool limits. These PostgreSQL trials do not run the child builds.

### H16 Worker readmission before dispatch

- **Hydra:** [HostGroupFencedActivation](https://github.com/ConnorBaker/hydra/blob/ce70b077bea732e5d4a6668d5edbeb52f2855bae/lean-tests/control/HostGroupFencedActivation.lean#L322-L420) checks that the activation barrier blocks new grants and claims and rejects a stale token after reopening.
- **Recipes:** [Readmission tests](../tests/ec2/test_fenced_activation.py) reject missing archives and changed boots. Their [simulated activation](../tests/ec2/fenced_activation.py) and [schema](../tests/ec2/activation-evidence.sql) are not part of `deploy-ec2`. The `loss-supervisor` drill interrupts a simulated power operation, not activation. Neither a timeout nor an unreachable worker authorizes redispatch.

## Contributing a case

Keep protocol decisions in Hydra. Prefer a native counterexample and a packaged interface over duplicating schema-specific logic. Do not splice sources, patch binaries or add a second pin. Keep provider identity, manifests and independent observations here.

Before adopting a pin, verify the native checks. Require work on both lanes, exact replay and cold signed recovery through writer loss (`systemd-fleet-patroni-shared`), capacity controller loss (`systemd-fleet-capacity`) and worker loss (`eks-fleet-k3s-shared`). Also exercise the [full shared application rosters](testing.md#full-shared-application-rosters): the smaller writer and worker drills do not exercise the recommended listener and builder counts. Guest evidence is not a live AWS trial.
