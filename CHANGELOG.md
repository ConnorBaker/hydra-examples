# Hydra Recipes changelog

## Unreleased

- Renamed the GitHub repository from `ConnorBaker/hydra-examples` to `ConnorBaker/hydra-recipes`. New consumers should use the new URL. Keep existing installation state, backend keys, working releases and original locks intact.
- Licensed original Recipes code and documentation under [MIT](LICENSE). Third-party terms remain separate.

- Added [custom two-job sites](docs/consumer.md), provider-neutral operator names and an explicit OpenTofu root. New workload identities require fresh installations.
- Added [offline maintenance comparison](docs/lifecycle.md#offline-change-review) and a [candidate manifest](docs/releases.md#recompute-the-candidate-manifest). Neither authorizes deployment.

- Defined the [three profile names and support states](docs/support.md#what-these-recipes-support) for the nine existing grouped deployments. All remain candidates.
- Documented [versioning, release gates and dependency license review](docs/releases.md) and [private vulnerability reporting](SECURITY.md).
- Added provider-inherited [AWS](docs/tofu-aws.md) and [Azure/Google](docs/tofu-cloud.md) child modules for independent, fresh site roots. Standalone state addresses remain unchanged.
- Added the [manual CI workflow](docs/ci.md), [lifecycle guide](docs/lifecycle.md) and [qualification matrix](docs/qualification.md).

No deployment release or state migration is announced here. For older installations, use the [historical guidance](docs/support.md#if-you-already-operate-a-fleet).
