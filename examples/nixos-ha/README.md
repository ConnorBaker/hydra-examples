# NixOS HA (Patroni + etcd + internal ALB)

Self-managed NixOS without Kubernetes. The [fresh example](example.tfvars) has **twelve EC2 machines**: three Patroni/etcd members, three controllers behind an internal HTTPS ALB, four evaluator listeners and two independent workers. Each worker can publish signed closures to private S3.

**New group:** start with the [EC2 runbook](../../docs/ec2.md#choose-the-layout) using `profile=nixos-ha`. Choose 2–32 always-on workers before provisioning. The roster stays fixed. There is no managed stop/start supervisor in this profile.

1. Verify the three database machines, separate PKI material, Patroni writer and a different synchronous standby. Follow the [writer checks](../../docs/ec2.md#grouped-patroni-routing) before bootstrap. Preserve quorum and plan for retained database volumes.
2. Both jobsets use the [shared primary evaluator pool](../../docs/architecture.md#routing-by-attempt-not-jobset). Replicas span zones. The third controller keeps its gateway active and starts [spare services](../../docs/ec2.md#controller-health) on demand. Neither feature recovers an abandoned producer.
3. Keep `fleet_history` unset until [registration, canary](../../docs/ec2.md#registration-and-canary), settlement and independent signed recovery pass. Review [ingress](../../docs/ec2.md#opening-ingress) before attaching the controllers.

The [writer-loss drills](../../docs/testing.md#writer-loss) validate local promotion and application recovery at specific failure points. They do not certify live AWS failover.

**Fresh deployment path:** [plan and inventory](../../docs/ec2.md#plan-and-inventory) → [verify boot and database access](../../docs/ec2.md#trusted-boot-and-database-access) → [install, register and run both canary builds](../../docs/ec2.md#registration-and-canary) → [verify signed recovery on a cold receiver](../../docs/architecture.md#what-counts-as-recovery) → [drain and retire](../../docs/ec2.md#retiring-a-grouped-deployment). Verify the [Patroni writer route](../../docs/ec2.md#grouped-patroni-routing) before admission.

## Legacy fixed layout only

Use `static_fleet = null` explicitly to retain the one execution host and `demo/hello` on `d289fb774`. Keep the existing variables and state for existing installations. There is no in-place conversion or automatic import into a grouped history.

The following is the original fixed setup, **not** a reinstall. Only run with separate approval, in a fresh dedicated state, from the repository root. Verify backend, workspace, region, account, AMI, DNS and certificate. Stop on any error. Never overwrite existing variables, credentials or installation records. Before using the generated SSM SSH configuration, independently verify the host keys for each instance ID. Protect the original client keys and operator state off-host.

```sh
umask 077
set -eo pipefail
state=.aws-local/nixos-ha
[[ ! -e "$state" && ! -L "$state" ]] || exit 1
install -d -m 0700 "$state"
cp examples/nixos-ha/fixed.tfvars "$state/deployment.tfvars"
"${EDITOR:-vi}" "$state/deployment.tfvars"
export TF_VAR_ssh_public_key="$(cat ~/.ssh/id_ed25519.pub)"

# Optional: cp backend.s3.tf.example examples/nixos-ha/backend.tf
tofu -chdir=examples/nixos-ha init
tofu -chdir=examples/nixos-ha plan -var-file="../../$state/deployment.tfvars" -out="../../$state/deployment.tfplan"
tofu -chdir=examples/nixos-ha show "../../$state/deployment.tfplan"
```

Only after review and authorization of this exact plan:

```sh
tofu -chdir=examples/nixos-ha apply "../../$state/deployment.tfplan" || exit 1

nix run .#deploy-ec2 -- nixos-ha fetch || exit 1
nix run .#deploy-ec2 -- nixos-ha credentials || exit 1

for node in db1 db2 db3 execution front1 front2; do
  nix run .#deploy-ec2 -- nixos-ha install "$node" || exit
done
```

## Legacy smoke test and cache verification

Open an SSM tunnel in a second shell:

```sh
hostname="$(tofu -chdir=examples/nixos-ha output -raw hydra_hostname)"
nix run .#deploy-ec2 -- nixos-ha tunnel front1 8443 "$hostname" 443
```

Then submit a trigger and verify exact replay. Replace the example ID with a unique persisted one before submission:

```sh
hostname="$(tofu -chdir=examples/nixos-ha output -raw hydra_hostname)"
jobset="https://$hostname/api/v1/jobsets/demo/hello"
intent='{"triggerId":"http-canary-1","force":false}'
request() { curl -fsS --connect-to "$hostname:443:127.0.0.1:8443" "$@"; }
id=$(request --json "$intent" "$jobset/trigger" | jq -er 'select(.accepted and .durable) | .runId') || exit 1
epoch=$(request "$jobset/runs" | jq -er --argjson id "$id" '[.runs[] | select(.id==$id)] | select(length==1) | .[0].epoch') || exit 1
request --json "$intent" "$jobset/trigger" | jq -e --argjson id "$id" '.replayed and .runId==$id' || exit 1
# Repeat this exact GET until both the evaluation and the build succeed.
request "$jobset/runs/$epoch/$id" | jq .run
```

Once both stages succeed, check the reported output. The separate `smoke` command submits **new work**; it is not a retry.

```sh
nix run .#deploy-ec2 -- nixos-ha cache-verify /nix/store/REPLACE-WITH-REPORTED-OUTPUT
```

```sh
# Or use a fresh trigger, check the epoch on both sides of replay and verify cache signatures:
nix run .#deploy-ec2 -- nixos-ha smoke --port 8443
```

## Legacy teardown

For an authorized teardown, fence and drain work, stop writers and preserve the history, results and required backups. Empty the S3 cache bucket **including versions and delete markers before** `tofu -chdir=examples/nixos-ha destroy -var-file="../../$state/deployment.tfvars"`. Afterward account for retained database and execution root volumes under the approved retention policy. For a grouped installation use [grouped teardown](../../docs/ec2.md#retiring-a-grouped-deployment) instead.
