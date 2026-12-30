# Hydra Recipes changelog

## Unreleased

- Defined the [three profile names and support states](docs/support.md#what-these-recipes-support) for the nine existing grouped deployments. All remain candidates.
- Documented [versioning, release gates and the redistribution hold](docs/releases.md) and [private vulnerability reporting](SECURITY.md).
- Added provider-inherited [AWS](docs/tofu-aws.md) and [Azure/Google](docs/tofu-cloud.md) child modules for independent, fresh site roots. Standalone state addresses remain unchanged.
- Added the [manual CI workflow](docs/ci.md), [lifecycle guide](docs/lifecycle.md) and [qualification matrix](docs/qualification.md).

No deployment release or state migration is announced here. For older installations, use the [historical guidance](docs/support.md#if-you-already-operate-a-fleet).
