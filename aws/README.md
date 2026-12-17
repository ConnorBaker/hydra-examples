# Hydra on AWS

For HiGHS, multiple evaluators and builders, EC2 autoscaling, and an S3 binary cache, use the [EKS fleet example](eks-fleet/README.md).

All three profiles serve the branch’s private jobset API with the same pinned greeting workload. The NixOS roles come from Hydra’s [managed-cloud example](https://github.com/ConnorBaker/hydra/tree/682e5c068e424553db5899af3f57bc8cde0d9a57/examples/managed-cloud). The Kubernetes profile packages the same gateway and reconciler in a container and keeps build execution on NixOS, following the upstream division between gateways and host-managed workers.

These three profiles have a fixed execution address. Their evaluator journal, managed worker execution files, and live Nix store reside on that host. PostgreSQL holds the registration and reservation state. The `eks` and `managed` profiles already use RDS Multi-AZ for PostgreSQL. `nixos-ha` keeps the database on NixOS with Patroni to exercise its self-managed topology. Cloud-managed EC2 Auto Scaling can create and terminate instances. Hydra still needs an adapter that registers each new execution identity, wakes a host on a grant, and retires an old worker's charge only after establishing that its attempt stopped. See the [Hydra readiness tracker](hydra-readiness.md).

## Provision AWS

Use AWS credentials in a sandbox account and an SSH key loaded into your agent. The flake’s dev shell provides OpenTofu, AWS CLI, the Session Manager plugin, PostgreSQL tools, and the Kubernetes and image tools. Build NixOS closures and the container on x86-64 Linux or with an x86-64 Linux Nix builder. Each stack incurs charges for EC2 and per-zone NAT gateways. RDS, EKS and the ALB add charges where selected.

Set a profile and copy its variables to the ignored local directory. Edit the sample account, hostname, and certificate or EKS access settings before planning. The EC2 profiles need an issued ACM certificate in the stack’s region covering `hydra_hostname` and trusted by the clients and Lambda. Terraform creates a private Route 53 zone for that hostname. The EKS profile accepts your IAM user or role ARN and, optionally, specific CIDRs for the public Kubernetes API. With an empty list, run kubectl from a network that can reach the private API. [EKS API endpoint access](https://docs.aws.amazon.com/eks/latest/userguide/cluster-endpoint.html)

```sh
nix develop
export HYDRA_PROFILE=nixos-ha  # or eks or managed
local_dir=".aws-local/$HYDRA_PROFILE"
install -d -m 0700 "$local_dir"
cp "aws/profiles/$HYDRA_PROFILE.tfvars" "$local_dir/deployment.tfvars"
"${EDITOR:-vi}" "$local_dir/deployment.tfvars"
export TF_VAR_ssh_public_key="$(cat ~/.ssh/id_ed25519.pub)"

tofu -chdir=aws init
tofu -chdir=aws workspace select -or-create "$HYDRA_PROFILE"
tofu -chdir=aws plan -var-file="../$local_dir/deployment.tfvars" -out="../$local_dir/deployment.tfplan"
tofu -chdir=aws apply "../$local_dir/deployment.tfplan"
aws/deploy fetch
aws/deploy credentials
```

Keep one state or workspace per profile. The examples use local state; configure a shared backend before team use. The EC2 data source selects an official NixOS 26.11 x86-64 EBS AMI. Set `nixos_ami_id` to pin one for a fresh stack or to use a compatible baked legacy-BIOS ext4 AMI with SSH, IMDSv2 and the SSM agent. Existing EC2 instances keep their launch AMI across Terraform runs. [Official NixOS AMIs](https://nixos.github.io/amis/)

The root composes separate VPC, HTTPS ingress, RDS, and binary cache modules. Existing deployments can use their original workspace. Run `tofu init` before planning so the moved resource addresses are recognized. For shared state, copy `aws/backend.s3.tf.example` to `aws/backend.local.tf` and run `tofu -chdir=aws init -backend-config="bucket=$STATE_BUCKET" -backend-config="region=$STATE_REGION"` against a separately bootstrapped, private and versioned bucket. The template enables encryption and S3 state locking. Back up existing state before running `init -migrate-state` to move it. Keep deployment state out of the build cache bucket. [OpenTofu S3 state backend](https://opentofu.org/docs/language/settings/backends/s3/)

Instances have private IPs and use SSH over SSM. The operator needs permission to start `AWS-StartSSHSession` sessions against these instances. Before accepting a first SSH host key, compare the fingerprint against the instance console output. Instance IDs are in `$local_dir/deployment.json`. The AMI writes host key fingerprints to the EC2 console. [Starting Session Manager SSH sessions](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-sessions-start.html)

The installer uploads only each node’s credentials and switches to the flake-built system. The app password, local CA key, and private TLS key stay under `.aws-local/` or on the specific hosts that use them. Preserve that directory securely for this deployment. The managed PostgreSQL administrator password lives in Secrets Manager and is fetched for bootstrap only. Drain the execution host before updating an existing running deployment so the old worker can finish its in-flight builds.

## Signed binary cache

`aws/deploy credentials` generates the cache key once and keeps it in `.aws-local/$HYDRA_PROFILE/cache-signing-key`. Back up that key securely. Install uploads it only to the NixOS execution host. Terraform creates a private, versioned, encrypted S3 bucket and grants its writer permissions only to the execution instance role. The isolated build passes its selected paths to a local Unix socket. A service on the same instance signs and copies those paths with their dependencies directly from the builder's Nix store to S3. Hydra receives the original build report after publication and signature verification. [Nix S3 binary cache](https://nix.dev/manual/nix/2.35/store/types/s3-binary-cache-store.html)

After the HTTP smoke run succeeds, verify the reported output from a client that has permission to read the cache:

```sh
output=/nix/store/REPLACE-WITH-THE-REPORTED-OUTPUT
aws/deploy cache-verify "$output"
```

Distribute `cache-signing-key.pub` to trusted Nix clients. Use the bucket from `tofu -chdir=aws output -json deployment` and the stack region in the `s3://` store URI. Cache consumers need only read access.

## nixos-ha

Install all three database hosts, then the execution host and gateways.

```sh
for node in db1 db2 db3; do aws/deploy install "$node" || exit; done
aws/deploy install execution
for node in front1 front2; do aws/deploy install "$node" || exit; done
```

Patroni bootstraps the `hydra` database and its application login once. Each client connects to a loopback HAProxy that selects the Patroni primary via its `/primary` endpoint. PostgreSQL uses SCRAM and the deployment CA. The etcd peer and client listeners and the Patroni health endpoint are restricted by security groups to the relevant hosts. The ALB provides a stable HTTPS name across zones without a VRRP address. Patroni uses the branch’s strict synchronous replication and watchdog configuration. The deployment assumes a trusted private VPC. The upstream LAN VM results cover the branch’s watchdog and promotion checks. EC2 writer fencing and recovery still require a live drill with this deployment.

## managed

First [bootstrap RDS](#bootstrap-rds), then install the hosts.

```sh
aws/deploy install execution
aws/deploy install front1
aws/deploy install front2
```

Run the [HTTP smoke test](#smoke-test). Submit a second, distinct trigger through the queue.

```sh
export AWS_REGION="$(jq -r .region "$local_dir/deployment.json")"
aws sqs send-message \
  --queue-url "$(tofu -chdir=aws output -raw trigger_queue_url)" \
  --message-body '{"triggerId":"queue-canary-1","force":false}'
curl -fsS "${curl_route[@]}" "$base/api/v1/jobsets/demo/hello" | jq '.jobset.latest'
```

The Lambda forwards the original trigger ID and force flag to Hydra. It acknowledges a message after receiving a durable registration receipt, and leaves failures to SQS retry and dead-letter handling. Reuse the same ID and payload after an uncertain result. Look for failures in the Lambda log group and `trigger_dlq_url`. SQS carries trigger requests. Hydra’s PostgreSQL ledger remains the authority for registration, admission and realization. [AWS Lambda with SQS](https://docs.aws.amazon.com/lambda/latest/dg/with-sqs.html)

## eks

First [bootstrap RDS](#bootstrap-rds), then install the execution host. Build the pinned gateway image and push it to the stack’s ECR repository. Pick an unused image tag for each new build. Use the resulting digest in the manifest.

```sh
aws/deploy install execution
export AWS_REGION="$(jq -r .region "$local_dir/deployment.json")"
cluster="$(tofu -chdir=aws output -raw eks_cluster)"
repo="$(tofu -chdir=aws output -raw ecr_repository)"
tag="hydra-$(git rev-parse --short HEAD)-1"
image="$(aws/deploy image)"
aws ecr get-login-password | skopeo login --username AWS --password-stdin "${repo%%/*}"
skopeo copy --digestfile "$local_dir/image.digest" "docker-archive:$image" "docker://$repo:$tag"
aws eks update-kubeconfig --name "$cluster"
kubectl create namespace hydra --dry-run=client -o yaml | kubectl apply -f -
kubectl -n hydra create secret generic hydra-db \
  --from-file=pgpass="$local_dir/pgpass" --from-file=ca.pem="$local_dir/ca.pem" \
  --dry-run=client -o yaml | kubectl apply -f -
aws/deploy objects "$repo@$(cat "$local_dir/image.digest")" | kubectl apply -f -
kubectl -n hydra rollout status deployment/hydra
kubectl -n hydra get pods -o wide
```

The manifest creates a private ClusterIP Service, two replicas with zone spreading, and a disruption budget. Each Pod has a gateway, a polling reconciler and an nginx proxy for the jobset API. The Pods share PostgreSQL and connect over the VPC to the NixOS evaluator and worker. Use `kubectl -n hydra port-forward service/hydra 8080:8080` for operator access. Restart the Pods after changing database credentials. EKS uses AWS-managed AL2023 nodes for the gateway Pods.

### Bootstrap RDS

From a second shell with the same profile and AWS credentials, keep the following tunnel open.

```sh
export HYDRA_PROFILE=managed  # or eks
writer="$(jq -r .writer ".aws-local/$HYDRA_PROFILE/deployment.json")"
aws/deploy tunnel execution 15432 "$writer" 5432
```

In the original shell, run the following. It connects through the tunnel while verifying the RDS hostname, then creates the dedicated application login and database. The operator needs access to the stack’s RDS administrator secret.

```sh
aws/deploy rds-bootstrap
```

## Smoke test

For EC2 frontends, open the following tunnel in a second shell with the same profile. The ALB security group permits the tunnel from a frontend and, in the managed profile, the trigger Lambda.

```sh
hostname="$(tofu -chdir=aws output -raw hydra_hostname)"
aws/deploy tunnel front1 8443 "$hostname" 443
```

Back in the original shell, select the EC2 or EKS endpoint. For EKS, keep the port-forward running separately.

```sh
if [ "$HYDRA_PROFILE" = eks ]; then
  base=http://127.0.0.1:8080
  curl_route=()
else
  hostname="$(tofu -chdir=aws output -raw hydra_hostname)"
  base="https://$hostname"
  curl_route=(--connect-to "$hostname:443:127.0.0.1:8443")
fi

jobset="$base/api/v1/jobsets/demo/hello"
curl -fsS "${curl_route[@]}" "$base/api/v1/jobsets" | jq .
intent='{"triggerId":"http-canary-1","force":false}'
curl -fsS "${curl_route[@]}" --json "$intent" "$jobset/trigger" | jq .
curl -fsS "${curl_route[@]}" --json "$intent" "$jobset/trigger" | jq .
curl -fsS "${curl_route[@]}" "$jobset" | jq '.jobset.latest'
```

The two submissions should return the same `runId`, and the second should set `replayed`. Poll the jobset until its latest run succeeds. For a disposable failover drill, remove one gateway from service and rerun the original submission through the stable endpoint. Use a tunnel through the remaining EC2 frontend, or renew Kubernetes port-forward if its selected Pod disappears. For RDS, use the documented failover reboot, wait for the completion event, then check exact replay and a fresh ID through the same endpoint. For Patroni, stop the database leader instance in a disposable environment, observe promotion and verify replay, a fresh build, and the old member rejoining read-only. [RDS Multi-AZ failover](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Concepts.MultiAZ.Failover.html)

## State and teardown

A reboot preserves the execution host’s EBS root with its SQLite evaluator journal, managed execution directory and Nix store. A replacement must recover the original state and exclude the former host before bringing that identity back online. Take coordinated backups for anything you want to keep. The fixed greeting bundle supplies the same known derivation and dependencies to evaluator and worker. Arbitrary remote workloads, execution host failover and end-to-end recovery after journal loss are outside these profiles. The [Hydra readiness tracker](hydra-readiness.md) lists the remaining contracts.

Destroy only the intended profile’s workspace and use its variable file. The example retains the execution and Patroni root volumes on instance termination and requests an RDS final snapshot. Delete or archive those resources explicitly after teardown. Archive or empty the cache bucket, including S3 object versions and delete markers, before destroying the stack. Empty the ECR repository first for `eks`. RDS snapshot identifiers must be unique if you recreate and destroy a stack with the same name.

```sh
tofu -chdir=aws workspace select "$HYDRA_PROFILE"
tofu -chdir=aws destroy -var-file="../$local_dir/deployment.tfvars"
```
