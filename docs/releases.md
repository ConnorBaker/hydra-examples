# Hydra Recipes release policy

**Unreleased.** These are requirements for maintainers, not evidence of a release. Check [support status](support.md) before choosing a profile.

## License and distribution

The original Recipes code and documentation are [MIT licensed](../LICENSE). Include the copyright and license notice with copies or substantial portions. That grant does not relicense [Hydra](https://github.com/ConnorBaker/hydra/blob/c5bde5aaa8b426bc448d0f76707c2df1098610bc/COPYING), third-party binaries, inputs or consumer workloads. Before distributing any assembled artifact, inventory what it contains and meet each component’s source, notice and redistribution requirements. The project has **not** authorized an official release or registry publication.

## Versions and compatibility

Version Recipes using [SemVer](https://semver.org/spec/v2.0.0.html), independently of Hydra, the chart, provider versions and persisted record formats. This development checkout promises no stable Recipes interface. For `0.x.y` releases:

- Increase the patch number (`y`) for backward-compatible fixes. Increase the minor number (`x`) and reset `y` to zero for new features, deprecations or breaking changes. A minor update can require changes to consumer configuration.
- List the public interface of each release: documented flake outputs and arguments, NixOS options, OpenTofu module inputs and outputs, operator commands, defaults and machine-readable results. Within a minor line, preserve those contracts. Preserve the [sample signatures](../tests/baseline/compare.py) and test independent consumers. Never refresh a baseline to hide a regression. Internal helpers, incidental file layout, human-readable logs and features marked experimental are not stable interfaces.
- Record changes and their affected profiles under [Unreleased](../CHANGELOG.md#unreleased) before merging. Explain breaking changes and the action required of consumers. Announce deprecation with the replacement or safe exit and the earliest removal version. Normally remove only in a later minor version. A safety issue can require immediate withdrawal; record the scope and operator action.

Interface compatibility is for **fresh installations**, not saved OpenTofu state, databases, operator directories, receipts or an installed fleet. Even a patch does not authorize an in-place upgrade, mixed binaries or rollback. Pin the exact commit and lock; follow the [recovery boundaries](support.md#recovery-boundaries) for existing installations.

## Before publication

1. Complete the component license and notices review. Verify a working [private reporting channel](../SECURITY.md) before offering support. Review breaking changes, known limitations and the upstream pin. Identify each provider/profile and optional feature proposed for support.
2. Collect [acceptance evidence](testing.md) for the exact clean Recipes commit and lock, including the guest drills. Review [qualification](qualification.md) separately for each proposed configuration, including authorized live provider, lifecycle and cost evidence. Missing, stale, skipped or failed checks are not passes.
3. Bind the version, source revision, lock digest, Hydra revision, build provenance, artifact digests by role, evidence references and support decisions (including duration or end conditions) in a release manifest. Keep private site evidence out of published material. Sign the manifest and verify the signature independently against an approved release identity. Never use a fleet’s cache signing key.
4. Obtain explicit publication approval. Publish immutable versioned material with its verified manifest, support scope and dated changelog. A tag, passing CI run or valid signature alone does not promote a candidate or authorize live operations.
