# Compute Engine checks for the grouped VM profiles

Use [fresh grouped state](../../../docs/cloud-fleet.md#install-grouped-vms), never two-host state. Keep `site.ingress` false through installation, admissions and canary.

## Before planning

- Dedicate a same-project regional private IPv4 `/24`. Verify CIDR, VPC, Private Google Access, Cloud NAT, private DNS and routes. Reserve inventory addresses and `.10` (HTTPS VIP); never reassign them. Require a routed admin `/32` and trusted private client range as seen at the VMs. For `managed`, verify SSH to every application VM from both external private `site.supervisors`. This root creates no public NIC, bastion, certificate or NAT.
- Audit hierarchical policies and VPC rules: priority 0 allows declared TCP flows to tagged roles and destination IPs; priority 1 denies other IPv4 ingress to this range. Reject competing priority-0 grants or broader exceptions. Restrict IP assignment, tags, routes, forwarding, metadata and service-account attachment to trusted admins. This doesn't filter egress or protect Cloud SQL's producer network.
- Use one reviewed x86-64 NixOS image, never a family. Verify numeric image ID, minimum disk size, root expansion, fresh SSH host keys and absence of metadata overrides, inherited keys and project startup scripts. Test [key-only root access](https://docs.cloud.google.com/compute/docs/connect/root-ssh) with exactly the preloaded `site.ssh_public_key` (public only). The role disables the Google guest agent, OS Login and project startup scripts and installs the VIP route itself. Reject OS Login enforcement. No secrets or guest configuration in state.
- Check [role sizes, balanced Persistent Disk performance, zonal availability and quotas](../../../docs/cloud-scaling.md#machine-and-disk-choices), including regional N2 CPUs. Only workers attach the cache writer; `cloud-platform` leaves permissions to IAM. Isolate builds from metadata and protect the identity.

## Admission and restart

Follow [independent pinning](../../../docs/cloud-identities.md) in the verified project and zone:

```bash
gcloud compute instances describe "$resource" --project="$project" --zone="$az" \
  --format='json(id,name,zone,machineType,networkInterfaces,serviceAccounts,disks)'
gcloud compute disks describe "$root_volume" --project="$project" --zone="$az" \
  --format='json(id,name,zone,sizeGb,sourceImageId,users)'
```

Recheck role, SSH pins, private-only IP, boot attachment and identities before power operations or restart. Stop on drift; never adopt replacement VMs, disks or keys under reusable names. Separate boot disks survive VM deletion. Approved teardown removes application disks but **leaves HA database disks billable and outside state**. Record IDs and arrange separate retention and disposal. This isn't backup or recovery.

## Opening private HTTPS

Follow [VM ingress](../../../docs/cloud-ingress.md#vm-controllers): verify private DNS and certificate for regional clients, VIP route, binding and client and probe paths on **every** TLS controller. The passthrough LB preserves the client source and VIP destination.

Require `ingress = true` to select only controllers, last zone [on standby](https://docs.cloud.google.com/load-balancing/docs/internal/int-netlb-traffic-distribution), no global access. After approval check `gcloud compute backend-services get-health "$name-https" --region="$region" --project="$project"`. Probes check readiness, not certificates or completion. Verify authenticated readiness, canary results and denial of unauthorized sources and direct NIC HTTPS. New connections should fail over on total primary loss and drop on total group loss. Closing removes forwarding, groups and HTTPS allowances, not the VIP reservation. Drain clients separately before shutdown.
