# EKS fleet with HiGHS, elastic builders, and an S3 binary cache

This is the all-in-Kubernetes example. Terraform creates an EKS cluster, ECR repository, private S3 binary cache, and managed node groups. One group per availability zone runs the coordinator and evaluator Pods. Dedicated tainted groups back the baseline and burst builder Deployments. All Hydra processes run in Pods. The Amazon Linux nodes provide a local Nix daemon with sandboxing, no delegated builders, and one build slot per daemon.

| Part | Deployment and ownership |
| --- | --- |
| Gateway, registration, placement and dispatch | One EKS coordinator StatefulSet with an encrypted single-Pod EBS claim. The admission loop asks a colocated HiGHS server for placement. The named ledger owns capacity and dispatch. |
| Evaluation | Two Iets evaluators in different AZs. Each StatefulSet has one journal on its own encrypted EBS claim, its own authority, and one evaluation slot. Each jobset can use either journal for a fresh run. An admitted invocation stays with its original journal. |
| Builds | One baseline Pod and one cold Pod. A held grant can wake the cold worker through Hydra's scaler. The scaler binds launches to the Ready Pod UID and protects the charge until settlement. |
| EC2 capacity | Kubernetes Cluster Autoscaler brings the burst node group from zero to one when its Pod is unschedulable. The worker Pod opts out of Autoscaler eviction. After Hydra drains and removes it, Cluster Autoscaler can remove the node. |
| Build artifacts | The worker publishes the output closure to a private, versioned S3 bucket before returning build success. Nix signs the cache metadata with the configured key and uses EKS Pod Identity for short-lived AWS credentials. |

