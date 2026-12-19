# NixOS HA (Patroni + etcd + internal ALB)

Self-managed 3-AZ synchronous Patroni + etcd PostgreSQL cluster on NixOS EC2, two NixOS frontends behind an internal HTTPS ALB, and a single NixOS execution host publishing signed output closures directly to a private S3 binary cache.

## Provision and install

```sh
state=.aws-local/nixos-ha
install -d -m 0700 "$state"
cp examples/nixos-ha/example.tfvars "$state/deployment.tfvars"
"${EDITOR:-vi}" "$state/deployment.tfvars"
export TF_VAR_ssh_public_key="$(cat ~/.ssh/id_ed25519.pub)"

# Optional: cp backend.s3.tf.example examples/nixos-ha/backend.tf
tofu -chdir=examples/nixos-ha init
tofu -chdir=examples/nixos-ha plan -var-file="../../$state/deployment.tfvars" -out="../../$state/deployment.tfplan"
tofu -chdir=examples/nixos-ha apply "../../$state/deployment.tfplan"

nix run .#deploy-ec2 -- nixos-ha fetch
nix run .#deploy-ec2 -- nixos-ha credentials

for node in db1 db2 db3 execution front1 front2; do
  nix run .#deploy-ec2 -- nixos-ha install "$node" || exit
done
```

## Smoke test and cache verification

Open an SSM tunnel in a second shell:

```sh
hostname="$(tofu -chdir=examples/nixos-ha output -raw hydra_hostname)"
nix run .#deploy-ec2 -- nixos-ha tunnel front1 8443 "$hostname" 443
```

Then submit a trigger, verify exact replay, and verify the signed S3 output:

```sh
hostname="$(tofu -chdir=examples/nixos-ha output -raw hydra_hostname)"
jobset="https://$hostname/api/v1/jobsets/demo/hello"
intent='{"triggerId":"http-canary-1","force":false}'
curl -fsS --connect-to "$hostname:443:127.0.0.1:8443" --json "$intent" "$jobset/trigger" | jq .
curl -fsS --connect-to "$hostname:443:127.0.0.1:8443" --json "$intent" "$jobset/trigger" | jq .
curl -fsS --connect-to "$hostname:443:127.0.0.1:8443" "$jobset" | jq '.jobset.latest'

nix run .#deploy-ec2 -- nixos-ha cache-verify /nix/store/REPLACE-WITH-REPORTED-OUTPUT

# Or run the automated trigger + replay + wait + S3 verification smoke check:
nix run .#deploy-ec2 -- nixos-ha smoke --port 8443
```

## Teardown

Empty the S3 bucket (including object versions and delete markers) and archive/delete retained EC2 root volumes explicitly after `tofu -chdir=examples/nixos-ha destroy -var-file="../../$state/deployment.tfvars"`.
