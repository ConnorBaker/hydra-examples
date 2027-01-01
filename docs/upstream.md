# Where to test Hydra recovery

[Support policy](support.md): fresh installations, one Hydra revision. `nodes.hydra.locked.rev` in [flake.lock](../flake.lock) selects the build, not a branch or a sibling checkout. The [frozen maintainer handoff](https://github.com/ConnorBaker/hydra-recipes/blob/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a/docs/upstream.md) and [retired adapter patch](https://github.com/ConnorBaker/hydra-recipes/blob/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a/docs/upstream/ccef35f08-examples.patch) record past comparisons, not current acceptance. Do not apply the patch to this release. In particular, an H14 receipt identifying only one library cannot establish both builds in an upgrade test.

## Revision boundaries

[Public Hydra `c5bde5aaa`](https://github.com/ConnorBaker/hydra/tree/c5bde5aaa8b426bc448d0f76707c2df1098610bc) supplies the unmodified services. The [deployment model, ordered roster and systemd roles](architecture.md#what-the-platforms-share) are upstream. Check Hydra’s [pre-roster reads](https://github.com/ConnorBaker/hydra/blob/c5bde5aaa8b426bc448d0f76707c2df1098610bc/deploy/grouped/observe.sh), [observer projections](ec2.md#observer-provisioning) and [strict scheduler preflight](architecture.md#scheduling-and-worker-identity) at the pin. None requires an upstream patch.

### Known compatibility constraint at this pin

Hydra recorded a PostgreSQL launch-pool reopen versus fresh grant deadlock (`40P01`, L10) on `c5bde5aaa`. The upstream lock-order correction in `08e063336` is **not included** here. Do not infer quiescence from one successful reopen or a transient SQL error. Stop, preserve the original intent and reconcile its outcome. Do not mix old and new pool openers. A future candidate must use one matching initializer, controller, portable controller and worker set and rerun the [qualification gates](qualification.md). This is not a rolling upgrade procedure.

## Recovery cases

These are test sources, **not pass reports**. The linked native cases run under Hydra’s [postgres-core shard](https://github.com/ConnorBaker/hydra/blob/c5bde5aaa8b426bc448d0f76707c2df1098610bc/lean-tests/default.nix#L932-L984) (`checks.<system>.lean-laws.shards.postgres-core`). Use the [locked native commands](testing.md#locked-hydra-checks); run the [recipe checks](testing.md) separately.

### H7 Incomplete WAL before promotion

Hydra owns the promotion predicate. The [isolated PostgreSQL pair](https://github.com/ConnorBaker/hydra-recipes/blob/78e88adf9229fca64be4574f3982439d0ed91cdf/tests/ec2/replay.nix) and [original counterexample](https://github.com/ConnorBaker/hydra-recipes/blob/78e88adf9229fca64be4574f3982439d0ed91cdf/tests/ec2/replay.py) are archived at `78e88ad` (check `replay-guard` on Linux in that checkout only). Hydra published both files unchanged at `b8a7df4957070713a2640a52aadf01e175a1a27e` as `examples/nixos-ha/automatic/replay.{nix,py}` with the Linux `postgres-replay-guard` check. That later change is **not in this lock**.

A standby can be **unpaused** with received WAL ending inside a record. In the archived control, `pg_walinspect` on both members subsequently showed `0/3008B10 < 0/300C000 < 0/300D9A0` for a 20,064-byte record. A second open transaction lost its writer at `replay=0/30154D0`, `received=0/301A000`. Require refusal both immediately and after a failed reconnect. Separately check refusal for a complete but paused commit and acceptance after replay. Only in the isolated control, **without any promotion**, the original writer recovered on its original timeline; the interrupted marker was absent and a later commit replayed. Never force promotion to bridge the gap. The [Patroni deployment drill](testing.md#grouped-aws-guest-checks) still checks actual failover and routing, not this cut point.

### H12 Evaluator progress

- **Hydra:** [SealedMultiPageRecovery](https://github.com/ConnorBaker/hydra/blob/c5bde5aaa8b426bc448d0f76707c2df1098610bc/lean-tests/gateways/SealedMultiPageRecovery.lean#L213-L260) drops the reply after committing 128 of 129 reports. Recovery must reach 129 with one stable child and no evaluation hold.

### H13 Installation and run handles

- **Hydra:** [SetupPrecommitRecovery](https://github.com/ConnorBaker/hydra/blob/c5bde5aaa8b426bc448d0f76707c2df1098610bc/lean-tests/control/SetupPrecommitRecovery.lean#L246-L282) requires inspection and continuation to reject a same-name replacement database with a different OID. It restores the original before continuing and recovering the receipt. This is not permission to resume a recipe install.

### H14 Worker incident replay

- **Hydra:** [PrejoinCrossVersionReplay](https://github.com/ConnorBaker/hydra/blob/c5bde5aaa8b426bc448d0f76707c2df1098610bc/lean-tests/control/PrejoinCrossVersionReplay.lean#L209-L254) seeds old recovery rows. Replaying the old incident must reconcile only 301/302 and preserve replacement grant 303. A new incident retires 303. This is not a two-binary upgrade test.

### H15 Shared admission

- **Hydra:** [SharedGroupEvaluationBudget](https://github.com/ConnorBaker/hydra/blob/c5bde5aaa8b426bc448d0f76707c2df1098610bc/lean-tests/gateways/SharedGroupEvaluationBudget.lean#L749-L787) stages a takeover with two tokens. Cancelling one must not admit competing work at the four-unit limit.

### H16 Worker readmission before dispatch

- **Hydra:** [HostGroupFencedActivation](https://github.com/ConnorBaker/hydra/blob/c5bde5aaa8b426bc448d0f76707c2df1098610bc/lean-tests/control/HostGroupFencedActivation.lean#L322-L420) checks that the activation barrier blocks new grants and claims and rejects a stale token after reopening.

## Contributing a case

Keep protocol decisions in Hydra. Prefer a native counterexample and a packaged interface over duplicating schema-specific logic. Do not splice sources, patch binaries or add a second pin. Keep provider identity, manifests and independent observations here.

The [deployment checks](testing.md) cover recipe-owned boundaries, not these protocols. Do not infer any proof, pass or provider guarantee from the existence of a test. Require an explicit refinement argument for the executable path and identify environmental assumptions separately.

### Provider transport boundaries

- The public grouped model supports S3 or a credential-free HTTP cache selector, not a Blob/GCS store URL with refreshable provider identity. A generic reverse proxy cannot add per-provider conditional creation or distinguish an already committed byte-identical upload from a conflicting object. The [site adapter](../modules/hydra/native_cache.py) does only this transport; Nix and Hydra own closure identity, signing and recovery. Remove it when a supported private store provides equivalent reader isolation, creation, renewal and conflict behavior.
- A managed job replaces the consumer VM, not the acknowledgment rule. A successful scheduler invocation can precede a failed gateway response. Keep the existing one-batch receipt adapter until a managed delivery target can validate the exact durable wire receipt before acknowledging. No job is authority to override the installed roster.
- No application service or shell wrapper can authorize a new installation from missing independent records. The public initializer still separates trusted all-login provisioning from split-login stages. The site supplies the original host and Pod identities and durable witnesses; keep manual repair outside ordinary deployment.
