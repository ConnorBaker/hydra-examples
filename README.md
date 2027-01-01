# Hydra Recipes

To try Hydra without cloud infrastructure, start with [Hydra’s local example](https://github.com/ConnorBaker/hydra/tree/56441ee330387873ec0cc9cd9ee85a71bd30229d/examples/local). These recipes cover distributed fleets with two jobsets, PostgreSQL and signed output recovery. Start from **fresh state** on one provider.

> **Development checkout — do not deploy.** The recipes use one [locked](flake.lock), unmodified public Hydra revision (`56441ee33`). Local checks are not release approval. Start with [local testing](docs/testing.md#start-locally); for an existing installation, see [support and compatibility](docs/support.md#if-you-already-operate-a-fleet).

[Architecture](docs/architecture.md) · [Local testing](docs/testing.md) · [Maintainer map](docs/upstream.md) · [Maintainer handoff](docs/handoff.md)

Start with the [support matrix](docs/support.md), [operational lifecycle](docs/lifecycle.md) and [qualification gates](docs/qualification.md). Use an independent OpenTofu root for [AWS](docs/tofu-aws.md) or [Azure and Google Cloud](docs/tofu-cloud.md). Maintainers: [manual CI](docs/ci.md), [release policy](docs/releases.md), [changelog](CHANGELOG.md) and [security](SECURITY.md).

## Bring your own workload

Use the [catalog template](docs/consumer.md#local-preflight) from a pinned Recipes revision to package your own trusted Nix jobs. Give each jobset a name and explicitly assign it to `a` or `b`. The catalog maps `manual → a` and `index → b` in project `catalog`, both selecting `release.artifact/out`. It is a consumer, not another deployment profile.

**Which checkout matters.** Run the following in Recipes for the stock `demo` workload. For a custom site run the apps from the locked consumer instead, with its reviewed inventory or caller root. Keep the [site manifest](docs/releases.md#private-site-manifest) and operator evidence outside both trees:

```bash
nix run .#vm -- managed-ec2 inventory "$file"
nix run .#kubernetes -- --context "$context" --root "$infrastructure" --state-dir "$state" status
```

## Choose a recipe

### Grouped fleets — three deployment models on each cloud

| Deployment | AWS | Azure | Google Cloud |
|---|---|---|---|
| Self-managed PostgreSQL HA | [EC2](examples/nixos-ha/README.md) | [Azure VMs](examples/azure/fleet/nixos-ha.tfvars.json) | [Compute Engine](examples/gcp/fleet/nixos-ha.tfvars.json) |
| Managed PostgreSQL, elected VM capacity, messaging | [RDS + SQS](examples/managed-ec2/README.md) | [Flexible Server + Service Bus](examples/azure/fleet/managed.tfvars.json) | [Cloud SQL + Pub/Sub](examples/gcp/fleet/managed.tfvars.json) |
| Kubernetes, elastic services and builders | [EKS](examples/eks-fleet/README.md) | [AKS](examples/azure/fleet/kubernetes.tfvars.json) | [GKE Standard](examples/gcp/fleet/kubernetes.tfvars.json) |

Start with the [Azure and Google Cloud installation guide](docs/cloud-fleet.md) or the AWS guides below. For Azure and Google Cloud, start with an existing private network or the [VNet](examples/azure/network/README.md) or [VPC](examples/gcp/network/README.md) root. Optional [managed jobs](docs/cloud-delivery.md) poll Service Bus or Pub/Sub. Publication uses provider identity and a local adapter to the native Blob or Cloud Storage API. Keep traffic closed through signed recovery. See [where the cloud recipes differ](docs/architecture.md#where-the-cloud-recipes-differ). Provider-specific failover, IAM and live parity have not been verified.

### AWS reference profiles

Each AWS recipe has an [OpenTofu JSON variable file](https://opentofu.org/docs/language/values/variables/#variable-definitions-tfvars-files) for a **new** fleet. Replace the placeholders in a private copy and keep the `.tfvars.json` suffix.

| Example | Choose this when… | Always running | Build capacity |
| --- | --- | --- | --- |
| [NixOS HA](examples/nixos-ha/README.md) | You want to operate PostgreSQL yourself, without Kubernetes. | 12 EC2 machines: three Patroni/etcd members in three zones, three controllers, four evaluator listeners and two workers. | Two workers, configurable to 2–32 at first provisioning. Placement changes; the fleet stays up. |
| [Managed EC2](examples/managed-ec2/README.md) | You want RDS and queue delivery without Kubernetes. | Multi-AZ RDS PostgreSQL 18 and seven controller/evaluator machines. Supply two trusted capacity supervisors separately. | Nine application instances provisioned including two workers. The sample sets `"warm_workers": 1`. At zero, both can stop. Disks remain allocated. |
| [EKS fleet](examples/eks-fleet/README.md) | You want Kubernetes service autoscaling and On-Demand/Spot builders. | EKS, Multi-AZ RDS PostgreSQL 18 and two service nodes. | Four logical slots (two On-Demand, two Spot), zero warm. Hydra activates Pods; Cluster Autoscaler adjusts builder nodes. |

Both EC2 examples use an internal HTTPS load balancer and the same [EC2 installation and recovery guide](docs/ec2.md). Managed EC2 also accepts history-qualified SQS messages via Lambda. EKS offers optional private HTTPS ingress. None of these routes should be exposed as an unauthenticated public service.

## How a grouped request runs

```text
                    PROJECT/a or PROJECT/b
                            │
                   gateway registration
                            │
             shared primary evaluator listeners
                   │                   └─ authorized successor only
                   │                          recovery listeners
                   └───────────┬────────────────────┘
                        selected job
                             │
             shared queue → scheduler → worker
                                         │
                           signed output in the private cache
                                         │
                              independent reader
```

This diagram shows **shared** routing. With paired routing each jobset starts on its own journal. Both jobsets can use the same evaluator machines in shared mode. Each still has its own registration history and four evaluation units in the demo configuration. Sharing listeners does **not** let one jobset borrow the other's unused units. A peer can serve committed reports but cannot resume an arbitrary interrupted computation. See [architecture and failure behavior](docs/architecture.md).

## From an AWS plan to a verified installation

For a compatible release, use the recipe guide above and its **fresh** `example.tfvars.json`. The defaults when variables are omitted need not match the example. Use a private backend, independent operator records, Nix with flakes and an x86_64 Linux builder for NixOS systems or EKS images. Review compute, database, storage, network and recovery costs before approving resources. Live provisioning and failure drills require separate authorization.

1. Review the plan and bind the inventory. Keep traffic and queue consumption fenced. Do not reuse infrastructure state or databases from another installation.
2. Install one locked Hydra version. Preserve the original intent and receipts at each stage. Stop after an uncertain write and reconcile before proceeding.
3. Submit both jobsets. Verify the exact trigger on replay, selected derivation, delivery and release. Recover the signed outputs independently on a [cold EC2 receiver](examples/ec2-receiver/README.md) or through the [EKS recovery procedure](examples/eks-fleet/README.md#cold-recovery).
4. Open traffic deliberately. For EKS private ingress, review the [separate DNS plan](examples/eks-fleet/dns/README.md). Before retirement fence new work, drain, audit, back up and review teardown.

## Local checks

Start with the [independent consumer check](docs/testing.md#catalog-qualification). It tests selected derivations, signed staging and cold local reads. The [opt-in catalog guest](docs/testing.md#native-catalog-guests) exercises service execution and controller loss. An ARM trial is development evidence only; deployed systems still require x86_64 and hosted qualification.

`nix develop` supplies the local tools. Run `nix run .#test-terraform` from a clean checkout for mocked infrastructure plans. See [testing](docs/testing.md) for offline package checks, the shared chart and resource requirements for opt-in guest builds. Local results do not certify hosted behavior.

## Where to make changes

[Hydra’s grouped interface](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/README.md) owns the application: the shared two-lane specification, bootstrap and recovery commands, configuration validation, control and worker image builds, Helm chart, NixOS roles and protocol regressions. The examples consume **one revision** through [the lock](flake.lock).

The recipes provide [site inventory](modules/ec2/inventory.nix), [cloud configuration](examples/eks-fleet/manifests.nix), [OpenTofu modules](modules/terraform/), [operator commands](scripts/) and [deployment checks](docs/testing.md). They keep credentials, independently retained writer and platform identities, and signed cold recovery outside the application. Check [support](docs/support.md) before using an older receipt or a new revision.

## License

[MIT](LICENSE) for Hydra Recipes. Dependencies and workloads keep their [own terms](docs/releases.md#license-and-distribution). The repository is now `ConnorBaker/hydra-recipes`. Existing operators: keep the original release, locks and backend paths, including any `hydra-examples` workspace prefix. A GitHub redirect is not a state migration.
