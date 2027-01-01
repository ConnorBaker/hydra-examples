# Private gateway alias (optional, second OpenTofu root)

Skip this root when ingress is off. For an [ingress-enabled fleet](../README.md#provision-and-install), the cluster root owns the **private hosted zone** at `hydra_hostname`. The controller owns the internal ALB for `hydra-fleet/gateway`. This root alone owns the **apex A alias**. Don't run ExternalDNS or another writer for it. `install` waits for the Ingress and prints a JSON observation; it never changes DNS. `status` with port forwarding still works without the alias. A failed observation does **not** roll back installation: investigate and repeat just the read below, not bootstrap.

## Bind two states and one Ingress

After successful activation (not `--stop-after-roster`), keep client traffic fenced. Exclude other operators, changes to either state, kubeconfig and controller rollouts until verification. Run from the repository root in the same trusted development shell as the install. Reuse `$fleet` (private operator directory) and `$cluster` (the verified context). Use the matching reviewed revision. Stop on any error or uncertainty.

Keep `cluster_root` from the [installation](../README.md#provision-and-install): the absolute directory of the original initialized OpenTofu root, including for an [independent caller](../../../docs/tofu-aws.md). Run this guide from the matching Recipes checkout, not the caller. Set `project` explicitly to `demo` for stock or the exact [site project](../../../docs/consumer.md#site-handoff) from the original workload. The observer re-reads the same root; it checks infrastructure, not workload identity or caller authorization.

Select the original cluster backend/workspace and a **different, dedicated** alias backend key/workspace. For S3 configure `examples/eks-fleet/dns/backend.local.tf` from the [backend example](../../../backend.s3.tf.example) with a distinct key before `init`. Do not share `TF_DATA_DIR`, a state file or a lock with the cluster root. Verify the provider and retain the deployment lock, plans and state backups privately. An empty state is expected only on first use; don't initialize over missing state.

```bash
set -euo pipefail
umask 077
infra=${cluster_root:?}
: "${project:?}"
dns=examples/eks-fleet/dns
inputs=$(realpath "$fleet")/dns.tfvars.json
aws sts get-caller-identity
tofu -chdir="$infra" workspace show
tofu -chdir="$dns" init
# Select the intended DNS workspace if not already selected.
tofu -chdir="$dns" workspace show

observe() {
  tofu -chdir="$infra" output -json eks_fleet | bash "$dns/observe.sh" "$cluster" "$infra"
}
recheck() {
  local live
  live=$(observe) || return 1
  jq -es --argjson live "$live" '. == [$live]' "$inputs" >/dev/null
}
observed=$(observe)
printf '%s\n' "$observed"
```

Compare with the `install` observation and independent records: account in the controller role ARN, region, cluster and endpoint, VPC ID and `vpc_cidr`, private zone ID and apex, certificate, Ingress UID and single ALB hostname. Require an issued ACM certificate covering the hostname in the fleet’s account, region and partition. Confirm the internal ALB admits HTTPS on port 443 only from the intended VPC CIDR. Verify the namespace, implicit stack (no shared group), controller, HTTPS listener and healthy gateway targets. The observer checks context and re-reads cluster outputs; these snapshots aren't locks. A changed UID, hostname, account or other difference requires investigation, **not** a refreshed file over the old binding.

```bash
# First binding only, after review. On subsequent runs use the original file.
(set -o noclobber; printf '%s\n' "$observed" > "$inputs")
```

## Plan, recheck, then approve

```bash
recheck
zone=$(jq -er .fleet.route53_zone_id "$inputs")
host=$(jq -er .fleet.hostname "$inputs")
aws route53 list-resource-record-sets --hosted-zone-id "$zone"
tofu -chdir="$dns" plan -input=false -var-file="$inputs"
```

Confirm the exact private zone and VPC association. Expect **one create**, `aws_route53_record.gateway`, or no changes for an existing managed binding. Inspect the ALB ARN, cluster and stack tags, region, internal scheme, VPC, application type, hostname and **ALB canonical zone ID** in the plan or AWS. That ID is the target zone, **not** the private record zone. Stop on ambiguous or replaced targets, drift, an unexpected record, other resources or an update/replacement. `allow_overwrite = false` prevents taking an existing record at creation; it does not protect a managed record against in-place updates.

```bash
recheck
tofu -chdir="$dns" apply -var-file="$inputs"
```

Review the newly refreshed plan at the prompt; approve only the exact change above. Don't use automatic approval or a stale saved plan. Back up `tofu -chdir="$dns" output -json binding` with the original inputs. From an authorized private client verify private DNS and TLS, then check both lanes before admitting traffic. The aggregate readiness probe succeeds for **any** ready lane; `evaluate_target_health` does not check both jobsets. The Ingress matches `/api/v1/` by prefix: enforce the [private caller and history boundary](../README.md#open-traffic) independently, even without DNS.

```bash
(
  set -eo pipefail
  for route in ready "jobsets/$project/a/ready" "jobsets/$project/b/ready"; do
    curl -q --noproxy '*' -fsS "https://$host/api/v1/$route" | jq -se 'length == 1 and .[0].ready == true'
  done
)
```

On an uncertain result, keep traffic fenced and reconcile live records, target, inputs and state before acting.

### Existing record: explicit import only

Never import a foreign alias or use this to switch a fleet. If the intended record already exists **outside all state**, stop before apply. Only with separate adoption approval, exclusive ownership and a backup, verify the exact simple apex A alias (no routing policy), target DNS name, canonical zone and target-health setting against the live ALB and reviewed plan. Verify the DNS state is otherwise empty. Import that identity only:

```bash
recheck
tofu -chdir="$dns" import -var-file="$inputs" aws_route53_record.gateway "${zone}_${host}_A"
tofu -chdir="$dns" plan -input=false -var-file="$inputs"
```

Require zero resource changes; only recording the `binding` output may remain. Recheck and approve that output as above. Don't apply corrections to mismatched records or discard state to bypass a conflict.

## Teardown: alias first

Drain clients and fence writers. **Before disabling ingress or removing its controller**, restore the original inputs and both state selections, repeat the identity and record checks, and require `recheck` and a normal refreshed plan with **no changes**. Check the saved binding including ALB ARN. A destroy plan alone can skip discovery. If the target or Ingress disappeared, stop for separately authorized reconciliation.

Only for an approved teardown, temporarily change `prevent_destroy = true` to `false` in this root's [record lifecycle](main.tf) in the same private checkout. Do not commit the change. Review the destroy plan and the final prompt separately; the only resource to delete is `aws_route53_record.gateway` with the verified zone, name and target.

```bash
tofu -chdir="$dns" plan -destroy -input=false -var-file="$inputs"
# After reviewing that plan:
recheck
tofu -chdir="$dns" destroy -var-file="$inputs"
```

Restore the guard even on failure. Confirm removal in Route 53 and the DNS state, and allow cached answers to expire. Only then delete the matching Ingress **while the controller is running**, confirm ALB cleanup, and continue [cluster teardown](../README.md#teardown). Do not remove the controller or destroy the private zone first.

The [plan-only mocks](plan.tftest.hcl) check selection and refusals, not live AWS discovery, permissions, record ownership, import, traffic or teardown.
