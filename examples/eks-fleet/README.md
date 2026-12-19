# EKS fleet with RDS PostgreSQL 18, HiGHS, elastic builders, and durable S3 custody

High-availability Kubernetes deployment with zero EBS PVCs. OpenTofu creates an EKS cluster, Multi-AZ RDS PostgreSQL 18 instance, ECR repository, private versioned S3 binary cache, EKS Pod Identity associations (Cluster Autoscaler, AWS Load Balancer Controller, S3 cache writer, and read-only S3 cache reader), and separate service vs builder node groups across two availability zones.

| Part | Deployment and ownership |
| --- | --- |
| State and journals | RDS PostgreSQL 18 Multi-AZ (`sslmode=verify-full` with AWS RDS CA bundle) hosting 7 databases isolated across 4 least-privilege roles (`hydra_control`, `hydra_worker` for `managed`-only privileged workers/scaler, `hydra_eval_a` for `journal_a`, `hydra_eval_b` for `journal_b`; `REVOKE ALL ON DATABASE ... FROM PUBLIC`). Zero EBS PVCs. |
| Gateway and ingress | Two non-root `gateway` Pods spread across AZs (`PodDisruptionBudget`, `/api/v1/ready`, portfolio `managedWarmQueues`). When `hydra_hostname` and `certificate_arn` are set, OpenTofu provisions a private Route 53 hosted zone and `deploy-eks-fleet install` installs the checksum-pinned `aws-load-balancer-controller` Helm chart, creates the internal HTTPS ALB `Ingress`, and upserts the private Route 53 A alias record. |
| Coordination | Two active-active non-root `coordinator` Pods spread across AZs (serializing safely through PostgreSQL; occasional transient contention retries in logs are expected) running `schedule-managed-warm-shared-group` (HiGHS over DNS), `advertise-managed-warm-group` (worker DNS route observation), and per-lane `hydra-evaluation-reconciler-postgres --poll-roster` (`trustDirectSuccess: true`, mutual `auto-select-group`). |
| Placement & scaling | Two non-root HiGHS gRPC replicas behind `highs.hydra-fleet.svc.cluster.local:50080` and two non-root leader-elected `hydra-managed-warm-scaler-postgres` replicas with minimal RBAC. |
| Evaluation | Two PostgreSQL-journal Iets evaluator Deployments (`eval-a` preferring AZ 0, `eval-b` preferring AZ 1 with soft peer anti-affinity so either can reschedule onto the surviving AZ on AZ loss), configured as mutual automatic in-flight successors (`auto-select-group`). |
| Builds & input staging | Stock sandboxed PostgreSQL worker Pods (`.#eks-fleet-worker-image`, `hydra-managed-warm-worker-postgres-pod`) on `worker-a` (On-Demand) and `worker-b` (Spot) with Pod-local Nix stores and ephemeral `emptyDir` `/execution` (no host Nix daemon on builder nodes). Cold workers pull signed derivations via `advertisedDerivationCaches` (`require-sigs = true`) from either the built-in 2-replica `staging-cache` or `--staging-cache-url`. |
| Durable S3 custody | Workers use Hydra's native `publicationCache.privateS3Cache` with `hydra-cache-writer` EKS Pod Identity and an immutable signing-key Secret outside the Nix sandbox. Cold recovery (`recover-cache`) uses the separate read-only `hydra-cache-reader` EKS Pod Identity role. |

## Provision and install

Run from the repository root inside `nix develop` (for `tofu`, `aws`, `skopeo`, and `jq`; the `nix run .#deploy-*` apps bundle their own runtime tools):

