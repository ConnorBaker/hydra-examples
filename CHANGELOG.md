# Hydra Recipes changelog

## Unreleased

- Isolate systemd guests with KVM-only launchers, a private VLAN and per-machine Nix stores. [Prepare the driver separately](docs/testing.md#native-catalog-guests); verify durable registration before recovery lookup and private cache reads after publication.

- Share catalog preflight with an opt-in native ARM Linux guest. Cloud targets and the x86_64 release gates are unchanged. Check all active guides on either Linux host.
- Require the original manifest executable for stock checks as well as site checks. Reuse the checked VM inventory on every Patroni voter and test journal and receiver access on each provider.

- Pinned Hydra `56441ee33` for fresh candidates, including the launch-pool lock ordering fix and the upstream partial-WAL regression. [Keep older openers separate](docs/upstream.md#known-compatibility-constraint-at-this-pin); this is not a migration.

- Check both jobsets on every VM controller before a new canary registration. Keep lookup and replay on the original guarded route. The systemd drill now tests registration before controller activation and timer-driven advertisement.
- Verify the enabled capacity supervisor and unit in site manifests. Mock plans now use only their packaged source. Offline CI requires independent Hydra pin approval.
- Added named jobsets with explicit physical lane bindings, retaining the original `jobs` input. See [workload configuration](docs/consumer.md#define-the-workload).
- Added an opt-in [catalog fleet drill](docs/testing.md#catalog-qualification), cold local signature controls, a disposable OpenTofu caller and [site manifests](docs/releases.md#private-site-manifest).
- Tightened commissioning review to require matching release, lock, role and workload evidence. Corrected cloud runbooks for independent consumers, reader identity, queue activation and recovery. Cluster helpers no longer pre-delete occupied names; reconcile interrupted helpers before proceeding.

- Renamed the GitHub repository from `ConnorBaker/hydra-examples` to `ConnorBaker/hydra-recipes`. New consumers should use the new URL. Keep existing installation state, backend keys, working releases and original locks intact.
- Licensed original Recipes code and documentation under [MIT](LICENSE). Third-party terms remain separate.

- Added [custom two-job sites](docs/consumer.md), provider-neutral operator names and an explicit OpenTofu root. New workload identities require fresh installations.
- Added [offline maintenance comparison](docs/lifecycle.md#offline-change-review) and a [candidate manifest](docs/releases.md#recompute-the-candidate-manifest). Neither authorizes deployment.

- Defined the [three profile names and support states](docs/support.md#what-these-recipes-support) for the nine existing grouped deployments. All remain candidates.
- Documented [versioning, release gates and dependency license review](docs/releases.md) and [private vulnerability reporting](SECURITY.md).
- Added provider-inherited [AWS](docs/tofu-aws.md) and [Azure/Google](docs/tofu-cloud.md) child modules for independent, fresh site roots. Standalone state addresses remain unchanged.
- Added the [manual CI workflow](docs/ci.md), [lifecycle guide](docs/lifecycle.md) and [qualification matrix](docs/qualification.md).

No deployment release or state migration is announced here. For older installations, use the [historical guidance](docs/support.md#if-you-already-operate-a-fleet).
