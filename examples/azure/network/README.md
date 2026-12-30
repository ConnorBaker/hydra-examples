# Optional Azure private network

For **one new** [Azure fleet](../../../docs/cloud-fleet.md) only. Skip this root if supplying existing networks and DNS. No adoption, migration or release approval. Use OpenTofu ≥1.11 and AzureRM **4.81.0**, with separate encrypted, locked state and a trusted network operator. Pre-register `Microsoft.Network` and the selected services. Verify subscription, region, costs, permissions and unused resource group `<site.name>-network`. No secrets in either variables file: the **entire** `site` is public output.

1. Copy `../fleet/{nixos-ha,managed,kubernetes}.tfvars.json` (choose one) outside Git. Customize `site` per the [fleet guide](../../../docs/cloud-fleet.md); leave the network IDs as placeholders, ingress and delivery closed. Use an unused private `site.hostname` with no DNS conflicts. Add **top-level** `"services_cidr": "10.63.4.0/24"` (example). Omit `gateway_ip` and `allow_recovery` initially. Keep this network input independent of later fleet edits.
2. Review two disjoint RFC1918 VNet prefixes: `site.subnet_cidr` `/24` dedicated to VMs or AKS, and `services_cidr` `/24` for [private endpoints](https://learn.microsoft.com/azure/private-link/disable-private-endpoint-network-policy) (first `/26`) and, except on HA, [delegated Flexible Server](../fleet/db.md) (second `/26`). Keep all peers, including admin, clients, independent VM receiver and supervisors, outside both. On AKS exclude overlay `10.244.0.0/16`, Services `10.245.0.0/16` and [reserved ranges](https://learn.microsoft.com/azure/aks/concepts-network-cni-overview) across connected networks.
3. In this directory initialize the approved backend, validate and plan with `tofu plan -var-file="$network" -out="$record/network.tfplan"` (private absolute paths to the network JSON and a new operator directory). Check **only creates**, no gateway record, and apply only the separately approved saved plan. Verify actual IDs, delegation, NSG and linked zones. Export once to a new, private fleet variables file:

```bash
set -euo pipefail
umask 077
set -C
tofu output -json | jq -e 'map_values(.value) | select(.site.vnet_id and .site.subnet_id)' > "${vars:?}"
```

Compare against the original. `site` replaces VNet, application and endpoint subnet and Blob zone IDs; also DB subnet for managed/AKS, and Service Bus zone for managed. Managed adds **top-level** `partitioned_bus_zone_id` for [the second zone](../fleet/queue.md). Use `$vars` in `../fleet` only after the gates below. Never overwrite later release inputs from the network output.

## Before fleet provisioning

For managed delivery jobs, reserve a separate delegated execution subnet exactly equal to `client_cidr` (`/27` or larger); it must not overlap operators, nodes or endpoints.

- **Operator-owned:** peering, private return routes, [resolver forwarding or additional zone links](https://learn.microsoft.com/azure/dns/private-dns-privatednszone), firewall and egress policy, and live verification. Peering does not provide private DNS. Permit only approved operator, trusted client and role flows. No untrusted tenants, public endpoints or inbound NAT. Verify effective rules and negative probes, including direct NIC/NodePort denial. Check private answers from every authorized network for [Blob](../fleet/store.md) and applicable Service Bus, writer, API and registry endpoints as deployed. Fleet owns DB and ACR zones; AKS owns its API zone.
- [Implicit outbound access](https://registry.terraform.io/providers/hashicorp/azurerm/4.81.0/docs/resources/subnet) is off. Separately arrange filtered outbound and required service routes **before** [VM](../fleet/vm.md) or [AKS](../fleet/kube.md) creation. AKS requires a user-assigned NAT gateway on `fleet`, private API access, admission and IMDS controls. NAT alone is not filtering. Keep PostgreSQL intra-subnet 5432, DNS and Storage WAL egress working. Optional managed delivery jobs need their own pre-existing, appropriately delegated and routed subnet in a separate deployment; never reuse these subnets.
- The DB NSG allows TCP 5432 only from the application and DB subnets and admin `/32`, then denies remaining inbound. For [approved managed VM recovery](../../../docs/cloud-recovery.md) alone, separately review a network plan with `allow_recovery = true` to add `site.receiver_ipv4/32`; revert to false promptly even after failure, close sessions and verify denial. This is not a login or a substitute for independent recovery evidence.

## Publish last

Follow [private ingress](../../../docs/cloud-ingress.md), including the client fence, actual LB/Service identity, TLS and denial checks. **Instead of** the manual DNS write, after independent approval set top-level `gateway_ip` on the original network input to the verified VM `.10` or the observed AKS internal Service IPv4. Verify the private zone named exactly `site.hostname`, link, exclusive writer and empty apex A set. Require a plan adding only [one `@` record](https://registry.terraform.io/providers/hashicorp/azurerm/4.81.0/docs/resources/private_dns_a_record) (60 s). Never import, overwrite, retry an ambiguous write or apply through drift. Recheck private-only resolution and TLS after apply; preserve IDs and evidence. DNS is not an access fence.

Retain the VIP input. Record or TTL drift fails a postcondition; removal or rekeying is guarded by `prevent_destroy`. Neither check locks out other writers. For approved withdrawal, fence and drain first, verify state, record and VIP, lift **only** the record guard in a reviewed copy on the original backend, set `gateway_ip = null`, require just that deletion, restore the guard and wait out caches before releasing the VIP. Retire the network last, separately, after all dependents and backups are accounted for.