```sh
fleet=.aws-local/eks-fleet
install -d -m 0700 "$fleet"
cp examples/eks-fleet/example.tfvars "$fleet/deployment.tfvars"
"${EDITOR:-vi}" "$fleet/deployment.tfvars"

# Optional: cp backend.s3.tf.example examples/eks-fleet/backend.tf
tofu -chdir=examples/eks-fleet init
tofu -chdir=examples/eks-fleet plan -var-file="../../$fleet/deployment.tfvars" -out="../../$fleet/deployment.tfplan"
tofu -chdir=examples/eks-fleet apply "../../$fleet/deployment.tfplan"
tofu -chdir=examples/eks-fleet output -json eks_fleet > "$fleet/aws.json"

export AWS_REGION="$(jq -er .region "$fleet/aws.json")"
cluster="$(jq -er .cluster "$fleet/aws.json")"
repo="$(jq -er .repository "$fleet/aws.json")"
rev="$(git rev-parse --short HEAD)"
aws eks update-kubeconfig --name "$cluster" --alias "$cluster"

control_image="$(nix build --no-link --print-out-paths .#eks-fleet-image)"
worker_image="$(nix build --no-link --print-out-paths .#eks-fleet-worker-image)"
aws ecr get-login-password | skopeo login --username AWS --password-stdin "${repo%%/*}"
skopeo copy --digestfile "$fleet/control.digest" "docker-archive:$control_image" "docker://$repo:fleet-$rev-1"
skopeo copy --digestfile "$fleet/worker.digest" "oci-archive:$worker_image" "docker://$repo:worker-$rev-1"

nix run .#deploy-eks-fleet -- --context "$cluster" rds-bootstrap \
  --image "$repo@$(cat "$fleet/control.digest")"

(umask 077; set -o noclobber; nix --extra-experimental-features nix-command key generate-secret --key-name "$cluster-1" > "$fleet/signing-key")
nix --extra-experimental-features nix-command key convert-secret-to-public < "$fleet/signing-key" > "$fleet/signing-key.pub"

nix run .#deploy-eks-fleet -- --context "$cluster" install \
  --image "$repo@$(cat "$fleet/control.digest")" \
  --worker-image "$repo@$(cat "$fleet/worker.digest")" \
  --signing-key "$fleet/signing-key"
```

Rolling upgrades of control-plane, evaluation, or worker settings re-run `install` safely: `deploy-eks-fleet` verifies `safetyFingerprint` against saved `fleet-receipts.json`, uses content-hashed immutable ConfigMaps for all workloads (including `worker-a` and `worker-b`), and only patches changed worker Pod templates while preserving `spec.replicas` and `metadata.uid`.

## Observe a burst and run live AWS drills

```sh
# Inspect fleet health, worker Pod UIDs (for replan-lost), and /api/v1/ready
nix run .#deploy-eks-fleet -- --context "$cluster" status

# Cold-start burst + fresh-TTL S3 signature verification + exact replay
nix run .#deploy-eks-fleet -- --context "$cluster" smoke --signing-key "$fleet/signing-key"

# 1. Spot capacity unavailable (retire unused grant & replan onto On-Demand claimant 19)
nix run .#deploy-eks-fleet -- --context "$cluster" replan-unused \
  --lane b --trigger-id "<TRIGGER_ID>" --claimant 20 --fallback 19

# 2. Spot interruption / vanished claimed Pod (after confirming Pod UID is gone)
nix run .#deploy-eks-fleet -- --context "$cluster" replan-lost \
  --lane b --trigger-id "<TRIGGER_ID>" --claimant 20 \
  --vanished-pod-uid "<VANISHED_POD_UID>" --fallback 19

# 3. Cold S3 recovery using read-only hydra-cache-reader Pod Identity
nix run .#deploy-eks-fleet -- --context "$cluster" recover-cache \
  --image "$repo@$(cat "$fleet/control.digest")" \
  --lane a --trigger-id "<TRIGGER_ID>" \
  --signing-public-key "$(cat "$fleet/signing-key.pub")"
```

Also rehearse RDS Multi-AZ forced failover (`aws rds reboot-db-instance --db-instance-identifier "$cluster" --force-failover`) and AZ/Pod loss on `gateway`, `coordinator`, `scaler`, and `eval-a`.

## Teardown

Wait for elastic builder Pods and EC2 nodes to return to zero, delete any ALB `Ingress` first, empty ECR and all S3 versions/delete markers, then run `tofu -chdir=examples/eks-fleet destroy -var-file="../../$fleet/deployment.tfvars"` and manage the RDS final snapshot explicitly.
