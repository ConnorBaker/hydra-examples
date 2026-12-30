# Private Blob publication and recovery

Use a fresh site in an Azure public region with Standard ZRS. Supply a private
endpoint subnet (`site.endpoint_subnet_id`) and the **existing**, VNet-linked
`privatelink.blob.core.windows.net` zone (`site.blob_dns_zone_id`). The deployer
needs permission for ARM deployments, storage, identities, role assignments,
endpoint approval and subnet/zone joins, not storage keys. Pre-register
`Microsoft.Storage`, `Microsoft.ManagedIdentity` and `Microsoft.Network`.
AzureRM 4.81's
[account resource](https://github.com/hashicorp/terraform-provider-azurerm/blob/v4.81.0/internal/services/storage/storage_account_resource.go)
reads keys into state even when Shared Key is disabled. Instead `store.tf`
deploys the account and Blob settings through ARM without outputs, then uses the
[container management API](https://registry.terraform.io/providers/hashicorp/azurerm/4.81.0/docs/resources/storage_container).
Check the live settings separately: a template deployment doesn't detect drift
of its nested resources.

From `deployment.cache`, `account` is the storage account, `bucket` is the
`hydra` container and `writer`/`reader` are managed identity **client IDs**.
Require `<account>.blob.core.windows.net` to resolve to the [private endpoint](https://learn.microsoft.com/azure/storage/common/storage-private-endpoints)
from each publishing node and independent receiver. Use that normal hostname
for TLS, not the `privatelink` alias. Allow HTTPS and identity token renewal;
wait for RBAC propagation. Do not open public access, use SAS or grant ListKeys.

## Authorize the cache

Only workers receive the `writer` identity. Attach only `reader` to the independent
receiver. AKS federates each identity to the matching `hydra-cache-writer` or
`hydra-cache-reader` account in `hydra-fleet`. Project the token exclusively into
the cache sidecar for `api://AzureADTokenExchange`; never inject an account key.
Restrict Pod creation, exec and use of those accounts. Check token renewal.

Before starting the [gateway](../../../docs/cloud-fleet.md#prepare-the-signed-cache),
seed once from a trusted provisioner with temporary Blob creation access:

```bash
set -euo pipefail
account=$(jq -er '.cache.account' "$record/deployment.json")
seed=$(mktemp)
printf 'StoreDir: /nix/store\n' > "$seed"
az storage blob upload --auth-mode login --account-name "$account" --container-name hydra \
  --name cache/nix-cache-info --file "$seed" --if-none-match '*' --overwrite false
rm "$seed"
```

The resource-group custom publisher role grants container read and blob read/add (`add/action` for conditional single-block creation),
not container deletion, SAS issuance or key listing. Grant the provisioner custom-role
management in this scope. Check effective rights, including inherited grants. Budget for retained versions and
30-day soft deletion of blobs and containers; neither protects against account deletion.
Keep independent backups before any approved retirement. Deleting an ARM deployment
can also delete the resources it provisioned.
