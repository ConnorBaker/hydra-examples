# Private Compute Engine or GKE Standard

See the [grouped fleet guide](../../docs/cloud-fleet.md) for managed VMs, NixOS HA and Kubernetes with signed publication. This page covers only the small, separate greeting.

Choose **one** mode for a fresh installation, not an upgrade. Both run two
`e2-standard-2` machines (2 vCPU, 8 GiB each) in one zone; neither provides HA.
Budget for compute, boot disks (50 GB per VM or GKE defaults), egress, NAT,
logs, storage and, for Kubernetes, cluster management and upgrade surge capacity.
No public Hydra endpoint or registry is created. `tofu test` checks both sample
plans and unsafe inputs with a mock provider, not live infrastructure.

## Before planning

- Use a dedicated, trusted project with billing, quota, Compute Engine API and
  (for GKE) Kubernetes Engine and IAM Service Account Credentials APIs enabled.
  Use OpenTofu ≥1.10, `jq`, `gcloud` and short-lived Application Default
  Credentials (ADC) with permission to create and delete the selected resources.
  Verify the ADC principal separately from the active `gcloud` account. Keep
  credentials, SSH keys and image pull secrets out of OpenTofu.
- Supply an **existing**, same-project custom VPC and private RFC1918 IPv4 subnet
  in the zone's region. Use a dedicated subnet with Private Google Access,
  DNS and outbound access through Cloud NAT (including secondary ranges) to
  required package sources, caches and registries. Provide an existing admin
  host or VPN route in that region. Set `admin_cidr` to the trusted source IPv4
  `/32` as seen by Google Cloud, outside the deployment subnet. Allow it to
  reach TCP 22 on the VMs or TCP 443 on the private cluster endpoint.
- Check effective firewall policies, project metadata and IAM. Reject any
  conflicting higher-level policy, priority-0 exception or broad access from
  other networks and workloads. Limit control of tags, routes, firewall rules
  and hosts to trusted operators.
  Use a unique `name` of at most 40 characters; reserve its `-controller` and
  `-worker` tags exclusively for this pair.
- **VM:** Enable the OS Login API. Grant the operator [OS Admin Login](https://docs.cloud.google.com/compute/docs/oslogin/set-up-oslogin)
  and register an expiring public SSH key in OS Login. Operators outside the organization
  also need `roles/compute.osLoginExternalUser` on the organization. Grant the deployer
  subnet read access for the private address range check. No VM service account,
  external IP or metadata SSH key is required.
- **Kubernetes:** Leave `10.88.0.0/20` (Pods), `10.88.16.0/24` (Services) and
  `172.16.0.0/28` (control plane) unused across connected networks. Let GKE
  manage the subnet secondary ranges and required firewall rules. Provide a
  dedicated node service account with `roles/container.defaultNodeServiceAccount`
  in this project and let the deployer act as it. Arrange cluster administration
  rights, `kubectl`, `gke-gcloud-auth-plugin` and authenticated access to an
  existing private image registry. [Dataplane V2](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/dataplane-v2)
  enforces NetworkPolicy; don't add the separate NetworkPolicy switch.

## Review and create

Start in `examples/gcp` in a **fresh private checkout** on encrypted storage,
with a new empty state. Protect local state, backups and saved plans. Keep the
checkout, provider lock and operator directory for teardown; never switch modes
or sites in place. Stop on any error or mismatch.

```bash
umask 077
record=$(mktemp -d "$HOME/hydra-gcp.XXXXXXXX")
vars="$record/site.tfvars.json"
cp vm.tfvars.json "$vars"  # or kubernetes.tfvars.json, not both
```

Edit the copy, replacing the example site details. Confirm the identities,
project, zone, routes, costs and that the plan only **adds** the chosen resources.

```bash
project=$(jq -er .site.project "$vars")
zone=$(jq -er .site.zone "$vars")
gcloud auth list --filter=status:ACTIVE
gcloud projects describe "$project" --format='table(projectId,projectNumber,name)'
tofu init
tofu plan -var-file="$vars" -out="$record/create.tfplan"
tofu show "$record/create.tfplan"
```

Only after approval: `tofu apply "$record/create.tfplan"`. This creates
infrastructure only. Check effective access before installing Hydra.

### Compute Engine

`tofu output -json hosts` gives the controller and worker private IPv4s. Verify
both against the project inventory and verify SSH host fingerprints out of band.
Use the OS Login username and key from your `/32`; confirm `sudo` on both Ubuntu
24.04 amd64 machines. Check that the only allowed ingress is admin SSH (TCP 22),
controller → worker TCP 18060/18070 and worker → controller TCP 18075. Priority
1 denies other IPv4 ingress to both tags after these priority-0 exceptions.

Follow [Virtual machines](../../docs/portable.md#virtual-machines), including the
multi-user Nix daemon prerequisite on both machines. Keep port 3003 on controller
loopback; use only an SSH tunnel, with `os_user` set to your OS Login username:

```bash
controller=$(tofu output -json hosts | jq -er .controller)
ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:3003:127.0.0.1:3003 "${os_user:?Set OS Login username}@$controller"
```

### GKE Standard

From the authorized `/32`, use a fresh kubeconfig and the private IP endpoint.
Confirm the returned name, project, zone, endpoint and context match the reviewed
cluster before any writes. GKE also permits required cluster-internal access;
only [API server health checks](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/hardening-your-cluster#restrict-anon-access)
allow anonymous requests on the private endpoint.

```bash
cluster=$(tofu output -raw cluster)
context="gke_${project}_${zone}_${cluster}"
export KUBECONFIG="$record/kubeconfig"
gcloud container clusters describe "$cluster" --project="$project" --zone="$zone" \
  --format='yaml(name,location,controlPlaneEndpointsConfig,privateClusterConfig)'
gcloud container clusters get-credentials "$cluster" --project="$project" --zone="$zone" --internal-ip
kubectl --context "$context" config view --minify
kubectl --context "$context" auth whoami
kubectl --context "$context" get nodes -o wide -L kubernetes.io/os,kubernetes.io/arch
```

Stop on mismatch. Require two Ready, schedulable Linux amd64 nodes without external
IPs. Follow [Kubernetes](../../docs/portable.md#kubernetes) with this explicit
context, including private registry pull authentication. Don't expose a Service
externally.

## Retire

With separate approval, stop submissions, settle outstanding work, preserve data
and remove the installation per the linked guide while access still works.
Recheck account, project, zone, state, inputs and (for GKE) context. Cluster deletion
protection is off; destruction loses boot disks and can destroy application data.

```bash
tofu plan -destroy -var-file="$vars" -out="$record/destroy.tfplan"
tofu show "$record/destroy.tfplan"
```

After review, `tofu apply "$record/destroy.tfplan"`. Check for residual disks,
addresses and charges; retire temporary access and kubeconfig. The pre-existing
VPC, NAT, identities and registry are outside this state and may still incur costs.
