# Hydra deployment recipes for AWS

To try Hydra without AWS, start with [Hydra’s local example](https://github.com/ConnorBaker/hydra/tree/ce70b077bea732e5d4a6668d5edbeb52f2855bae/examples/local). These three recipes target **fresh** AWS installations. Each runs two jobsets, `demo/a` and `demo/b`, on separate evaluator and builder machines and publishes signed outputs to private S3.

> **Development checkout — do not deploy.** The recipes use one [locked](flake.lock), unmodified public Hydra revision (`ce70b077b`). Local checks are not release approval. Start with [local testing](docs/testing.md#start-locally); for an existing installation, see [support and compatibility](docs/support.md#if-you-already-operate-a-fleet).

[Architecture](docs/architecture.md) · [Local testing](docs/testing.md) · [Maintainer map](docs/upstream.md) · [Maintainer handoff](docs/handoff.md)

## Choose a recipe

Each recipe has an [OpenTofu JSON variable file](https://opentofu.org/docs/language/values/variables/#variable-definitions-tfvars-files) for a **new** fleet. Replace the placeholders in a private copy and keep the `.tfvars.json` suffix.

| Example | Choose this when… | Always running | Build capacity |
| --- | --- | --- | --- |
| [NixOS HA](examples/nixos-ha/README.md) | You want to operate PostgreSQL yourself, without Kubernetes. | 12 EC2 machines: three Patroni/etcd members in three zones, three controllers, four evaluator listeners and two workers. | Two workers, configurable to 2–32 at first provisioning. Placement changes; the fleet stays up. |
| [Managed EC2](examples/managed-ec2/README.md) | You want RDS and queue delivery without Kubernetes. | Multi-AZ RDS PostgreSQL 18 and seven controller/evaluator machines. Supply two trusted capacity supervisors separately. | Nine application instances provisioned including two workers. The sample sets `"warm_workers": 1`. At zero, both can stop. Disks remain allocated. |
| [EKS fleet](examples/eks-fleet/README.md) | You want Kubernetes service autoscaling and On-Demand/Spot builders. | EKS, Multi-AZ RDS PostgreSQL 18 and two service nodes. | Four logical slots (two On-Demand, two Spot), zero warm. Hydra activates Pods; Cluster Autoscaler adjusts builder nodes. |

Both EC2 examples use an internal HTTPS load balancer and the same [EC2 installation and recovery guide](docs/ec2.md). Managed EC2 also accepts history-qualified SQS messages via Lambda. EKS offers optional private HTTPS ingress. None of these routes should be exposed as an unauthenticated public service.

## How a request runs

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
                           signed output in S3
                                         │
                              independent reader
```

Both jobsets can use the same evaluator machines. Each still has its own registration history and four evaluation units in the demo configuration. Sharing listeners does **not** let one jobset borrow the other's unused units. A peer can serve committed reports but cannot resume an arbitrary interrupted computation. See [architecture and failure behavior](docs/architecture.md).

## From a plan to a verified installation

For a compatible release, use the recipe guide above and its **fresh** `example.tfvars.json`. The defaults when variables are omitted need not match the example. Use a private backend, independent operator records, Nix with flakes and an x86_64 Linux builder for NixOS systems or EKS images. Review compute, database, storage, network and recovery costs before approving resources. Live provisioning and failure drills require separate authorization.

1. Review the plan and bind the inventory. Keep traffic and queue consumption fenced. Do not reuse infrastructure state or databases from another installation.
2. Install one locked Hydra version. Preserve the original intent and receipts at each stage. Stop after an uncertain write and reconcile before proceeding.
3. Submit both jobsets. Verify the exact trigger on replay, selected derivation, delivery and release. Recover the signed outputs independently on a [cold EC2 receiver](examples/ec2-receiver/README.md) or through the [EKS recovery procedure](examples/eks-fleet/README.md#cold-recovery).
4. Open traffic deliberately. For EKS private ingress, review the [separate DNS plan](examples/eks-fleet/dns/README.md). Before retirement fence new work, drain, audit, back up and review teardown.

## Local checks

From a clean checkout, run `python3 -B -m unittest discover -s tests/acceptance` for the synthetic runner tests. With flakes enabled, `nix develop` supplies the tools and `nix run .#test-terraform` checks mocked infrastructure plans. These checks do not deploy resources or run a Hydra workload.

The only [flake packages](nix/packages.nix) are the EKS control and worker images. Use the [test runner](docs/testing.md#reproducible-acceptance) for offline inputs, integration scenarios and the larger Linux/KVM drills. Local results do not certify hosted behavior or recovery from arbitrary permanent loss.

## Where to make changes

[Hydra](https://github.com/ConnorBaker/hydra/tree/ce70b077bea732e5d4a6668d5edbeb52f2855bae) supplies the services, including the HiGHS placement planner. This repository supplies the [demo inputs](modules/hydra/demo.nix), [grouped configuration and roster](modules/hydra/grouped/), [systemd roles](modules/nixos/fleet.nix), [EC2 operations](modules/ec2/), [EKS manifests](examples/eks-fleet/manifests.nix) and [OpenTofu modules](modules/terraform/). [Nix](nix/apps.nix) packages the [operator commands](scripts/). See the [fleet tests](tests/fleet/) for replay, release and artifact recovery, and [support](docs/support.md) for prior revisions and the historical execution ledger.
