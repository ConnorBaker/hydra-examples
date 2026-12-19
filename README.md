# Hydra examples

Runnable AWS deployment examples for [ConnorBaker’s Hydra denotational-design branch](https://github.com/ConnorBaker/hydra/tree/vibe-coding/denotational-design) (see `flake.nix` and `flake.lock` for the locked Hydra revision).

Each example under `examples/` is a self-contained OpenTofu root composing shared Terraform and NixOS modules under `modules/`. Deployment and verification helpers are exposed as `nix run` apps with pinned dependencies and automatic `shellcheck` verification.

| Example | Frontend and reconciliation | State and journals | Execution and delivery |
| --- | --- | --- | --- |
| [`examples/eks-fleet`](examples/eks-fleet/README.md) | Replicated EKS portfolio gateways (optional internal ALB), coordinators, HiGHS gRPC planners, and leader-elected worker scalers | RDS PostgreSQL 18 Multi-AZ (isolated per-jobset `source`/`ledger`, shared `managed`, and PostgreSQL evaluator journals) | Two PostgreSQL-journal Iets evaluators with automatic in-flight successor routing, stock sandboxed On-Demand and Spot worker Pods with verified input staging, Cluster Autoscaler EC2 scaling, and native worker-side durable S3 custody |
| [`examples/nixos-ha`](examples/nixos-ha/README.md) | Two NixOS frontends behind a private ALB | Self-managed Patroni and etcd across 3 AZs with strict synchronous replication | Single NixOS execution host publishing signed closures to private S3 |
| [`examples/managed-ec2`](examples/managed-ec2/README.md) | Two NixOS frontends behind a private ALB | RDS PostgreSQL 18 Multi-AZ | Single NixOS execution host, with SQS + Lambda delivering trigger requests |

See [Hydra readiness and upstream contracts](docs/hydra-readiness.md) for upstream status, discovered gaps, and live AWS acceptance drills. Live AWS deployment and failover drills remain to be run against a live AWS account.

## Repository layout

- `examples/{eks-fleet,nixos-ha,managed-ec2}/` — self-contained Terraform roots, plan tests, example tfvars, READMEs, and example-specific Nix/Lambda code.
- `modules/terraform/{network,postgres,https-ingress,binary-cache,nixos-ec2}/` — shared OpenTofu modules.
- `modules/nixos/{ec2.nix,patroni.nix,cache-publisher/}` — shared NixOS host and builder-side S3 publisher modules (with Linux VM test).
- `nix/apps.nix` — `nix run` deployment and Terraform test apps (`deploy-eks-fleet`, `deploy-ec2`, `test-terraform`).
- `backend.s3.tf.example` — optional S3 remote state backend template (`encrypt = true`, `use_lockfile = true`).
- `docs/hydra-readiness.md` — cross-cutting upstream Hydra contract tracker.

## Local checks

```sh
nix flake check
nix run .#test-terraform
nix fmt
```

`nix flake check` runs `treefmt`, `tflint`, `statix`, `shellcheck` on all `nix run` apps, the SQS Lambda unit test (`lambda-trigger`), NixOS & EKS fleet config assertions (`ec2-config`, `eks-fleet-config`), the Linux VM test for isolated builder cache publication (`builder-cache`), the PostgreSQL 18 integration test (`eks-fleet-postgres`), and the 5-VM NixOS K3s end-to-end check (`eks-fleet-k3s`) exercising the real `examples/eks-fleet/manifests.nix`, `.#eks-fleet-image`, `.#eks-fleet-worker-image`, least-privilege 4-role PostgreSQL 18 over TLS `verify-full`, NetworkPolicies, real `iets`, signed `staging-cache`, cold 0→1→0 worker bursting on isolated no-daemon builder nodes, Garage S3 publication, and read-only `recover-cache`. `nix run .#test-terraform` initializes, validates, and runs mocked OpenTofu plan tests across all three examples using a shared plugin cache.
