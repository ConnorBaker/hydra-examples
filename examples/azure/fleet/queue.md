# Private Service Bus delivery (managed VMs only)

For [managed execution](../delivery/README.md) follow that guide in place of VM attachment, timer and VM shutdown steps. The broker checks, canary, independent settlement, redrive and shutdown fences below still apply.

Follow the [delivery runbook](../../../docs/cloud-delivery.md) for the consumer, message format, canary, history binding and receipt checks. **Premium (one messaging unit) is billable even with delivery off.** [Private Link](https://learn.microsoft.com/azure/service-bus-messaging/private-link-service) requires this tier. Delivery starts disabled: no sends, receives, sender grant or receiver grant. The receiver identity can be attached in advance.

## Before applying

- Register `Microsoft.ServiceBus`. OpenTofu’s identity **must not have** `Microsoft.ServiceBus/namespaces/authorizationRules/listkeys/action`, even via inherited roles. Don't use Owner or Contributor. [AzureRM 4.81.0](https://github.com/hashicorp/terraform-provider-azurerm/blob/v4.81.0/internal/services/servicebus/servicebus_namespace_resource.go) tries `NamespacesListKeys` on reads and warns on denial. Successful reads could persist keys in state even though SAS is disabled. Enforce this for every plan, refresh and apply.
- Supply a private endpoint subnet and `site.bus_dns_zone_id`, the existing linked [private DNS zone](https://learn.microsoft.com/azure/event-hubs/partitioned-dns) for the namespace (`privatelink.servicebus.windows.net`); for partitioned DNS supply **also** the linked `privatelink.servicebus.azure.net` zone as the top-level `partitioned_bus_zone_id` (not inside `site`). Use the actual namespace endpoint, such as `NAME.z1.servicebus.azure.net`. Both clients need private resolution and routing, AMQP/TLS (TCP 5671) and HTTPS (443). The receiver also needs Azure instance metadata and the private fleet HTTPS endpoint from `site.client_cidr`.

## Attach and verify

After the closed apply, select the intended subscription. Set `SITE` to `site.name`; `HOST_RG` and `HOST` identify the independent trusted operator VM. Never attach the receiver to fleet nodes or shared hosts: processes with metadata access could use it.

```bash
set -euo pipefail
ns="sb-${SITE}-delivery"
queue="${SITE}-delivery"
ns_id=$(az servicebus namespace show -g "$SITE" -n "$ns" --query id -o tsv)
az network private-link-resource list --id "$ns_id"
az servicebus namespace show -g "$SITE" -n "$ns" \
  --query '[serviceBusEndpoint,disableLocalAuth,publicNetworkAccess,minimumTlsVersion]'
az servicebus queue show -g "$SITE" --namespace-name "$ns" -n "$queue" --query '[status,countDetails]'
```

Expect SAS disabled (`true`), public access `Disabled`, TLS 1.2 and an empty disabled queue. Check `requiredZoneNames` and the endpoint records. Stop if a required zone is missing or the returned hostname doesn't resolve to the endpoint's private IP on both hosts. Don't substitute the `privatelink` alias for the TLS hostname.

```bash
set -euo pipefail
identity=$(az identity show -g "$SITE" -n "${SITE}-receiver" --query id -o tsv)
az vm identity assign -g "$HOST_RG" -n "$HOST" --identities "$identity" -o none
```

Before activation, check that the identity has no inherited access. The `delivery` output is null or absent until activation. After activation compare `receiver` (**client ID**, selected by `ManagedIdentityCredential`), `endpoint` (namespace hostname) and `source` (queue name) against these original resources.

## Send, stop and retry

1. After both fleet canaries, independent recovery and verified private HTTPS and DNS, follow [activation](../../../docs/cloud-delivery.md#before-enabling) in the original managed fleet root. Use the separate sender’s Entra **object ID** in `site.sender`. Wait for **Azure Service Bus Data Sender** and **Azure Service Bus Data Receiver** on this queue to propagate. Confirm the latter belongs to the attached identity and neither grant is broader. Install the receiver without starting it.
2. For an authorized interactive sender with portal read access, use a VNet-connected browser: Azure portal → namespace → **Queues** → the queue → [**Service Bus Explorer**](https://learn.microsoft.com/azure/service-bus-messaging/explorer) → **Settings** → **Microsoft Entra ID** → **Save**. Choose **Send messages** → **Application/Json**, paste the exact runbook body and send once. Run the receiver once, verify the exact durable receipt and settlement, then enable the timer or managed schedule only as authorized in the runbook.
3. Stop publishers and redrive. To drain, run `az servicebus queue update -g "$SITE" --namespace-name "$ns" -n "$queue" --status SendDisabled -o none`. Recheck `countDetails`, reconcile receipts, stop polling, then apply `site.delivery=false` with both `site.sender` and `site.history` empty to suspend the queue and remove both grants. Confirm revocation separately; allow for propagation delay. For emergency suspension use `--status Disabled` instead; reconcile before another apply could reopen it. Preserve all evidence. When retiring, detach with `az vm identity remove -g "$HOST_RG" -n "$HOST" --identities "$identity"`.
4. Abandoned or expired locks (three minutes) allow redelivery. After five failed deliveries or queue TTL expiry (four days), messages go to the [dead-letter subqueue](https://learn.microsoft.com/azure/service-bus-messaging/service-bus-dead-letter-queues). **Dead letters never expire automatically.** Monitor counts and storage. Before draining, a separately authorized operator can use Explorer → **Peek Mode** → **DeadLetter** → **Peek from start**. Record body, properties and reason privately. Never purge or use **ReceiveAndDelete**.
5. Before approved retry, reconcile history, caller, lane, ID, intent and receipt. Fix the cause; have the sender resubmit the identical valid request once while active. Never change intent, force retry or rebind history. After durable confirmation and archival, use **Receive Mode** → **DeadLetter** → **Receive messages** → **PeekLock**, verify the exact original and **Complete** only that message. Keep ambiguous or malformed items isolated.
