# Where to test Hydra recovery

[Support policy](support.md): fresh installations, one Hydra revision. `nodes.hydra.locked.rev` in [flake.lock](../flake.lock) selects the build, not a branch or a sibling checkout. The [frozen maintainer handoff](https://github.com/ConnorBaker/hydra-examples/blob/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a/docs/upstream.md) and [retired adapter patch](https://github.com/ConnorBaker/hydra-examples/blob/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a/docs/upstream/ccef35f08-examples.patch) record past comparisons, not current acceptance. Do not apply the patch to this release. In particular, an H14 receipt identifying only one library cannot establish both builds in an upgrade test.

## Revision boundaries

[Public Hydra `d52739c93`](https://github.com/ConnorBaker/hydra/tree/d52739c93777eebab59ad249d904dd67cfc22eaf) supplies the unmodified services. The [deployment model, ordered roster and systemd roles](architecture.md#what-the-platforms-share) are upstream. Check Hydra’s [pre-roster reads](https://github.com/ConnorBaker/hydra/blob/d52739c93777eebab59ad249d904dd67cfc22eaf/deploy/grouped/observe.sh), [observer projections](ec2.md#observer-provisioning) and [strict scheduler preflight](architecture.md#scheduling-and-worker-identity) at the pin. None requires an upstream patch.

## Recovery cases

These are test sources, **not pass reports**. The linked native cases run under Hydra’s [postgres-core shard](https://github.com/ConnorBaker/hydra/blob/d52739c93777eebab59ad249d904dd67cfc22eaf/lean-tests/default.nix#L927-L980) (`checks.<system>.lean-laws.shards.postgres-core`). Use the [locked native commands](testing.md#locked-hydra-checks); run the [recipe checks](testing.md) separately.

### H12 Evaluator progress

- **Hydra:** [SealedMultiPageRecovery](https://github.com/ConnorBaker/hydra/blob/d52739c93777eebab59ad249d904dd67cfc22eaf/lean-tests/gateways/SealedMultiPageRecovery.lean#L220-L267) drops the reply after committing 128 of 129 reports. Recovery must reach 129 with one stable child and no evaluation hold.

### H13 Installation and run handles

- **Hydra:** [SetupPrecommitRecovery](https://github.com/ConnorBaker/hydra/blob/d52739c93777eebab59ad249d904dd67cfc22eaf/lean-tests/control/SetupPrecommitRecovery.lean#L246-L282) requires inspection and continuation to reject a same-name replacement database with a different OID. It restores the original before continuing and recovering the receipt. This is not permission to resume a recipe install.

### H14 Worker incident replay

- **Hydra:** [PrejoinCrossVersionReplay](https://github.com/ConnorBaker/hydra/blob/d52739c93777eebab59ad249d904dd67cfc22eaf/lean-tests/control/PrejoinCrossVersionReplay.lean#L209-L254) seeds old recovery rows. Replaying the old incident must reconcile only 301/302 and preserve replacement grant 303. A new incident retires 303. This is not a two-binary upgrade test.

### H15 Shared admission

- **Hydra:** [SharedGroupEvaluationBudget](https://github.com/ConnorBaker/hydra/blob/d52739c93777eebab59ad249d904dd67cfc22eaf/lean-tests/gateways/SharedGroupEvaluationBudget.lean#L434-L466) stages a takeover with two tokens. Cancelling one must not admit competing work at the four-unit limit.

### H16 Worker readmission before dispatch

- **Hydra:** [HostGroupFencedActivation](https://github.com/ConnorBaker/hydra/blob/d52739c93777eebab59ad249d904dd67cfc22eaf/lean-tests/control/HostGroupFencedActivation.lean#L322-L420) checks that the activation barrier blocks new grants and claims and rejects a stale token after reopening.

## Contributing a case

Keep protocol decisions in Hydra. Prefer a native counterexample and a packaged interface over duplicating schema-specific logic. Do not splice sources, patch binaries or add a second pin. Keep provider identity, manifests and independent observations here.

The [deployment checks](testing.md) cover recipe-owned boundaries, not these protocols. Do not infer any proof, pass or provider guarantee from the existence of a test. Require an explicit refinement argument for the executable path and identify environmental assumptions separately.
