# Hydra examples

Runnable examples for [ConnorBaker’s Hydra denotational-design branch](https://github.com/ConnorBaker/hydra/tree/vibe-coding/denotational-design). The flake uses flake-parts and follows the Hydra input’s Nixpkgs and treefmt versions. The lock file pins the branch revision used by these examples.

The AWS examples include three fixed `demo/hello` profiles and an elastic Kubernetes fleet.

| Profile | Frontend and reconciliation | Queue and registration state | Execution and delivery |
| --- | --- | --- | --- |
| [`nixos-ha`](aws/README.md#nixos-ha) | Two NixOS frontends behind a private ALB | Patroni and etcd on three NixOS EC2 instances, with strict synchronous replication | NixOS evaluator and managed realization worker |
| [`eks`](aws/README.md#eks) | Two gateway Pods across two EKS availability zones | RDS PostgreSQL Multi-AZ | NixOS evaluator and managed realization worker |
| [`managed`](aws/README.md#managed) | Two NixOS frontends behind a private ALB | RDS PostgreSQL Multi-AZ | NixOS execution, with SQS and Lambda delivering trigger requests |
| [`eks-fleet`](aws/eks-fleet/README.md) | EKS coordinator, replicated HiGHS gRPC planners, and Hydra's worker scaler | A single-writer SQLite queue on encrypted EBS | Two Iets evaluators, On-Demand and Spot builders, EC2 node autoscaling, and a signed S3 binary cache |

Start with the [AWS deployment guide](aws/README.md). The three fixed profiles each keep one evaluator journal and one realization store on a single execution host. Their gateway and PostgreSQL tiers are redundant. `eks-fleet` distributes evaluation and builds across nodes, while a single coordinator and its EBS-backed SQLite state remain the point of failure for admission and dispatch. All four profiles are deployment examples with gaps for end-to-end high availability. Live AWS deployment and failure drills are unverified.

All four profiles publish signed output closures to private S3 caches directly from their builders. See [Hydra work blocking production AWS examples](aws/hydra-readiness.md) for the upstream contracts, their status, and the acceptance cases.

## Local checks

```sh
nix flake check
nix fmt
nix develop
tofu -chdir=aws init -backend=false -input=false
tofu -chdir=aws validate
tofu -chdir=aws test
python3 -m unittest discover -s aws/lambda
python3 -m unittest discover -s aws/eks-fleet
```

Flake checks run treefmt, TFLint, Statix, a Linux VM test for publication from the network-isolated managed build, and a PostgreSQL 17 cold-grouped burst check (`eks-fleet-postgres`) using HiGHS over DNS and the elected scaler. Terraform's plan tests mock AWS and cover all four profiles. The Lambda test checks partial failures, durable receipts and replaying unchanged intent. The fleet tests check the queue and scaler bindings. Upstream references include the [EC2 profile and local recovery check](https://github.com/ConnorBaker/hydra/tree/c8d8afae92d59292f7fd71cfed67b17dd9948e46/examples/managed-cloud), the [Patroni VM fixtures](https://github.com/ConnorBaker/hydra/tree/c8d8afae92d59292f7fd71cfed67b17dd9948e46/examples/nixos-ha/automatic), and the [Kubernetes Helm guide and linked VM tests](https://github.com/ConnorBaker/hydra/tree/c8d8afae92d59292f7fd71cfed67b17dd9948e46/deploy/helm/hydra).
