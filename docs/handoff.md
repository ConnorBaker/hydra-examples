# Maintainer handoff

**Not a release receipt.** Verify the exact recipes commit and public lock with the [native checks](testing.md). The previous runner, research-only controllers, broad fault matrix and internal Lean/SQL reproducers were retired, not passed or moved. Earlier campaigns are available through [history](support.md#if-you-already-operate-a-fleet). Keep failures as upstream counterexamples, not production options here.

## Ownership

- [Portable deployment](portable.md): Azure and GCP each own one OpenTofu root with mutually exclusive VM and Kubernetes inputs. Keep both modes on the same [public tools](../nix/packages.nix). One [Helm chart](../examples/two-hosts/templates/hosts.yaml) supplies disposable hosts, not role orchestration. Do not add a cloud abstraction layer or make admin credentials available to the application.
- [Grouped deployments](architecture.md) on AWS, [Azure and Google Cloud](cloud-fleet.md): verify the real operator boundary, not internal scheduler or journal transitions. Keep identity, independently retained intent, placement, external evidence of termination, and recovery of signed bytes here. A controller cannot infer these from a queue report.

## What to simplify next

The [private SQL inventory](../tests/baseline/private-sql.json) is a ceiling for existing grouped operators, not an API for new recipes. Retire each dependency when a published Hydra pin provides the needed guarantees. Never add an unpublished override or a second implementation to bypass a refusal. The [upstream map](upstream.md) identifies historical failure classes.

- **Native cutover:** use [Hydra’s published checks](testing.md#locked-hydra-checks) for the real `--single-selection` and multi-generation capacity behavior at each pin. Check role-qualified directories separately. Keep the external identity and settlement checks: read-only views are not authority for recovery and do not provide a single atomic observation across databases.
- **Remaining SQL:** pre-roster checks and local role binding still need direct access. The standby sampler consumes the public group inspection and uses only PostgreSQL’s activity catalog for peer health. Do not grant more database privileges to bypass a failed read.
- **Kubernetes:** The [upstream chart](https://github.com/ConnorBaker/hydra/blob/bba84fb592373b26eb50b32f4ca4da512c039ebe/deploy/helm/hydra/templates/managed-warm-worker-bootstrap.yaml) emits worker YAML inside a ConfigMap. Keep the [worker renderer](../modules/eks/builders.nix) until it preserves signed publication, key mounts, writer identity, immutable configuration, warm startup and pool placement. Only Hydra’s scaler should control live worker replicas.
