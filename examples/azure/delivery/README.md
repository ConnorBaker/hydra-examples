# Service Bus delivery by Azure Container Apps Job

Opt in for **fresh Azure managed VM fleets only**, instead of a polling VM. No listener, scale rule or new grants. Budget for 288 starts/day plus infrastructure and logs. Not live-tested; [release gates](../../../docs/cloud-fleet.md#release-gates) and separate approvals apply.

## Prepare before activation

- Set `subscription` to the independently verified subscription UUID. Register `Microsoft.App`. Use an existing dedicated execution group (`group`, not the platform-managed infrastructure group) and [internal environment](https://learn.microsoft.com/azure/container-apps/networking) (`environment`, workload profiles with Consumption, **not** legacy Consumption-only; public access disabled) in the fleet subscription and region. Use [a dedicated /27 or larger subnet](https://learn.microsoft.com/azure/container-apps/custom-virtual-networks) delegated to `Microsoft.App/environments`, exactly `site.client_cidr`. No other workloads: the whole subnet can submit. Check `az containerapp env show --subscription "${subscription:?}" -g "$group" -n "$environment"` and `az network vnet subnet show --subscription "${subscription:?}" --ids "$subnet_id"`. The plan checks attachments, not effective rules.
- Verify NSG and [firewall routes](https://learn.microsoft.com/azure/container-apps/use-azure-firewall) from this subnet: allow required platform, identity and DNS access. Require private resolution and routes for ACR (login and data), optional Key Vault, [Service Bus](../fleet/queue.md) (5671/443) and [filtered HTTPS](../../../docs/cloud-ingress.md#vm-controllers) only at `deployment.gateway_ip:443`. Check source after routing, TLS SAN/chain/fingerprint, unsupported path and excluded-source denial via an isolated verifier. Block direct controller ports and unrestricted egress.
- Use a private ACR, admin and public access off. [Check ARM audience support](https://learn.microsoft.com/azure/container-apps/managed-identity-image-pull). A separate publisher uploads the locked image; verify remote **linux/amd64** manifest, `/bin/cloud-delivery-job` entrypoint and digest against build records. Set `registry` to the login server, `image` to `LOGIN_SERVER/repository@sha256:…`.
- `SITE` is the fleet group name. Keep `${SITE}-receiver` unattached elsewhere, **Data Receiver only on this queue**. Pre-provision distinct user-assigned identities in the execution group: `${SITE}-pull` (repository pull only or `AcrPull` on a dedicated registry); for private trust also `${SITE}-ca` (read one [Key Vault secret](https://learn.microsoft.com/azure/container-apps/manage-secrets) containing **only verified CA PEM**). Set `gateway_ca_secret_id` to its versioned URI for `GATEWAY_CA_PEM`, omit for publicly trusted TLS. Verify IDs, owners and inherited rights independently. Job code can use all attached identities. No signing, push, publishing, job start or write rights.
- Restrict provisioning to referenced reads, environment join, assigning these identities and managing this job. [AzureRM 4.81.0](https://github.com/hashicorp/terraform-provider-azurerm/blob/v4.81.0/internal/services/containerapps/container_app_job_resource.go) calls `Microsoft.App/jobs/listSecrets/action` even on refresh. Never put credentials or private keys here. Prefer Azure Monitor: [environment lookup](https://github.com/hashicorp/terraform-provider-azurerm/blob/v4.81.0/internal/services/containerapps/container_app_environment_data_source.go) may list workspaces for Log Analytics. No broker listKeys, registry credentials, vault data or role writes. Protect plans, state and logs.

## Manual first

Complete [delivery prerequisites](../../../docs/cloud-delivery.md), including independent recovery. Skip VM attachment and timer instructions. After reviewed private ingress and `site.delivery=true` activation, verify the active queue and separate grants. Fence publishing and redrive. Set `history` independently from the admissions and canary `wireHistory`. From here with OpenTofu ≥1.11, approved subscription, separate fresh backend and new private absolute `record` (preserve original installation evidence):

Set `fleet_root` to `../fleet` for the standalone sample or to the absolute [caller directory](../../../docs/tofu-cloud.md) for a separate root. Verify its active backend and workspace. Read both **enabled** outputs from that one fleet, not the closed installation export. For a custom site use the [consumer delivery image](../../../docs/cloud-delivery.md#bind-the-receiver-to-one-workload); the six fields do not select or verify the Hydra project.

```bash
set -euo pipefail
umask 077
tofu -chdir="${fleet_root:?}" output -json deployment > "${record:?}/deployment.json"
jq -e --arg id "${subscription:?}" '.provider == "azure" and .account == $id' "$record/deployment.json" >/dev/null
tofu -chdir="$fleet_root" output -json delivery > "$record/delivery.json"
jq -en --slurpfile d "$record/deployment.json" --slurpfile q "$record/delivery.json" \
  --arg h "${history:?}" --arg g "${group:?}" --arg e "${environment:?}" --arg r "${registry:?}" \
  --arg i "${image:?}" --arg ca "${gateway_ca_secret_id:-}" '
  select($q[0] | type == "object") | {deployment:$d[0], delivery:$q[0], wire_history:$h, image:$i,
    execution:{group:$g,environment:$e,registry:$r}, gateway_ca_secret_id:($ca | select(. != "") // null)}' > "$record/manual.tfvars.json"
tofu init
tofu plan -var-file="$record/manual.tfvars.json" -out="$record/manual.plan"
```

Independently check all six delivery fields. After approval of **only one Manual job**, `tofu apply "$record/manual.plan"`. Inspect `az containerapp job show --subscription "${subscription:?}" -g "$group" -n "${SITE}-pull"`: exact image, identities, trust, public `DELIVERY_JSON`, no command overrides. Azure injects [IDENTITY_ENDPOINT and rotating IDENTITY_HEADER](https://learn.microsoft.com/azure/container-apps/managed-identity); never set or log them. The client selects the receiver by client ID.

Have the [sender](../fleet/queue.md) publish the [canary](../../../docs/cloud-delivery.md) once. Trusted administrator only, **no overrides**:

```bash
az containerapp job start --subscription "${subscription:?}" -g "$group" -n "${SITE}-pull" > "$record/start.json"
az containerapp job execution list --subscription "${subscription:?}" -g "$group" -n "${SITE}-pull"
```

[Start permission allows arbitrary templates](https://learn.microsoft.com/azure/container-apps/jobs#start-a-job-execution-on-demand). Never delegate it; remove temporary access immediately. Preserve execution ID, actor, effective template, image and outcome. Verify original intent, [durable receipt](../../../docs/architecture.md#follow-one-request), result, settlement and broker evidence independently. Success or an empty queue proves none of these. On uncertainty stop and reconcile, never retry blindly.

## Schedule or stop

After verified canary and approval, fence sends and starts, drain, reconcile and archive execution evidence. Replan with identical inputs plus `-var='schedule_after_canary=true'` and a new plan path. [Trigger changes force replacement](https://github.com/hashicorp/terraform-provider-azurerm/blob/v4.81.0/website/docs/r/container_app_job.html.markdown): approve only idle Manual deletion then Schedule creation with identical template and identities. Recheck job and first execution. Every five minutes UTC, one batch per execution, one replica, 120 seconds, zero platform retries. No global concurrency lock. Monitor overlap, failures, backlog, expiry and dead letters; broker redelivery remains possible.

To pause, fence writers and starts, [suspend broker access](../fleet/queue.md), let executions finish and reconcile. Review reverse replacement to Manual before reopening. On retirement remove only the verified idle job in its separate state, revoke grants through fleet shutdown and verify no readers remain. Changed outputs do not stop consumers.
