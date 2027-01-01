# Private AKS and image access

Use only for a **new** `kubernetes` site. Check [zone and SKU availability](https://learn.microsoft.com/azure/aks/availability-zones),
quota and cost: Standard AKS, two dedicated `Standard_D4s_v5` system nodes,
one [`Standard_D32s_v5`](https://learn.microsoft.com/azure/virtual-machines/sizes/general-purpose/dsv5-series)
(32 vCPU, 128 GiB) service node per zone and, by default, two `Standard_D4s_v5` builder pools. Each scales from zero to two nodes
**total** across zones, not two in each; allow for upgrade surge, application node disks (128 GiB by default), Premium ACR and Private Link. Zone balance and
[Spot capacity](https://learn.microsoft.com/azure/aks/spot-node-pool) aren't guaranteed.
Spot pools (by default `burst`) accept up to regular price and can be evicted without draining. Use `burst_capacity_type = "ON_DEMAND"` for a second regular pool.

Review [custom builder pools, shapes, budgets, single-zone headroom and maintenance](../../../docs/cloud-scaling.md).
[Kubernetes channel upgrades](https://learn.microsoft.com/azure/aks/auto-upgrade-cluster)
and [automatic node OS updates](https://learn.microsoft.com/azure/aks/auto-upgrade-node-os-image)
are disabled to avoid unattended drains of protected listeners. **You own
security patching.** Monitor advisories and support deadlines; schedule
control plane then pool and image updates under the maintenance fence.
This doesn't prevent forced upgrades, repairs or evictions.

**Before any application Pod, including DB bootstrap**, enforce a platform
policy blocking application traffic to Azure IMDS (`169.254.169.254/32`)
across all pools, including newly scaled nodes. The [pinned provider](https://github.com/hashicorp/terraform-provider-azurerm/blob/v4.81.0/website/docs/r/kubernetes_cluster.html.markdown)
does not configure [AKS IMDS restriction](https://learn.microsoft.com/azure/aks/imds-restriction).
Workload Identity alone doesn't block the kubelet identity. Require an
independently enforced deny, not just one allow-list that another policy
could widen. Deny host networking and limit privileged access to the
reviewed [builder](https://github.com/ConnorBaker/hydra/blob/c5bde5aaa8b426bc448d0f76707c2df1098610bc/deploy/grouped/kubernetes/builders.nix) on dedicated nodes.
Treat that worker as node-trusted; Pod isolation isn't a defense against a
compromised privileged workload. Keep the kubelet's grants minimal. Verify
the block without requesting credentials and recheck after changes. If
unavailable, **do not install**.

- Pre-register `Microsoft.ContainerService`, `Microsoft.ContainerRegistry` and
  `Microsoft.ManagedIdentity` alongside the network and compute providers.
  Permit role assignments: AKS gets Network Contributor on the **isolated VNet**
  and Managed Identity Operator on the kubelet identity. Only the kubelet gets
  `AcrPull` here. Allow time for grants to propagate.
- Attach a [user-assigned NAT gateway](https://learn.microsoft.com/azure/aks/nat-gateway)
  to the dedicated node subnet before provisioning. Keep **all** connected networks
  clear of `10.244.0.0/16` (overlay Pods) and `10.245.0.0/16` (Services).
  Off-cluster traffic uses node source IPs. Reserve two more endpoint-subnet IPs
  for [ACR](https://learn.microsoft.com/azure/container-registry/container-registry-private-link).
  Require private routes and DNS from nodes and the approved operator; avoid
  conflicting AKS and `privatelink.azurecr.io` zone links. The API is private,
  not IP-allowlisted: constrain access at the network boundary.
- Use the reviewed subscription, Cluster User Role and membership in the
  restricted Entra admin group. Set `cluster` to the approved site name
  (also the resource group and registry name), `repo` to its output repository
  ending in `/hydra`, and `KUBECONFIG` to a new private path outside Git.
  Use Bash, stop on errors and compare the private API name and identity
  with the deployment before continuing. Never request `--admin` credentials.

```bash
set -euo pipefail
umask 077
export KUBECONFIG="${KUBECONFIG:?}"
context="${ARM_SUBSCRIPTION_ID:?}-${cluster:?}"
az aks show --subscription "$ARM_SUBSCRIPTION_ID" -g "$cluster" -n "$cluster" --query '{id:id,server:privateFqdn}'
az aks nodepool list --subscription "$ARM_SUBSCRIPTION_ID" -g "$cluster" --cluster-name "$cluster" \
  --query '[].{name:name,zones:availabilityZones,vm:vmSize,disk:osDiskSizeGb,priority:scaleSetPriority,labels:nodeLabels,taints:nodeTaints,min:minCount,max:maxCount}'
az aks get-credentials --subscription "$ARM_SUBSCRIPTION_ID" -g "$cluster" -n "$cluster" \
  --context "$context" --file "$KUBECONFIG" --format exec
kubelogin convert-kubeconfig -l azurecli
kubectl --context "$context" cluster-info
kubectl --context "$context" auth whoami
kubectl --context "$context" get nodes -L topology.kubernetes.io/zone,hydra.io/service,hydra.io/builder,kubernetes.io/arch
kubectl --context "$context" top nodes
```

Require Ready amd64 service nodes `service1` and `service2` in the matching
`region-N` zones, real samples from AKS metrics-server.
After install check `kubectl --context "$context" -n hydra-fleet top pods`
and, for elastic services, `kubectl --context "$context" -n hydra-fleet describe hpa`. Confirm the
expected service placement, builder taints (including the native Spot taint only on Spot nodes)
and actual scale-up from the configured floor under approved load.

## Publish all three approved images

Use a dedicated publisher with `AcrPush` and Reader on this registry. With tracing off,
[authenticate](https://learn.microsoft.com/azure/container-registry/container-registry-authentication)
only into a temporary private `skopeo` auth file. Verify the approved registry's
login and regional data names resolve to its endpoint before pushing. Use a
fresh `tag`, a reviewed containers `policy`, the same private `record` holding
`deployment.json`, and the three [approved amd64 archives](../../../docs/cloud-fleet.md#install-aks-or-gke).
For a custom site use the **consumer** `controller-image`, `worker-image` and
`cloud-cache-image` packages for `control_image`, `worker_image` and `cache_image`.
Only the worker uses `oci-archive:`; both others use `docker-archive:`. Keep the
digests for immutable deployment; never give Pods a push credential.

```bash
(
  set -euo pipefail
  umask 077
  registry=$(az acr show --subscription "$ARM_SUBSCRIPTION_ID" -n "$cluster" --query loginServer -o tsv)
  test "${repo:?}" = "$registry/hydra"
  test "$repo" = "$(jq -er .repository "${record:?}/deployment.json")"
  auth=$(mktemp -d)
  trap 'rm -f "$auth/login.json"; rmdir "$auth"' EXIT
  export REGISTRY_AUTH_FILE="$auth/login.json"
  printf '%s\n' '{"auths":{}}' > "$REGISTRY_AUTH_FILE"
  az acr login --subscription "$ARM_SUBSCRIPTION_ID" -n "$cluster" --expose-token --query accessToken -o tsv |
    skopeo login --username 00000000-0000-0000-0000-000000000000 --password-stdin "$registry"
  skopeo --policy "${policy:?}" copy --digestfile "${record:?}/control.digest" "docker-archive:${control_image:?}" "docker://$repo:control-${tag:?}"
  skopeo --policy "$policy" copy --digestfile "$record/worker.digest" "oci-archive:${worker_image:?}" "docker://$repo:worker-$tag"
  skopeo --policy "$policy" copy --digestfile "$record/cache.digest" "docker-archive:${cache_image:?}" "docker://$repo:cache-$tag"
  for role in control worker cache; do
    digest=$(az acr repository show --subscription "$ARM_SUBSCRIPTION_ID" -n "$cluster" --image "hydra:$role-$tag" --query digest -o tsv)
    test -n "$digest" && test "$digest" = "$(cat "$record/$role.digest")" || exit 1
  done
)
```
