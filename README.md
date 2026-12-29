# Hydra deployment recipes for AWS, Azure and Google Cloud

To try Hydra without cloud infrastructure, start with [Hydra’s local example](https://github.com/ConnorBaker/hydra/tree/67d9c6f4e08e9884d8e7da48c15219b19cf3e32a/examples/local). For a scheduled build across two private machines, use the portable recipes below. For grouped jobsets, independent evaluators, and signed output recovery, use a grouped fleet. Start from **fresh state** in every case.

> **Development checkout — do not deploy.** The recipes use one [locked](flake.lock), unmodified public Hydra revision (`67d9c6f4e`). Local checks are not release approval. Start with [local testing](docs/testing.md#start-locally); for an existing installation, see [support and compatibility](docs/support.md#if-you-already-operate-a-fleet).

[Architecture](docs/architecture.md) · [Local testing](docs/testing.md) · [Maintainer map](docs/upstream.md) · [Maintainer handoff](docs/handoff.md)

## Choose a recipe

### Grouped fleets — three deployment models on each cloud

| Deployment | AWS | Azure | Google Cloud |
|---|---|---|---|
| Self-managed PostgreSQL HA | [EC2](examples/nixos-ha/README.md) | [Azure VMs](examples/azure/fleet/nixos-ha.tfvars.json) | [Compute Engine](examples/gcp/fleet/nixos-ha.tfvars.json) |
| Managed PostgreSQL, elected VM capacity, messaging | [RDS + SQS](examples/managed-ec2/README.md) | [Flexible Server + Service Bus](examples/azure/fleet/managed.tfvars.json) | [Cloud SQL + Pub/Sub](examples/gcp/fleet/managed.tfvars.json) |
| Kubernetes, elastic services and builders | [EKS](examples/eks-fleet/README.md) | [AKS](examples/azure/fleet/kubernetes.tfvars.json) | [GKE Standard](examples/gcp/fleet/kubernetes.tfvars.json) |

Start with the [Azure and Google Cloud installation guide](docs/cloud-fleet.md) or the AWS guides below. Azure Blob and Google Cloud Storage use provider identities and a local cache adapter. Keep traffic closed through signed recovery. See [where the cloud recipes differ](docs/architecture.md#where-the-cloud-recipes-differ). Provider-specific failover, IAM and live parity have not been verified.

### Scheduled greeting — Azure and Google Cloud

| Provider | Virtual machines | Managed Kubernetes |
| --- | --- | --- |
| [Azure](examples/azure/README.md) | [Two private Ubuntu VMs](examples/azure/vm.tfvars.json) | [Two-node AKS](examples/azure/kubernetes.tfvars.json) |
| [Google Cloud](examples/gcp/README.md) | [Two Compute Engine VMs](examples/gcp/vm.tfvars.json) | [Two-node GKE Standard](examples/gcp/kubernetes.tfvars.json) |

Choose **one mode per state**. OpenTofu provides the machines or cluster; then follow [one shared Hydra procedure](docs/portable.md). The controller runs the UI, gateway, scheduler and launch authority. A second machine evaluates and builds `demo/hello` using its own Nix daemon. No provider-specific scheduler, database or cloud credentials in Hydra. These are trusted, single-use examples, **not** HA or durable caches. Do not use them for untrusted workloads.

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
                     demo/a or demo/b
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

Both jobsets can use the same evaluator machines. Each still has its own registration history and four evaluation units in the demo configuration. Sharing listeners does **not** let one jobset borrow the other's unused units. A peer can serve committed reports but cannot resume an arbitrary interrupted computation. See [architecture and failure behavior](docs/architecture.md).

## From an AWS plan to a verified installation

For a compatible release, use the recipe guide above and its **fresh** `example.tfvars.json`. The defaults when variables are omitted need not match the example. Use a private backend, independent operator records, Nix with flakes and an x86_64 Linux builder for NixOS systems or EKS images. Review compute, database, storage, network and recovery costs before approving resources. Live provisioning and failure drills require separate authorization.

1. Review the plan and bind the inventory. Keep traffic and queue consumption fenced. Do not reuse infrastructure state or databases from another installation.
2. Install one locked Hydra version. Preserve the original intent and receipts at each stage. Stop after an uncertain write and reconcile before proceeding.
3. Submit both jobsets. Verify the exact trigger on replay, selected derivation, delivery and release. Recover the signed outputs independently on a [cold EC2 receiver](examples/ec2-receiver/README.md) or through the [EKS recovery procedure](examples/eks-fleet/README.md#cold-recovery).
4. Open traffic deliberately. For EKS private ingress, review the [separate DNS plan](examples/eks-fleet/dns/README.md). Before retirement fence new work, drain, audit, back up and review teardown.

## Local checks

`nix develop` supplies the local tools. Run `nix run .#test-terraform` from a clean checkout for mocked infrastructure plans. See [testing](docs/testing.md) for offline package checks, the shared chart and resource requirements for opt-in guest builds. Local results do not certify hosted behavior.

## Where to make changes

[Hydra’s grouped interface](https://github.com/ConnorBaker/hydra/blob/67d9c6f4e08e9884d8e7da48c15219b19cf3e32a/deploy/grouped/README.md) owns the application: the shared two-lane specification, bootstrap and recovery commands, configuration validation, control and worker image builds, Helm chart, NixOS roles and protocol regressions. The examples consume **one revision** through [the lock](flake.lock).

The recipes provide [site inventory](modules/ec2/inventory.nix), [cloud configuration](examples/eks-fleet/manifests.nix), [OpenTofu modules](modules/terraform/), [operator commands](scripts/) and [deployment checks](docs/testing.md). They keep credentials, independently retained writer and platform identities, and signed cold recovery outside the application. Check [support](docs/support.md) before using an older receipt or a new revision.
