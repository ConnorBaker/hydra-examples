# Hydra examples

Choose how to run [Hydra](https://github.com/ConnorBaker/hydra/tree/vibe-coding/denotational-design) on AWS. The three OpenTofu roots use the same demo jobsets, `demo/a` and `demo/b`. Each evaluates Nix expressions, schedules builds across independent workers and publishes signed outputs to private S3. You can test the software locally without an AWS account.

**Local integration evidence, not production certification.** The tests use real Hydra services, PostgreSQL, NixOS VMs and K3s. They do not establish hosted AWS behavior or recovery from the permanent loss of any arbitrary machine. Live provisioning and failure drills require separate approval and incur costs.

[Architecture](docs/architecture.md) · [Local testing](docs/testing.md) · [Plan](PLAN.md) · [Progress](WIP.md) · [Hydra maintainer handoff](docs/upstream.md)

## Choose an example

These are the supplied `example.tfvars` for **new** installations. Follow the linked README for your platform.

| Example | Choose this when… | Always running | Build capacity |
| --- | --- | --- | --- |
| [NixOS HA](examples/nixos-ha/README.md) | You want to operate PostgreSQL yourself, without Kubernetes. | 12 EC2 machines: three Patroni/etcd members in three zones, three controllers, four evaluator listeners and two workers. | Two workers, configurable to 2–32 at first provisioning. Placement changes; the fleet stays up. |
| [Managed EC2](examples/managed-ec2/README.md) | You want RDS and queue delivery without Kubernetes. | Multi-AZ RDS PostgreSQL 18 and seven controller/evaluator machines. Supply two trusted capacity supervisors separately. | Nine application instances provisioned including two workers. Keep one warm by default. With `warm_workers = 0` both can stop. Disks remain allocated. |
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

Both jobsets can use the same evaluator machines. Each still has its own registration history and four evaluation units on the deployment pin. Sharing listeners does **not** let one jobset borrow the other's unused units. A peer can serve committed reports but cannot resume an arbitrary interrupted computation. See [architecture and failure behavior](docs/architecture.md).

## Before installing or upgrading

- Use a fresh name, infrastructure state, databases, cache, routes and operator directory. Review costs and every replacement in the plan. Keep credentials, plans and backups private and outside the Nix store.
- [Flake inputs](flake.nix) and [lock file](flake.lock) select Hydra `57fd6fd54` for new grouped `registration-v2` histories. Choose routing, journals and worker identities **before** setup. Don't resize a live roster or change layout in place.
- Existing fixed EC2 `demo/hello` uses `d289fb774`, one execution host and `static_fleet = null`. Keep the original variables, endpoints and state. Its commands in the example READMEs are not grouped commands.
- Retiring a grouped v1 installation? Use the [history upgrade procedure](docs/history-upgrade.md) **before activating the new group**. It does not import `demo/hello`. Ordinary worker stop/start is not an upgrade.

## Local checks

Start from the repository root with Nix flakes enabled. `nix develop` provides the development tools. The first command below uses mocked providers, not an AWS deployment. The full Linux check includes substantial VM tests; read the [test guide](docs/testing.md) for hardware, individual targets and separate load drills.

```sh
nix run .#test-terraform
```

Only on a suitable x86_64 Linux builder with KVM and enough memory for the VM suites:

```sh
nix flake check --max-jobs 1
```

## Work on the examples

- [Shared jobset model](modules/hydra/) defines routing, accounting and installation checks. [NixOS roles](modules/nixos/), [EC2 operator](modules/ec2/), [EKS manifests](examples/eks-fleet/manifests.nix) and [OpenTofu modules](modules/terraform/) implement the profiles. [Shell entry points](scripts/) are packaged by [Nix](nix/apps.nix).
- [Fleet tests](tests/fleet/) check request identity, release and artifact recovery. [Candidate controllers](modules/evaluator-surge/) are isolated from the installed services.
