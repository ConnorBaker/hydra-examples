# EKS fleet with HiGHS, elastic builders, and an S3 binary cache

This is the all-in-Kubernetes example. Terraform creates an EKS cluster, ECR repository, private S3 binary cache, and managed node groups. One service node group per availability zone runs the coordinator, planners, and evaluators. Dedicated tainted groups back the On-Demand and Spot builder Deployments. All Hydra processes run in Pods. The Amazon Linux nodes provide a local Nix daemon with sandboxing, no delegated builders, and one build slot per daemon.

| Part | Deployment and ownership |
| --- | --- |
| Gateway, registration and dispatch | One EKS coordinator StatefulSet with an encrypted single-Pod EBS claim. The registration database records trigger and materialization history. The named ledger holds grants, launches, and worker gates. |
| Placement | Two stateless HiGHS replicas behind a private gRPC Service, with preference for separate AZs. The coordinator submits placement problems and commits the selected grants in the named ledger. |
| Evaluation | Two Iets evaluators in different AZs. Each StatefulSet has one journal on its own encrypted EBS claim, its own authority, and one evaluation slot. Each jobset can use either journal for a fresh run. An admitted invocation stays with its original journal. |
| Builds | One On-Demand and one Spot worker slot. A held grant can wake either cold worker. The scaler binds launches to the Ready Pod UID and protects the charge until settlement. |
| EC2 capacity | Each elastic builder group scales between zero and one node. The Spot group can allocate from either AZ using interchangeable x86-64 instance types. Cluster Autoscaler launches a node for an unschedulable builder Pod and removes idle capacity after Hydra drains and removes that Pod. |
| Build artifacts | The worker publishes the output closure to a private, versioned S3 bucket before returning build success. Nix signs the cache metadata with the configured key and uses EKS Pod Identity for short-lived AWS credentials. |

