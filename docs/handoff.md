# Maintainer handoff

**Not a release receipt.** Verify the exact recipes commit and public lock with the [native checks](testing.md). The previous runner, research-only controllers, broad fault matrix and internal Lean/SQL reproducers were retired, not passed or moved. Earlier campaigns are available through [history](support.md#if-you-already-operate-a-fleet). Keep failures as upstream counterexamples, not production options here.

## Ownership

- [Grouped deployments](architecture.md) on AWS, [Azure and Google Cloud](cloud-fleet.md): verify the real operator boundary, not internal scheduler or journal transitions. Keep identity, independently retained intent, placement, external evidence of termination, and recovery of signed bytes here. A controller cannot infer these from a queue report. Do not give administrative credentials to the application.

## What to qualify next

1. Check both spelling variants of the [catalog](consumer.md), the independent [site manifest](releases.md#private-site-manifest) and the [change review rehearsal](lifecycle.md#rehearse-with-the-catalog). Run the mock caller and all standalone suites. Preserve exact deployment lock identities; see the [pool opener compatibility constraint](upstream.md#known-compatibility-constraint-at-this-pin).
2. Run the [opt-in reference drill](testing.md#native-catalog-guests) on a separately approved native KVM builder. Keep ARM development results separate from mandatory x86_64 qualification. An evaluated target, synthetic status or signed local build is not a completed service run.
3. Qualify a disposable managed VM and Kubernetes site first, then each remaining combination [individually](qualification.md). Keep candidate status until there is independent provider, lifecycle, cost and release evidence. No hosted or signing environment is configured here.

## Ownership boundaries to preserve

[Architecture checks](../tests/architecture.py) reject literal private Hydra schema references in deployment code. Use the public `hydra.lib.fleetObserver` directory as a unit, not a copy of the adapter. Never add an unpublished override or a second implementation to bypass a refusal. The [upstream map](upstream.md) identifies historical failure classes.

- **Native cutover:** use [Hydra’s published checks](testing.md#locked-hydra-checks) for the real `--single-selection` and multi-generation capacity behavior at each pin. Check role-qualified directories separately. Keep the external identity and settlement checks: read-only views are not authority for recovery and do not provide a single atomic observation across databases.
- **Installation:** `fleet-inspect.sql` checks a single application's own database on the writer. The [phase adapter](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/observe.sh) chooses the services to inspect. Role checks use the actual proposed credentials, including both physical journals. A read does not authorize repeating setup or roster installation. After grants the VM operator must use the independent observer. All VM controllers run the standard grouped services. Keep evaluator admission and managed worker power separate from controller availability.
- **Kubernetes:** use the [public workload renderer](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/kubernetes/README.md) and [serial Helm releases](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/helm/hydra-grouped/README.md). Keep provider ingress, account annotations, Spot tolerations and the native cache gateway in the site overlay. Never adopt existing releases or make Helm control live worker scale. Preserve the deployment and independent recovery tests.
