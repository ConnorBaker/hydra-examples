# Regional GKE Standard (`kubernetes` only)

Use a fresh, dedicated project. [Workload Identity](https://docs.cloud.google.com/kubernetes-engine/docs/concepts/workload-identity#identity_sameness)
trusts identically named namespace/service-account pairs across project clusters.
Restrict cluster creation, admin, Pod and service-account access accordingly.
Enable Kubernetes Engine, IAM, IAM Service Account Credentials, Artifact Registry,
Logging and Monitoring APIs. Allow provisioning to create and act as the node
service account and grant its project and repository roles. Don't grant cache
access to the nodes. Check inherited IAM, firewall rules and project metadata.

Use the approved same-region private admin route (TCP 443). Allow GKE to manage
firewall rules and a free `10.244.0.0/20` [Pod range](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/alias-ips).
Check routing for overlaps including connected networks, Private Google Access
and Cloud NAT for primary **and** secondary ranges. The private API uses a
subnet address. Artifact Registry is IAM-private, not a network perimeter.
Dataplane V2 enforces NetworkPolicy; allow necessary
[metadata egress](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/network-policy)
(`169.254.169.254/32`, TCP 80/8080) and access to Google APIs for cache clients.

Budget for two always-on [`e2-standard-32`](https://docs.cloud.google.com/compute/docs/general-purpose-machines#e2_machine_types)
service nodes (32 vCPU, 128 GB each), one per zone, and by default 0–2
`e2-standard-4` builders **total per pool**, not per zone. Boot disks default to 128 GiB. Also allow for the temporary bootstrap pool, surge capacity,
GKE, NAT, storage, registry, telemetry and transfer costs. Review
[custom builder pools, shapes, budgets, single-zone headroom and maintenance](../../../docs/cloud-scaling.md).
Service nodes allow 110 Pods each; builders allow 32. Their respective
[Pod blocks](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/flexible-pod-cidr)
are `/24` and `/26` so even 32 builder nodes fit the `/20` with surge room.

GKE seeds the selected zones equally: in two-zone pools an odd `min_nodes` starts one extra node
until scale-down, so leave room in `max_nodes`. Spot pools (by default `burst`) use
[ANY placement](https://docs.cloud.google.com/kubernetes-engine/docs/concepts/cluster-autoscaler)
at a zero minimum, otherwise BALANCED. Setting `burst_capacity_type = "ON_DEMAND"` uses regular nodes and BALANCED even at zero. Capacity, notice and even distribution
aren't guaranteed. Regular-channel upgrades and auto-repair
can evict Pods despite disruption budgets. Plan maintenance windows, fence
submissions, reconcile pending writes and preserve recovery evidence before
maintenance; never force a drain to clear an unresolved attempt. Cluster deletion
protection is off. Retire only after separate approval and backup.

## Verify access after provisioning

Use the original fleet `vars` (reviewed JSON) and private `record` directory
containing `deployment.json`. Require a **new** `kubeconfig` path there. Install `gke-gcloud-auth-plugin`. Use Bash, stop on
any error and compare the account, cluster, endpoints, zones and repository with
the reviewed `deployment` output before writes.

```bash
set -euo pipefail
umask 077
project=$(jq -er .site.project "${vars:?}")
region=$(jq -er .site.region "$vars")
cluster=$(jq -er .site.name "$vars")
context="gke_${project}_${region}_${cluster}"
export KUBECONFIG="${record:?}/kubeconfig"
test ! -e "$KUBECONFIG" && test ! -L "$KUBECONFIG" || exit 1
gcloud auth list --filter=status:ACTIVE
gcloud container clusters describe "$cluster" --project="$project" --region="$region" \
  --format='yaml(name,location,controlPlaneEndpointsConfig,privateClusterConfig,masterAuthorizedNetworksConfig)'
gcloud container clusters get-credentials "$cluster" --project="$project" --region="$region" --internal-ip
k=(kubectl --context "$context")
"${k[@]}" config view --minify
"${k[@]}" auth whoami
gcloud container node-pools list --cluster="$cluster" --project="$project" --region="$region" \
  --format='yaml(name,locations,config.machineType,config.diskSizeGb,config.spot,config.labels,config.taints,autoscaling)'
"${k[@]}" get nodes -o wide -L topology.kubernetes.io/zone,hydra.io/service,hydra.io/builder,kubernetes.io/arch
"${k[@]}" top nodes
```

Require private API access only, Ready Linux amd64 `service1`/`service2` nodes
in the two expected zones without external IPs and fresh metrics. Check all
configured builder pools for labels and taints even at zero nodes. Verify
`kubectl --context "$context" -n hydra-fleet top pods` and, for elastic services, HPA targets after
install. No separate node autoscaler or metrics-server installation is needed.

## Publish by digest

Grant a separate trusted publisher `roles/artifactregistry.writer` **only on
this repository**. Use `docker-credential-gcloud` on PATH with its verified
active identity. Use `control_source`, `worker_source` and `cache_source` from the
[approved amd64 archives](../../../docs/cloud-fleet.md#install-aks-or-gke) (`docker-archive:`,
`oci-archive:`, `docker-archive:` respectively). For a custom site build the
**consumer** `controller-image`, `worker-image` and `cloud-cache-image` packages. Set
`policy` to the reviewed containers policy file and `release` to a unique tag
suffix. The helper config references [short-lived authentication](https://docs.cloud.google.com/artifact-registry/docs/docker/authentication);
never pass a publisher credential to Pods or OpenTofu.

```bash
set -euo pipefail
repo="${region}-docker.pkg.dev/${project}/${cluster}/hydra"
test "$repo" = "$(jq -er .repository "$record/deployment.json")"
auth="$record/registry.json"
jq -n --arg host "${repo%%/*}" '{credHelpers:{($host):"gcloud"}}' > "$auth"
registry_cmd=(skopeo --policy "${policy:?}" --override-os linux --override-arch amd64)
"${registry_cmd[@]}" copy --dest-authfile "$auth" --digestfile "$record/control.digest" \
  "${control_source:?}" "docker://$repo:control-${release:?}"
"${registry_cmd[@]}" copy --dest-authfile "$auth" --digestfile "$record/worker.digest" \
  "${worker_source:?}" "docker://$repo:worker-$release"
"${registry_cmd[@]}" copy --dest-authfile "$auth" --digestfile "$record/cache.digest" \
  "${cache_source:?}" "docker://$repo:cache-$release"
for image in control worker cache; do
  digest=$("${registry_cmd[@]}" inspect --authfile "$auth" --format '{{.Digest}}' "docker://$repo:$image-$release")
  [[ $digest == sha256:* && $digest == "$(cat "$record/$image.digest")" ]] || exit 1
  printf '%s %s@%s\n' "$image" "$repo" "$digest"
done
```

Install with the three verified `@sha256:…` references. Tags are immutable and
nodes pull with their own repository reader role; no pull Secret is required.
