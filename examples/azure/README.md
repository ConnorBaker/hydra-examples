# Azure: two private VMs or AKS

See the [grouped fleet guide](../../docs/cloud-fleet.md) for managed VMs, NixOS HA and Kubernetes with signed publication. This page covers only the small, separate greeting.

Use **one mode per new installation**, in a fresh checkout, a dedicated
resource group and empty state. This root creates infrastructure, not Hydra. Never switch
modes on an existing state. Check quotas and [costs](https://azure.microsoft.com/pricing/calculator/)
first. Budget for compute, disks, transfer and egress infrastructure; AKS also bills for
the Standard control plane, load balancer and outbound IP. Nothing expires automatically.

## Choose the network and identity

Copy **one** JSON sample outside Git. Use a new short lowercase DNS label for `name`
(the resource group and, on AKS, cluster name), select a supported region and replace
example values with your own. Keep `mode` and its matching settings object.
Never put credentials, private keys or pull secrets in the inputs.

- **[VM](vm.tfvars.json)**: supply an existing, dedicated RFC1918 subnet's full resource ID
  and matching CIDR (`/29` or larger, same subscription and region, separate resource group).
  Reserve host offsets 4 and 5 for the two Ubuntu 24.04 x86-64 `Standard_D2s_v5` VMs.
  Arrange private routing from a trusted operator (e.g. VPN); `admin_ip` is its single
  private IPv4 (outside that subnet) as seen by the VMs. Supply a valid Azure Linux
  username and your OpenSSH RSA (≥2048-bit) or Ed25519 **public** key. Require DNS and
  explicit outbound NAT/firewall for Ubuntu, Azure VM agent, Nix and package downloads.
  Subnet rules must permit only the needed paths, with no inbound NAT, load balancer or
  security-admin overrides. Each NIC enforces operator SSH (22), controller → worker
  TCP 18060/18070 and worker → controller TCP 18075, then denies other inbound traffic
  before [Azure's default rules](https://learn.microsoft.com/azure/virtual-network/network-security-groups-overview).
- **[Kubernetes](kubernetes.tfvars.json)**: use one stable trusted public IPv4 for operator
  `admin_ip`, and the object ID of an existing, tightly scoped [Entra admin group](https://learn.microsoft.com/azure/aks/managed-aad)
  containing the operator. Require the Azure Kubernetes Service Cluster User Role
  for credentials. The API is [source restricted](https://learn.microsoft.com/azure/aks/api-server-authorized-ip-ranges)
  (operator `/32` plus AKS's own addresses), not a private endpoint.
  Local accounts and AKS Run Command are off.
  Two private Ubuntu amd64 `Standard_D4s_v5` [system nodes](https://learn.microsoft.com/azure/aks/use-system-pools)
  (4 vCPU, 16 GiB each) share one schedulable pool for this example, not a production
  isolation boundary. The dedicated managed VNet uses [Cilium](https://learn.microsoft.com/azure/aks/azure-cni-powered-by-cilium)
  overlay pods `10.244.0.0/16` and services `10.0.0.0/16`. Avoid overlapping networks.
  Standard load balancer SNAT provides egress, not an application listener. Use an existing
  authenticated registry reachable from those nodes via HTTPS; allow its clients from the
  cluster outbound IP if needed. A pull secret cannot provide a missing route or DNS.

## Review, then create

From this directory use OpenTofu ≥1.10 and a clean Azure CLI session (no conflicting `ARM_*`
credentials). Sign in to the intended tenant, select the approved subscription and export
its reviewed ID as `ARM_SUBSCRIPTION_ID`. Require permission to create and remove the group
and chosen resources, including subnet join for VMs. Pre-register applicable providers
(Microsoft.Compute, Microsoft.Network, Microsoft.Storage and, for AKS,
Microsoft.ContainerService); auto-registration is off.
Protect the backend, state and saved plans as sensitive, including AKS client configuration.

```sh
umask 077
az account show --query '{subscription:id,tenant:tenantId,operator:user.name}'
vars=/absolute/private/path/to/edited.tfvars.json
tofu init
tofu plan -var-file="$vars" -out=create.tfplan
tofu show create.tfplan
```

Stop on a scope mismatch, unexpected replacement, exposure or unrelated resource. Only
with approval run `tofu apply create.tfplan`, then `tofu output`. Confirm the resource
IDs and effective access rules in Azure before installing anything.

**VM** — `hosts` lists both private addresses. Verify the two SSH fingerprints independently
and SSH from the trusted route as your chosen administrator. Follow
[virtual machines](../../docs/portable.md#virtual-machines), including multi-user Nix with
the daemon on **both** hosts. Reach controller loopback port 3003 by SSH tunnel only.

**AKS** — use Azure CLI, kubelogin and a compatible kubectl. Set a fresh kubeconfig path
in a private directory outside the repository (no `--admin`):

```sh
cluster=$(tofu output -raw cluster)
context="${ARM_SUBSCRIPTION_ID}-${cluster}"
export KUBECONFIG=/absolute/private/path/to/new-kubeconfig
az aks show --subscription "$ARM_SUBSCRIPTION_ID" -g "$cluster" -n "$cluster" --query '{id:id,server:fqdn}'
az aks get-credentials --subscription "$ARM_SUBSCRIPTION_ID" -g "$cluster" -n "$cluster" \
  --context "$context" --file "$KUBECONFIG" --format exec
kubelogin convert-kubeconfig -l azurecli
kubectl --context "$context" cluster-info
kubectl --context "$context" auth whoami
kubectl --context "$context" get nodes -L kubernetes.io/arch,kubernetes.io/os
```

Match the subscription, group, API hostname and operator. Require both nodes Ready and
schedulable. Keep this explicit context for [Kubernetes](../../docs/portable.md#kubernetes),
including the pull secret and deployment checks. Do not publish an ingress or external Service.

## Retire

Only with separate approval, stop submissions, drain work, verify delivery and preserve
backups and recovery evidence. Remove workloads and pull credentials first. Recheck the
account, group, state and inputs; review `tofu plan -destroy -var-file="$vars" -out=destroy.tfplan`
then, if correct, `tofu apply destroy.tfplan`. Confirm removal of the group, AKS node resource
group, disks, IPs and billable resources. Remove private kubeconfig and obsolete registry access;
existing network and registry resources are not managed here.
