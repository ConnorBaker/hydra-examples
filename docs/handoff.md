# Maintainer handoff

**Not a release receipt.** Verify the exact recipes commit and public lock with the [native checks](testing.md). The previous runner, research-only controllers, broad fault matrix and internal Lean/SQL reproducers were retired, not passed or moved. Earlier campaigns are available through [history](support.md#if-you-already-operate-a-fleet). Keep failures as upstream counterexamples, not production options here.

## Ownership

- [Portable deployment](portable.md): Azure and GCP each own one OpenTofu root with mutually exclusive VM and Kubernetes inputs. Keep both modes on the same [public tools](../nix/packages.nix). One [Helm chart](../examples/two-hosts/templates/hosts.yaml) supplies disposable hosts, not role orchestration. Do not add a cloud abstraction layer or make admin credentials available to the application.
- [Grouped deployments](architecture.md) on AWS, [Azure and Google Cloud](cloud-fleet.md): verify the real operator boundary, not internal scheduler or journal transitions. Keep identity, independently retained intent, placement, external evidence of termination, and recovery of signed bytes here. A controller cannot infer these from a queue report.

## What to simplify next

[Architecture checks](../tests/architecture.py) reject literal private Hydra schema references in deployment code. Use the public `hydra.lib.fleetObserver` directory as a unit, not a copy of the adapter. Never add an unpublished override or a second implementation to bypass a refusal. The [upstream map](upstream.md) identifies historical failure classes.

- **Native cutover:** use [Hydra’s published checks](testing.md#locked-hydra-checks) for the real `--single-selection` and multi-generation capacity behavior at each pin. Check role-qualified directories separately. Keep the external identity and settlement checks: read-only views are not authority for recovery and do not provide a single atomic observation across databases.
- **Installation:** `fleet-inspect.sql` checks a single application's own database on the writer. The [phase adapter](https://github.com/ConnorBaker/hydra/blob/67d9c6f4e08e9884d8e7da48c15219b19cf3e32a/deploy/grouped/observe.sh) chooses the services to inspect. Role checks use the actual proposed credentials, including both physical journals. A read does not authorize repeating setup or roster installation. After grants the VM operator must use the independent observer. The spare controller uses public host-group demand and PostgreSQL’s own activity catalog for peer health.
- **Kubernetes:** use the [public workload renderer](https://github.com/ConnorBaker/hydra/blob/67d9c6f4e08e9884d8e7da48c15219b19cf3e32a/deploy/grouped/kubernetes/README.md) and [serial Helm releases](https://github.com/ConnorBaker/hydra/blob/67d9c6f4e08e9884d8e7da48c15219b19cf3e32a/deploy/helm/hydra-grouped/README.md). Keep provider ingress, account annotations, Spot tolerations and the native cache gateway in the site overlay. Never adopt existing releases or make Helm control live worker scale. Preserve the deployment and independent recovery tests.
