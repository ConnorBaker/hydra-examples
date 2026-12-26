# Managed EC2 (RDS Multi-AZ + internal ALB + SQS/Lambda triggers)

The [fresh example](example.tfvars) uses **nine NixOS machines**: three controllers behind an internal HTTPS ALB, four evaluator listeners and two independently powered workers, plus Multi-AZ RDS PostgreSQL 18, S3 and SQS/Lambda. No Kubernetes required.

**New group:** start with the [EC2 runbook](../../docs/ec2.md#choose-the-layout) using `profile=managed-ec2`. Choose 2–32 worker slots before installation. `warm_workers = 1` keeps one worker up when idle; `0` permits scale-to-zero. Stopped workers retain their EBS disks. This is not ASG membership or Spot replacement.

1. Budget for two additional trusted [capacity supervisors](../../docs/ec2.md#managed-capacity) outside those nine application machines. Preserve the full inventory, host pins and independent capacity witnesses.
2. Keep `fleet_history` unset during bootstrap and [canary](../../docs/ec2.md#registration-and-canary). Read the [admission evidence limit](../../docs/ec2.md#termination-evidence) before enabling automatic cycling.
3. After verification, [enable ingress](../../docs/ec2.md#opening-ingress). Grouped messages require a lane and history-qualified ID. Never repoint a legacy queue or pass an old retry to a new group.

The [local capacity drill](../../docs/testing.md#managed-worker-capacity) uses real builds and VM shutdown with simulated EC2 and SSM. It does not verify hosted RDS, ALB or queue behavior.

**Fresh deployment path:** [plan and inventory](../../docs/ec2.md#plan-and-inventory) → [verify boot and database access](../../docs/ec2.md#trusted-boot-and-database-access) → [install, register and run both canary builds](../../docs/ec2.md#registration-and-canary) → [verify signed recovery on a cold receiver](../../docs/architecture.md#what-counts-as-recovery) → [drain and retire](../../docs/ec2.md#retiring-a-grouped-deployment). Check [supervisor election](../../docs/ec2.md#starting-replicas) before opening ingress.

## Legacy fixed layout only

Use `static_fleet = null` explicitly to retain the one execution host and `demo/hello` on `d289fb774`. Keep the existing variables and state for existing installations. There is no in-place conversion or automatic import into a grouped history.

The following is the original fixed setup, **not** a reinstall. Only run with separate approval, in a fresh dedicated state, from the repository root. Verify backend, workspace, region, account, AMI, DNS and certificate. Stop on any error. Never overwrite existing variables, credentials or installation records. Before using the generated SSM SSH configuration, independently verify the host keys for each instance ID. Protect the original client keys and operator state off-host.

```sh
umask 077
set -eo pipefail
state=.aws-local/managed-ec2
[[ ! -e "$state" && ! -L "$state" ]] || exit 1
install -d -m 0700 "$state"
cp examples/managed-ec2/fixed.tfvars "$state/deployment.tfvars"
"${EDITOR:-vi}" "$state/deployment.tfvars"
export TF_VAR_ssh_public_key="$(cat ~/.ssh/id_ed25519.pub)"

# Optional: cp backend.s3.tf.example examples/managed-ec2/backend.tf
tofu -chdir=examples/managed-ec2 init
tofu -chdir=examples/managed-ec2 plan -var-file="../../$state/deployment.tfvars" -out="../../$state/deployment.tfplan"
tofu -chdir=examples/managed-ec2 show "../../$state/deployment.tfplan"
```

Only after review and authorization of this exact plan:

```sh
tofu -chdir=examples/managed-ec2 apply "../../$state/deployment.tfplan" || exit 1

nix run .#deploy-ec2 -- managed-ec2 fetch || exit 1
nix run .#deploy-ec2 -- managed-ec2 credentials || exit 1
```

From the repository root in a second shell, keep this RDS tunnel open during bootstrap:

```sh
state=.aws-local/managed-ec2
writer="$(jq -er .writer "$state/deployment.json")" || exit 1
nix run .#deploy-ec2 -- managed-ec2 tunnel execution 15432 "$writer" 5432
```

In the original shell:

```sh
nix run .#deploy-ec2 -- managed-ec2 rds-bootstrap || exit 1
for node in execution front1 front2; do
  nix run .#deploy-ec2 -- managed-ec2 install "$node" || exit
done
```

## Legacy smoke test (HTTP + SQS)

Keep the caller's `triggerId` **and** `force` unchanged on retries. A changed `force` conflicts with an existing registration. The [Lambda adapter](lambda/trigger.py) rejects duplicate JSON keys, follows no redirects and requires one complete durable receipt (including an explicit `replayed` flag) within 16 KiB. A valid JSON prefix before a premature EOF is not a receipt. It reports just the failed message IDs, including conflicts, for SQS retry. Correct a conflicting intent explicitly; do not generate new IDs on delivery errors. The [local tests](lambda/test_trigger.py) cover response and batch handling; actual SQS redrive and DLQ recovery still need an authorized AWS drill.

[Queue policy](queue-policy.json): three messages per invocation, `maxReceiveCount = 5`. Check the original caller, jobset **and history** before redriving a dead letter. Keep malformed messages isolated; investigate 409s against the original intent instead of submitting a second request. Receipts from `demo/hello` cannot be replayed to `demo/a` as a migration. A separate grouped installation uses a [different handler and mapping](delivery.tf), disabled until `fleet_history` is configured after verification. The [controller-loss drill](../../docs/testing.md#systemd-restore-and-worker-loss) models retries through the actual handler, not the provider's polling, timing or DLQ storage.

In the second shell at the repository root, stop the completed bootstrap tunnel and open the ALB tunnel against the **same** OpenTofu state:

```sh
hostname="$(tofu -chdir=examples/managed-ec2 output -raw hydra_hostname)" || exit 1
nix run .#deploy-ec2 -- managed-ec2 tunnel front1 8443 "$hostname" 443
```

In the original shell, send a unique persisted intent to SQS. Replace the example ID **before** submission.

```sh
hostname="$(tofu -chdir=examples/managed-ec2 output -raw hydra_hostname)"
intent='{"triggerId":"queue-canary-1","force":false}'
export AWS_REGION="$(jq -r .region "$state/deployment.json")"
aws sqs send-message \
  --queue-url "$(tofu -chdir=examples/managed-ec2 output -raw trigger_queue_url)" \
  --message-body "$intent"
```

**First independently confirm Lambda delivery.** An SQS message ID is not a run ID. A non-replay means HTTP may have enrolled it and does not prove queue delivery. Only now retry the same body:

```sh
jobset="https://$hostname/api/v1/jobsets/demo/hello"
request() { curl -fsS --connect-to "$hostname:443:127.0.0.1:8443" "$@"; }
id=$(request --json "$intent" "$jobset/trigger" |
  jq -er 'select(.accepted and .durable and .replayed) | .runId') || exit 1
epoch=$(request "$jobset/runs" | jq -er --argjson id "$id" '[.runs[] | select(.id==$id)] | select(length==1) | .[0].epoch') || exit 1
# Wait for the evaluation and selected build on that handle, not the latest trigger.
request "$jobset/runs/$epoch/$id" | jq .run
```

Once both stages succeed, check the reported output. The separate `smoke` command submits **new work**; it is not a retry.

```sh
nix run .#deploy-ec2 -- managed-ec2 cache-verify /nix/store/REPLACE-WITH-REPORTED-OUTPUT
```

```sh
# Separate direct-HTTP smoke: verify replay identity and cache signatures, not SQS delivery:
nix run .#deploy-ec2 -- managed-ec2 smoke --port 8443
```

## Legacy teardown

For an authorized teardown, fence direct and queued work, reconcile retries and drain before stopping writers. Preserve the history, results and required backups. Empty the S3 cache bucket **including versions and delete markers before** `tofu -chdir=examples/managed-ec2 destroy -var-file="../../$state/deployment.tfvars"`. Afterward account for the RDS final snapshot and retained execution root volume under the approved retention policy. For a grouped installation use [grouped teardown](../../docs/ec2.md#retiring-a-grouped-deployment) instead.