This profile uses the pinned branch's named SQLite queue and Kubernetes warm-pool adapter. It schedules independent evaluations concurrently. The branch's static sharding within one evaluation uses a separate gateway path. The known smoke-test derivations are pre-instantiated on each eligible node and use inputs from `cache.nixos.org`. The S3 cache is the durable output cache and can serve authorized Nix clients. Arbitrary submitted sources need a separate, authenticated build-input staging policy. [Upstream warm-pool contracts and K3s tests](https://github.com/ConnorBaker/hydra/blob/682e5c068e424553db5899af3f57bc8cde0d9a57/deploy/helm/hydra/README.md#scale-reusable-realization-workers), [Nix S3 cache](https://nix.dev/manual/nix/2.35/store/types/s3-binary-cache-store.html), [Amazon EKS Cluster Autoscaler](https://docs.aws.amazon.com/eks/latest/best-practices/cas.html)

## Provision and install

Use the repository dev shell, authorized AWS credentials and an x86-64 Linux Nix builder. The example takes an EKS-admin IAM principal and a limited CIDR for the operator's API access in the sample variable file. Use a private client route to EKS if you leave the CIDRs empty. Edit the inputs before applying. Give each cluster a distinct name if sharing an AWS account and region.

Run from the repository root.

```sh
nix develop
fleet=.aws-local/eks-fleet
install -d -m 0700 "$fleet"
cp aws/profiles/eks-fleet.tfvars "$fleet/deployment.tfvars"
"${EDITOR:-vi}" "$fleet/deployment.tfvars"

tofu -chdir=aws init
tofu -chdir=aws workspace select -or-create eks-fleet
tofu -chdir=aws plan -var-file="../$fleet/deployment.tfvars" -out="../$fleet/deployment.tfplan"
tofu -chdir=aws apply "../$fleet/deployment.tfplan"
tofu -chdir=aws output -json eks_fleet > "$fleet/aws.json"

export AWS_REGION="$(jq -er .region "$fleet/aws.json")"
cluster="$(jq -er .cluster "$fleet/aws.json")"
repo="$(jq -er .repository "$fleet/aws.json")"
tag="fleet-$(git rev-parse --short HEAD)-1"
aws eks update-kubeconfig --name "$cluster" --alias "$cluster"

image="$(nix build --no-link --print-out-paths .#eks-fleet-image)"
aws ecr get-login-password | skopeo login --username AWS --password-stdin "${repo%%/*}"
skopeo copy --digestfile "$fleet/image.digest" "docker-archive:$image" "docker://$repo:$tag"

(umask 077; set -o noclobber; nix key generate-secret --key-name "$cluster-1" > "$fleet/signing-key")
nix key convert-secret-to-public < "$fleet/signing-key" > "$fleet/signing-key.pub"
aws/eks-fleet/deploy.py --context "$cluster" install \
  --image "$repo@$(cat "$fleet/image.digest")" --signing-key "$fleet/signing-key"
```

The installer verifies the API endpoint against Terraform, installs a checksum-pinned Cluster Autoscaler chart, provisions two evaluator journals, creates the named queue and records its history and scope, and binds the scaler to the actual Deployment UIDs. It creates worker Deployments once so the Hydra scaler retains exclusive control of their replica counts and launch-gate annotations. Repeat with the same image digest and signing key after an interrupted install. A changed digest, evaluator binding, key, or Deployment UID requires a controlled migration. Store the signing key securely. The application receives it as an immutable Kubernetes Secret. [EKS Pod Identity](https://docs.aws.amazon.com/eks/latest/userguide/pod-id-how-it-works.html)

## Observe a burst

Run on a fresh installation. The operator needs read access to the S3 cache to verify signatures. The smoke test waits for both the burst Pod and EC2 node to start at zero, submits two independent builds and waits for the burst node to appear. It reads both outputs back from S3, checks the signatures and exact trigger replay, and watches the burst Pod and node drain back to zero. Fresh EC2 capacity can take several minutes.

```sh
aws/eks-fleet/deploy.py --context "$cluster" smoke --signing-key "$fleet/signing-key"
```

Inspect the scheduler and scaler with the workload running.

```sh
kubectl --context "$cluster" -n hydra-fleet get pods,deployments
kubectl --context "$cluster" get nodes -L hydra.io/builder
kubectl --context "$cluster" -n hydra-fleet logs queue-0
kubectl --context "$cluster" -n hydra-fleet exec queue-0 -- \
  hydra-scheduler warm-pool /etc/hydra-pool/pool.json --inspect
kubectl --context "$cluster" -n hydra-fleet port-forward service/queue 8080:8080
```

The API is private and uses port-forwarding for operator access. Its NetworkPolicies admit build and journal RPCs only between selected Pods. Keep the namespace under trusted control. The builder Pods intentionally access a root-owned daemon and its store on dedicated nodes. They run the fixed, trusted sources shipped in the image. For a shared HTTPS endpoint, connect an internal ALB to the API Service and scope trusted submitters explicitly. [AWS Load Balancer Controller](https://docs.aws.amazon.com/eks/latest/userguide/aws-load-balancer-controller.html)

An IAM-authorized reader can copy a verified output into its own Nix store. Set the trusted key from the signing key's public half. The reader does not need EKS or access to the signing key.

```sh
bucket="$(jq -er .cache_bucket "$fleet/aws.json")"
nix copy --from "s3://$bucket?region=$AWS_REGION" \
  --option trusted-public-keys "$(cat "$fleet/signing-key.pub")" "$output_path"
```

## Managed AWS components and remaining state

- **EKS, ECR and EBS CSI** handle the Kubernetes control plane, container distribution, encrypted volume lifecycle and single-Pod attachment. SQLite still holds the named queue and each evaluator journal. AWS Backup selects the three tagged state volumes for daily snapshots with 14-day retention. Rehearse restoring the original identities and confirm the required recovery point. An EBS volume is tied to its AZ. Force deletion during a partition requires independent fencing before a replacement can serve. [EBS CSI driver](https://docs.aws.amazon.com/eks/latest/userguide/ebs-csi.html), [Kubernetes volume access modes](https://kubernetes.io/docs/concepts/storage/persistent-volumes/#access-modes)
- **S3** holds the Nix cache. The cache app role can get and put objects and cannot delete them. The bucket blocks public access, requires TLS and retains versions. This example wraps the pinned Nix build command to sign and copy its outputs before returning success. A Hydra publication adapter with a durable receipt would put that sequencing behind a stable interface. The branch's Tribuchet-inspired chunk transport remains a separate adapter.
- **RDS PostgreSQL** can replace the shared authority when the warm-pool scaler, gateway, admission loop and launch gate share a PostgreSQL implementation. The existing fixed and managed-warm profiles exercise PostgreSQL pieces, while the branch currently binds this named warm-pool command to SQLite. Swapping the SQLite file for a network mount would leave the coupling and its recovery obligations in place.
- **SQS and Lambda** can deliver triggers through an internal ALB, as the EC2 `managed` profile demonstrates. Hydra retains registration, placement, launch and accounting. **AWS Batch** is another possible realization backend once an adapter persists the Hydra grant-to-job binding and can independently confirm that a canceled or replaced attempt has stopped.
- **Secrets Manager and CloudWatch** can take over distribution of the cache signing key and collection of workload logs, respectively. The example uses an immutable Kubernetes Secret and container logs, so the operators can run the example without adding those integrations.

The [upstream PostgreSQL warm-pool candidate](https://github.com/ConnorBaker/hydra/commit/b808b76323adc8d1fff6d7e8bb61a3fab3f885ce) extracts a storage interface for the scaler and adds a PostgreSQL implementation with an external HiGHS endpoint. Its gateway routes separate jobsets to independent ledgers. The EKS fleet here keeps the existing pinned queue while the PostgreSQL path gets failover evidence and a Pod-native managed worker deployment.

This is a deployment example and acceptance drill. The pinned SQLite edition has a single coordinator and single writer per journal. During a sudden loss of a worker, the branch can deliberately keep its last charge held when execution cannot be excluded. Before serving production traffic, exercise controller and evaluator restart, restore from snapshots, worker loss during a charged build, and upgrade after a drain. Coordinate managed node-group upgrades with Hydra's drain so they do not interrupt a charged worker. The EKS and S3 failure drills require an AWS account and are separate from local image and VM checks.

The pinned `kubernetes-warm-pool` VM passed wake, contraction, replacement fencing, and retained-charge checks. The larger `kubernetes-warm-jobset` run reached the replacement Pod and observed its direct Start rejection. The continuous consumer then retried with unconfirmed worker commands during the recovery check. Treat that path as an open liveness issue even though the direct stale-Start check passed.

### Teardown

Stop submissions and drain both workers before tearing down the cluster. Archive or explicitly remove the EBS volumes retained by the StorageClass and the recovery points in the backup vault. Empty ECR and all S3 object versions and delete markers before Terraform destroys those resources. The S3 bucket and EBS data remain under your control until deliberately removed.
