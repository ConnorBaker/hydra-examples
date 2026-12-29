# Compute Engine checks for the grouped VM profiles

Use a fresh project environment and empty state, not the two-host example's
state. Check the [support and recovery rules](../../../docs/support.md). Leave
`site.ingress` false until installation, admissions and the canary are verified.

## Before planning

- Dedicate the named same-project VPC subnet (regional private IPv4 `/24`) to
  this installation. Verify the actual CIDR, network, Private Google Access,
  Cloud NAT, private DNS and routes. Reserve the inventory addresses and host
  offset 10 (the HTTPS VIP); never reassign them to another workload. Use a
  separate routed administrator `/32` and a trusted private client range as
  seen at the VMs. For `managed`, reserve two private source IPs outside the
  fleet subnet in `site.supervisors`; verify SSH paths to all application VMs
  from both. No public NIC, bastion, certificate or NAT is created here.
- Check effective hierarchical policies and VPC rules. Priority 0 allows only
  the declared TCP flows to the appropriate tagged roles and destination IPs;
  priority 1 denies other IPv4 ingress to the dedicated range. Reject competing
  priority-0 grants or broader policy exceptions. Restrict IP assignment, tags,
  routes, forwarding, metadata and service-account attachment to trusted admins.
  These rules don't filter egress or secure Cloud SQL on its producer network.
- Use a specific, reviewed x86-64 NixOS image, not a family. Check its numeric
  image ID, minimum disk size, root expansion, unique SSH host-key generation,
  absence of guest metadata overrides and of inherited keys or project startup scripts.
  Require [key-only root access](https://docs.cloud.google.com/compute/docs/connect/root-ssh)
  with `site.ssh_public_key` (one public key, never a private key). Test that
  the sealed image preloads this exact key. The role disables the Google guest
  agent, OS Login and project startup scripts and installs the VIP route itself. Do not use a
  project enforcing OS Login. Keep secrets and guest configuration out of state.
- Budget for 3 controls (2 vCPU / 8 GB each), 4 evaluators (2 / 16), 2 workers
  (8 / 16) and, for `nixos-ha`, 3 database VMs (2 / 8). Check [regional
  quotas](https://docs.cloud.google.com/compute/resource-usage) for N2 CPUs,
  VM count and disks, plus any all-regions CPU limit. Check machine type
  availability and capacity in each selected zone separately. Include balanced
  Persistent Disk size/performance, backups, inter-zone traffic and load
  balancing. Only workers attach the cache writer;
  `cloud-platform` scope leaves permissions to IAM. Isolate build jobs from
  the metadata server and protect the attached identity.

## Admission and restart

Independently compare the private `deployment` inventory with Compute Engine
in the intended project and zone. For example, with locally verified values:

```bash
gcloud compute instances describe "$resource" --project="$project" --zone="$az" \
  --format='json(id,name,zone,networkInterfaces,serviceAccounts,disks)'
gcloud compute disks describe "$root_volume" --project="$project" --zone="$az" \
  --format='json(id,name,zone,sourceImageId,users)'
```

Pin the numeric instance `id` as a string (`instance_id`), primary private IP,
role, boot attachment and numeric disk `id` and `sourceImageId` independently.
`resource` and `root_volume` are **reusable names**, not proof of creation
identity. Check no public address or unexpected service account, verify the
host fingerprint out of band and require strict SSH pinning over the private
IP. Recheck before power operations or resuming service. Stop on drift;
don't adopt a replacement VM, disk or SSH key under the same name. Boot disks
are separate resources, not auto-deleted with their VMs. Approved teardown
removes application disks but **leaves HA database disks billable and outside
state**; record their IDs and arrange separate retention and disposal. This is
not a backup or a recovery procedure.

## Opening private HTTPS

Configure TLS on each controller, not on the load balancer. A regional
[passthrough load balancer](https://docs.cloud.google.com/load-balancing/docs/internal)
preserves the client source and **VIP destination**, so listen on TCP 443 on
all IPv4 addresses or the VIP, not just the VM's primary address. After
activation check the NixOS local VIP route (`ip route show table local`)
on **every** controller. Permit the trusted client CIDR and Google's IPv4
[probe range](https://docs.cloud.google.com/load-balancing/docs/health-check-concepts)
`35.191.0.0/16` to VIP:443 in the guest firewall. Ensure the private hostname
resolves to the VIP for authorized regional clients and matches the certificate.

Review the `ingress = true` plan: controller groups only, last listed zone
[on standby](https://docs.cloud.google.com/load-balancing/docs/internal/int-netlb-traffic-distribution),
no global access. After approval verify backend health with
`gcloud compute backend-services get-health "$name-https" --region="$region" --project="$project"`.
HTTPS probes test gateway readiness, not certificates or completion.
Check authenticated application readiness and canary results independently;
verify unauthorized sources and direct VM HTTPS are blocked. New connections
should switch to standby if all primaries fail, and drop if all groups fail.
Closing ingress removes the forwarding rule, groups and HTTPS allowances, not
the address reservation. Drain clients separately before shutdown.
