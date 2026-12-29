# Azure VM preflight and admission

Use this root only for a **new** installation. Start both VM profiles with
`site.ingress = false`. Reserve the planned private VM addresses and host
**10** of `site.subnet_cidr` for the internal Standard Load Balancer. Require a
region supporting all three frontend zones, even for two-zone VM placement.
Check the subscription’s [regional quotas](https://learn.microsoft.com/azure/virtual-machines/quotas)
for VM count, total vCPUs and each size family, including deallocated workers.
Separately check size availability and capacity in each selected zone:

| Role | Size | vCPU / GiB |
| --- | --- | --- |
| Control and HA database | `Standard_D2s_v4` | 2 / 8 |
| Evaluator | `Standard_E2s_v4` | 2 / 16 |
| Worker | `Standard_F8s_v2` | 8 / 16 |

## Image contract

Use a reviewed, generalized x86-64 NixOS image in this region. Set `site.image`
to its managed image ID, not a gallery alias or `latest`. Record its build and digest separately.
Check [Azure guest provisioning](https://learn.microsoft.com/azure/virtual-machines/linux/create-upload-generic),
boot compatibility, DHCP, fresh SSH host keys, and root filesystem growth on
first boot. The image must fit the smallest planned disk. The pinned
[NixOS Azure image](https://github.com/NixOS/nixpkgs/blob/58ac2f0e900fb9d4929b18f4e4c5864aeabeb978/nixos/modules/virtualisation/azure-image.nix)
defaults to Gen1; use the recipe’s **Gen2** configuration with Secure Boot disabled.

Azure [forbids `root` as the provisioning account](https://learn.microsoft.com/azure/virtual-machines/linux/faq#what-are-the-username-requirements-when-creating-a-vm).
`hydraops` gets `site.ssh_public_key` through Azure; this alone does **not**
guarantee root access. The sealed guest must explicitly authorize that same
public key for root, with password and interactive authentication disabled.
Verify root SSH from `admin_cidr` before installing roles. For `managed`,
reserve the two `site.supervisors` private source IPs outside the fleet subnet
and check SSH paths from both to all application VMs. No private keys,
shared SSH host keys, credentials, Hydra state or database contents in the image.
Only workers receive the cache writer identity; isolate builds from its token
endpoint. VM extensions are disabled.

## Before admitting or resuming a node

Match each inventory record against independent Azure observations in the
approved subscription. For example, set `resource` and `root_volume` from the
reviewed record, then inspect:

```sh
az vm show --ids "$resource" --query '{id:id,instance:vmId,zone:zones,image:storageProfile.imageReference.id,disk:storageProfile.osDisk.managedDisk.id,nics:networkProfile.networkInterfaces,identity:identity}'
az disk show --ids "$root_volume" --query '{id:id,incarnation:uniqueId,owner:managedBy,zone:zones,size:diskSizeGb,sku:sku.name}'
```

Pin `vmId` as `instance_id` and the disk's [uniqueId](https://learn.microsoft.com/rest/api/compute/disks/get)
**in addition** to both ARM IDs. Verify attachment in both directions, NIC,
private IP, zone, image, role, generation and an independently obtained SSH
host key for each private IP. A reused name, resource path, tag or address
isn't evidence of continuity. Stop on any mismatch or missing evidence.
The Premium SSD managed OS disk uses read-only host caching, not ephemeral
storage. Never put state on a temporary disk. The [provider](main.tf) retains OS disks on VM deletion. Protect the resource group itself: deleting it can delete retained disks. Preserve independent backups and disk IDs, budget for retained disks and approve cleanup separately.

## Open private HTTPS only after admission

Verify effective NIC and subnet rules: the NIC NSG allows only the planned
role flows and denies all other inbound traffic before Azure defaults. Require
no overriding admin rules, public IPs or inbound NAT. Outbound policy, private
DNS, NAT and the managed database subnet are separate network prerequisites.

After checking admissions, canary and TLS policy, enable the controller TLS
listeners on TCP **8443** and review the `ingress = true` plan. It must attach
only controllers and forward private **443 → 8443** without terminating TLS.
The NSG permits **8443** from `client_cidr` and the `AzureLoadBalancer`
[probe source](https://learn.microsoft.com/azure/virtual-network/service-tags-overview)
(`168.63.129.16`). Mirror these paths in guest firewalls. The client source
is preserved: these clients can also reach controller IPs on **8443** if
routed directly. Enforce authentication and TLS at each controller.
The [HTTPS probe](https://learn.microsoft.com/azure/load-balancer/load-balancer-custom-probe-overview)
checks port 8443 every 5 seconds (threshold: two consecutive successes or
failures). It checks readiness but not certificate identity. Check the certificate,
name, application readiness and unauthorized-source denial independently.
Drain sessions before closing ingress; changing rules need not cut them.
