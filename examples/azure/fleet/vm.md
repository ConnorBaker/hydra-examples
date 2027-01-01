# Azure VM preflight and admission

[New installations](../../../docs/cloud-fleet.md#install-grouped-vms) only. Check [sizes and quotas](../../../docs/cloud-scaling.md#machine-and-disk-choices), including deallocated workers. Start with `site.ingress = false`. Reserve inventory IPs and `.10` for the internal Standard LB; require all three frontend zones even for two-zone fleets.

## Image contract

Pin `site.image` to a regional, reviewed, generalized x86-64 NixOS **managed image ID**, not a gallery alias or `latest`. Archive build and digest. The [pinned NixOS image](https://github.com/NixOS/nixpkgs/blob/58ac2f0e900fb9d4929b18f4e4c5864aeabeb978/nixos/modules/virtualisation/azure-image.nix) defaults to Gen1; use the recipe’s **Gen2** configuration with Secure Boot disabled. Check [provisioning](https://learn.microsoft.com/azure/virtual-machines/linux/create-upload-generic), boot compatibility, DHCP, fresh SSH host keys, fit on the smallest disk and root filesystem growth at first boot.

Azure [forbids root provisioning](https://learn.microsoft.com/azure/virtual-machines/linux/faq#what-are-the-username-requirements-when-creating-a-vm). The VM resource declares `hydraops` for the Azure API. The [sealed guest](../../../modules/nixos/cloud.nix) authorizes that same `site.ssh_public_key` for **root only**; do not rely on injected keys or a `hydraops` login. Disable password and interactive authentication. No private keys, shared host keys, credentials, Hydra state or database contents in the image. Verify root SSH from `admin_cidr` and, for `managed`, from both external private `site.supervisors` to every application VM. Extensions are disabled. Isolate builds from the worker-only cache identity token endpoint.

## Before admitting or resuming a node

Follow [independent pinning](../../../docs/cloud-identities.md) in the approved subscription. For each reviewed `resource` and `root_volume`:

```sh
az vm show --ids "$resource" --query '{id:id,instance:vmId,size:hardwareProfile.vmSize,zone:zones,image:storageProfile.imageReference.id,disk:storageProfile.osDisk.managedDisk.id,nics:networkProfile.networkInterfaces,identity:identity}'
az disk show --ids "$root_volume" --query '{id:id,incarnation:uniqueId,owner:managedBy,zone:zones,size:diskSizeGb,sku:sku.name}'
```

Check role and generation too. Stop on drift or missing evidence: pin `vmId` and disk `uniqueId`, not just reusable ARM IDs. Premium SSD OS disks use read-only host caching, not ephemeral storage. Never use temporary disks for state. The [standalone provider](provider.tf) retains OS disks on VM deletion; the [caller provider](../../../docs/tofu-cloud.md#azure) must retain that setting. Deleting the resource group can still destroy them. Protect it, keep independent backups and disk IDs, budget retention and approve disposal separately.

## Open private HTTPS only after admission

Check effective NIC and subnet rules: deny other inbound flows before Azure defaults. No overriding admin rules, public IPs or inbound NAT. Arrange outbound policy, private DNS, NAT and the managed DB subnet separately.

After admissions and canary, follow [VM TLS and ingress checks](../../../docs/cloud-ingress.md#vm-controllers), including controller-only backends, NSG and guest firewalls and probe sources. The LB translates 443 to 8443 without TLS termination; routed clients may also reach controller NICs directly on 8443. Enforce authentication and TLS on each controller. HTTPS probes every 5 seconds (two consecutive successes or failures) don't verify identity. Check certificate, name, readiness and unauthorized-source denial independently. Drain sessions before closing; rule changes may not cut them.
