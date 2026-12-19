# Managed EC2 (RDS Multi-AZ + internal ALB + SQS/Lambda triggers)

Multi-AZ RDS PostgreSQL 18, two NixOS frontends behind an internal HTTPS ALB, an SQS queue + DLQ + Python 3.13 Lambda delivering trigger intents with `ReportBatchItemFailures`, and a single NixOS execution host publishing signed closures to a private S3 binary cache.

## Provision and install

```sh
state=.aws-local/managed-ec2
install -d -m 0700 "$state"
cp examples/managed-ec2/example.tfvars "$state/deployment.tfvars"
"${EDITOR:-vi}" "$state/deployment.tfvars"
export TF_VAR_ssh_public_key="$(cat ~/.ssh/id_ed25519.pub)"

# Optional: cp backend.s3.tf.example examples/managed-ec2/backend.tf
tofu -chdir=examples/managed-ec2 init
tofu -chdir=examples/managed-ec2 plan -var-file="../../$state/deployment.tfvars" -out="../../$state/deployment.tfplan"
tofu -chdir=examples/managed-ec2 apply "../../$state/deployment.tfplan"

nix run .#deploy-ec2 -- managed-ec2 fetch
nix run .#deploy-ec2 -- managed-ec2 credentials
```

Open an RDS tunnel in a second shell and bootstrap the `hydra` database:

```sh
writer="$(jq -r .writer "$state/deployment.json")"
nix run .#deploy-ec2 -- managed-ec2 tunnel execution 15432 "$writer" 5432
```

In the original shell:

```sh
nix run .#deploy-ec2 -- managed-ec2 rds-bootstrap
for node in execution front1 front2; do
  nix run .#deploy-ec2 -- managed-ec2 install "$node" || exit
done
```

## Smoke test (HTTP + SQS)

Open an ALB tunnel in a second shell (`nix run .#deploy-ec2 -- managed-ec2 tunnel front1 8443 "$hostname" 443`), then test both direct HTTP and SQS delivery:

```sh
hostname="$(tofu -chdir=examples/managed-ec2 output -raw hydra_hostname)"
export AWS_REGION="$(jq -r .region "$state/deployment.json")"
aws sqs send-message \
  --queue-url "$(tofu -chdir=examples/managed-ec2 output -raw trigger_queue_url)" \
  --message-body '{"triggerId":"queue-canary-1","force":false}'
curl -fsS --connect-to "$hostname:443:127.0.0.1:8443" "https://$hostname/api/v1/jobsets/demo/hello" | jq '.jobset.latest'

nix run .#deploy-ec2 -- managed-ec2 cache-verify /nix/store/REPLACE-WITH-REPORTED-OUTPUT

# Or run the automated trigger + replay + wait + S3 verification smoke check:
nix run .#deploy-ec2 -- managed-ec2 smoke --port 8443
```

## Teardown

Empty the S3 cache bucket (including versions and delete markers) and archive/delete the RDS final snapshot and retained execution root volume after `tofu -chdir=examples/managed-ec2 destroy -var-file="../../$state/deployment.tfvars"`.