This profile uses the pinned branch's named SQLite queue and Kubernetes warm-pool adapter. It schedules independent evaluations concurrently. The branch's static sharding within one evaluation uses a separate gateway path. The known smoke-test derivations are pre-instantiated on each eligible node and use inputs from `cache.nixos.org`. The S3 cache is the durable output cache and can serve authorized Nix clients. Arbitrary submitted sources need a separate, authenticated build-input staging policy. [Upstream warm-pool contracts and K3s tests](https://github.com/ConnorBaker/hydra/blob/0bfb997b5e4d67ebce7240e43922493355505327/deploy/helm/hydra/README.md#scale-reusable-realization-workers), [Nix S3 cache](https://nix.dev/manual/nix/2.35/store/types/s3-binary-cache-store.html), [Amazon EKS Cluster Autoscaler](https://docs.aws.amazon.com/eks/latest/best-practices/cas.html)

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

The installer verifies the API endpoint against Terraform, installs a checksum-pinned Cluster Autoscaler chart, waits for the HiGHS Deployment, provisions two evaluator journals, creates the named queue and records its history and scope, and binds the scaler to the actual Deployment UIDs. It creates worker Deployments once so the Hydra scaler retains exclusive control of their replica counts and launch-gate annotations. Repeat with the same image digest and signing key after an interrupted install. A changed digest, evaluator binding, key, or Deployment UID requires a controlled migration. Moving an existing installation from the embedded planner to the HiGHS Service changes its pinned queue configuration and also requires a controlled migration. Store the signing key securely. The application receives it as an immutable Kubernetes Secret. [EKS Pod Identity](https://docs.aws.amazon.com/eks/latest/userguide/pod-id-how-it-works.html)

## Choose idle capacity

The sample variable file sets `fleet_keep_on_demand_warm = false` so both builder Pods and both builder node groups can reach zero. Set it to `true` to avoid a cold start for the first On-Demand build. The two service nodes stay up for the coordinator, Iets evaluators, and Kubernetes services. With both builders cold, the EC2 floor is two and the steady-state ceiling is four. Each group has one registered build slot. The EKS control plane, VPC and NAT gateways, coordinator and evaluator claims, ECR image, and S3 cache remain provisioned.

Spot is the burst default. You can set `fleet_burst_capacity_type = "ON_DEMAND"` when testing in an account with limited Spot capacity. Before applying to an existing deployment, let the burst worker finish charged work and confirm both the burst Pod and its node are at zero. The changed capacity type and subnets replace that managed node group. Terraform review should show that replacement. A switch between warm and cold On-Demand changes Hydra's activation policy. Use a fresh example deployment for that switch, or migrate the protected queue and deployment bindings after a drain.

The Pod's Cluster Autoscaler eviction setting covers normal scale-in. EKS Spot rebalancing and interruption can still terminate a worker. The coordinator can keep an uncertain charge held. A grant waiting for unavailable Spot capacity also remains assigned to the burst worker. Automatic replanning in those cases is still an open acceptance case. Completed signed cache outputs stay in S3. [EKS Spot interruption and rebalancing](https://docs.aws.amazon.com/eks/latest/userguide/managed-node-groups.html), [Cluster Autoscaler instance shapes](https://docs.aws.amazon.com/eks/latest/best-practices/cas.html), [Hydra readiness tracker](../hydra-readiness.md)

## Observe a burst

Run on a fresh installation. The operator needs read access to the S3 cache to verify signatures. The smoke test starts with the configured elastic Pods and nodes at zero and submits two independent builds. It checks the capacity type of the new nodes, reads both outputs from S3, verifies signatures and exact trigger replay, and watches the elastic Pods and nodes drain back to zero. Fresh EC2 capacity can take several minutes.

```sh
aws/eks-fleet/deploy.py --context "$cluster" smoke --signing-key "$fleet/signing-key"
```

Inspect the scheduler and scaler with the workload running.

```sh
kubectl --context "$cluster" -n hydra-fleet get pods,deployments
kubectl --context "$cluster" get nodes -L hydra.io/builder
kubectl --context "$cluster" -n hydra-fleet get endpointslices -l kubernetes.io/service-name=highs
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
- **S3** holds the Nix cache. The cache app role can get and put objects and cannot delete them. The bucket blocks public access, requires TLS and retains versions. Each builder uses the shared example adapter to sign and copy its local output closure and verify the cache signature before returning success. The Hydra publication receipt and verified input staging are tracked in the [Hydra readiness tracker](../hydra-readiness.md).
- **RDS PostgreSQL** can replace the shared authority when the warm-pool scaler, gateway, admission loop and launch gate share a PostgreSQL implementation. The existing fixed and managed-warm profiles exercise PostgreSQL pieces, while the branch currently binds this named warm-pool command to SQLite. Swapping the SQLite file for a network mount would leave the coupling and its recovery obligations in place.
- **SQS and Lambda** can deliver triggers through an internal ALB, as the EC2 `managed` profile demonstrates. Hydra retains registration, placement, launch and accounting. **AWS Batch** is another possible realization backend once an adapter persists the Hydra grant-to-job binding and can independently confirm that a canceled or replaced attempt has stopped.
- **Secrets Manager and CloudWatch** can take over distribution of the cache signing key and collection of workload logs, respectively. The example uses an immutable Kubernetes Secret and container logs, so the operators can run the example without adding those integrations.

The upstream PostgreSQL warm-pool review adds a storage interface for the scaler, a PostgreSQL implementation, and an external HiGHS endpoint. Its K3s test exercised writer promotion with route-only Pods. This fleet still uses the pinned SQLite queue for its real builder Pods. The [Hydra readiness tracker](../hydra-readiness.md) covers automatic coordinator failover and the remaining work for PostgreSQL-backed builders.

This is a deployment example and acceptance drill. The pinned SQLite edition has a single coordinator and single writer per journal. During a sudden loss of a worker, the branch can deliberately keep its last charge held when execution cannot be excluded. Before serving production traffic, exercise controller and evaluator restart, restore from snapshots, worker loss during a charged build, and upgrade after a drain. Coordinate managed node-group upgrades with Hydra's drain so they do not interrupt a charged worker. The EKS and S3 failure drills require an AWS account and are separate from local image and VM checks.

The pinned `kubernetes-warm-pool` VM passed wake, contraction, replacement fencing, and retained-charge checks. The `kubernetes-warm-pool-all-cold` test is now on the design branch. Its tested derivation started with both builder Deployments at zero, admitted two builds, ran them on separate workers, settled both charges, and returned both Deployments to zero. The larger `kubernetes-warm-jobset` run rejected Start on an unadmitted replacement Pod and then stalled with unconfirmed worker commands in the recovery check. AWS node scaling and Spot interruption still need live drills. [All-cold Hydra test](https://github.com/ConnorBaker/hydra/pull/1), [Integrated test evidence](https://github.com/ConnorBaker/hydra/commit/1ca5ba54c)

### Teardown

Stop submissions and drain both workers before tearing down the cluster. Archive or explicitly remove the EBS volumes retained by the StorageClass and the recovery points in the backup vault. Empty ECR and all S3 object versions and delete markers before Terraform destroys those resources. The S3 bucket and EBS data remain under your control until deliberately removed.
