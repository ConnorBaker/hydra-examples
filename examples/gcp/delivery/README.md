# One Pub/Sub pull per Cloud Run job

Optional add-on to a **fresh GCP managed VM** installation, not another fleet. No polling VM, public listener, service key or parallel reader. Follow the [delivery gates](../../../docs/cloud-delivery.md) and [Pub/Sub controls](../fleet/queue.md), substituting this job for host attachment and scheduling. **No live validation or authorization is implied.**

## Before opening delivery

- Reserve a dedicated same-project [Direct VPC](https://docs.cloud.google.com/run/docs/configuring/vpc-direct-vpc) IPv4 subnet, `/26` or larger, in the fleet region/VPC. Its primary range must equal `site.client_cidr` **at creation**; a `/32` will not work. Each task uses an ephemeral source IP retained for seven minutes after completion. No other users of this subnet or the job tag `delivery-NAME` (`NAME` = `site.name`).
- Before deploy, enforce default-deny egress for that tag: allow TCP 443 only to `deployment.gateway_ip` and the [Private Google Access](https://docs.cloud.google.com/vpc/docs/configure-private-google-access) VIP `199.36.153.8/30`. Preserve platform DNS and metadata. Configure private DNS and routes so `pubsub.googleapis.com` resolves through `private.googleapis.com` and `deployment.hostname` resolves only to the internal VIP. No Internet NAT, competing firewall rules, proxy or direct backend access. Test routes, certificate SAN, source filtering and denial from outside the range per [private TLS](../../../docs/cloud-ingress.md). The VIP is shared across Google APIs; require effective IAM controls, not just IP filtering.
- Enable Run, Scheduler, Compute, IAM and Artifact Registry APIs. Verify [Scheduler service agent](https://docs.cloud.google.com/scheduler/docs/http-target-auth) permissions and Cloud Run service agent subnet use and repository read. Publish the reviewed Linux amd64 image to an existing private same-region/project Docker repository using a [separate publisher](../fleet/kube.md#publish-by-digest). Check provenance, digest, architecture and `/bin/cloud-delivery-job` entrypoint with no arguments. Use `REGION-docker.pkg.dev/PROJECT/REPO/IMAGE@sha256:…`, not a tag. The deployer needs repository read, network lookup, job/IAM and scheduler administration, account creation and `actAs` on the two job identities. Fence these privileges after provisioning.
- For a private gateway CA, enable Secret Manager, provision **only the public PEM trust anchor** as `delivery-NAME-ca` outside OpenTofu, and authorize [Secret Accessor](https://docs.cloud.google.com/run/docs/configuring/jobs/secrets) on this secret only for the receiver. Set `gateway_ca_version` to the reviewed numeric version; omit for trusted public roots. Never put PEM, private keys, credentials or registry auth in variables/state.

## Manual first

Only **after** the reviewed fleet activation (`ingress` and `delivery` true), verify the original installed identities and independent `wireHistory`, with publishing, pulls and redrive still fenced. In this directory prepare a separate encrypted, locked backend and fresh private absolute `$record` outside Git. Set `history` from the admissions witness, `image` as above, `subnet` to the execution subnet name, `operator` to one authorized canary user's email and optionally `gateway_ca_version`. Use authenticated, approved principals. Stop on discrepancies.

Set `fleet_root` to `../fleet` for the standalone sample or to the absolute [caller directory](../../../docs/tofu-cloud.md) for a separate root. Verify its active backend and workspace. Read both **enabled** outputs from that one fleet, not the closed installation export. For a custom site use the [consumer delivery image](../../../docs/cloud-delivery.md#bind-the-receiver-to-one-workload); the six fields do not select or verify the Hydra project.

```bash
set -euo pipefail
umask 077
test -d "${record:?}"
tofu -chdir="${fleet_root:?}" output -json deployment > "$record/deployment.json"
tofu -chdir="$fleet_root" output -json delivery > "$record/delivery.json"
jq -n --slurpfile d "$record/deployment.json" --slurpfile q "$record/delivery.json" \
  --arg wire_history "${history:?}" --arg image "${image:?}" --arg subnetwork "${subnet:?}" \
  --arg canary_operator "${operator:?}" --arg ca "${gateway_ca_version:-}" \
  '{deployment:$d[0], delivery:$q[0], $wire_history, $image, $subnetwork, $canary_operator,
    gateway_ca_version:(if $ca=="" then null else $ca end)}' > "$record/job.tfvars.json"
tofu init
tofu plan -var-file="$record/job.tfvars.json" -out="$record/manual.plan"
```

Review and separately approve before `tofu apply "$record/manual.plan"`. Set `project` to the Google project ID, `region` to the fleet region and `job=delivery-NAME`. Inspect `gcloud run jobs describe "$job" --project="$project" --region="$region"` and `get-iam-policy` for the same job. Compare these to the approved plan and archive the evidence privately. Verify image, env, attached `delivery-NAME@PROJECT.iam.gserviceaccount.com`, network tag/subnet, all-traffic egress and absence of a schedule. Check inherited access too: receiver Subscriber on that source only, separate publisher, no keys, impersonation, override, cache, signing or DB rights. Only the verifier should initially have [job invocation](https://docs.cloud.google.com/iam/docs/roles-permissions/run).

Publish one saved canary as the sender. As verifier [execute once](https://docs.cloud.google.com/run/docs/execute/jobs) without overrides:

```bash
gcloud run jobs execute "$job" --project="$project" --region="$region" --async --format=json > "$record/start.json"
```

A start response is not a successful execution. Record the operation and have a separately authorized observer with `run.executions.get` resolve its exact execution and check completion. If the association is missing, stop and reconcile, never repeat the start. Verify actual source, private DNS/TLS, attached identity, queue acknowledgment, exact durable receipt, lane, result and settlement independently. An empty pull or successful execution proves none of these. Never replay an uncertain write.

## Opt in and stop

Confirm a [Scheduler region](https://docs.cloud.google.com/scheduler/docs/locations) matching this job. Only after the canary, repeat the plan with `-var=scheduled=true` and a **new** plan path. Review separately before applying. Expect replacement of the verifier grant by `roles/run.invoker` on this job only for `schedule-NAME@PROJECT.iam.gserviceaccount.com`, and [Scheduler OAuth POST](https://docs.cloud.google.com/run/docs/execute/jobs-on-schedule) with `{}` every five minutes UTC. Keep this flag on subsequent plans while active. Confirm actual policies and trigger. No configured [dispatch retries](https://docs.cloud.google.com/scheduler/docs/configuring/retry-jobs), one task per execution, 120 seconds per task; dispatch is asynchronous and duplicate or overlapping executions remain possible. Monitor dispatch **and** task failures, missed pulls, both queue ages, redelivery, expiry, quotas and cost.

To stop, fence publishing and redrive, pause the trigger (`gcloud scheduler jobs pause "$job" --project="$project" --location="$region"`) and verify no new executions. Reconcile active tasks and both queues, then separately review revoking invocation and fleet queue access and retiring the job (deletion protection defaults on). Do not simply revert to manual mode: that restores the verifier grant. Preserve original records, state and recovery evidence.
