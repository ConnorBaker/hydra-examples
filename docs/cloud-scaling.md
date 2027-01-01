# Sizing a new grouped Azure or Google Cloud fleet

Set capacity, routing and staging **before** [installation](cloud-fleet.md). Never resize existing fleets here or change roster, pool identities or listener profile.

## Machine and disk choices

`site.shapes` optionally sets `instance_type`, `disk_gib` or both per VM role (`managed`, `nixos-ha`) or builder pool (`kubernetes`). Only these x86-64 types (default first) and numeric root sizes of default, **256** or **512** GiB are accepted.

| Key | Azure | Google Cloud | Default GiB |
| --- | --- | --- | ---: |
| `control` | `Standard_D2s_v4`, `Standard_D4s_v4` | `n2-standard-2`, `n2-standard-4` | 40 |
| `evaluator` | `Standard_E2s_v4`, `Standard_E4s_v4` | `n2-highmem-2`, `n2-highmem-4` | 64 |
| `worker` | `Standard_F8s_v2`, `Standard_F16s_v2` | `n2-custom-8-16384`, `n2-custom-16-32768` | 200 |
| Kubernetes builder pool | `Standard_D4s_v5`, `Standard_D8s_v5` | `e2-standard-4`, `e2-standard-8` | 128 |

For example, add `"shapes": {"worker": {"instance_type": "Standard_F16s_v2", "disk_gib": 512}}` inside an Azure VM `site`. Larger types double CPU and memory, **not** slots. VM defaults: 3 controls (2 vCPU / 8 GiB), 4 evaluators (2 / 16), 2 workers (8 / 16). HA adds 3 database VMs (control default, 32 GiB disk). Database servers and system/service nodes stay fixed.

Check SKU support, availability and capacity in **every** zone and [Azure](https://learn.microsoft.com/azure/virtual-machines/quotas) or [Google](https://docs.cloud.google.com/compute/resource-usage) quotas for VM count, disks, total and family vCPUs, Spot and any global limit. Include stopped workers, bootstrap, upgrade surge, disk performance, retained disks, backups, load balancing and cross-zone traffic. Match live types and disks to the plan (`deployment` includes VM disks, not types).

## AKS and GKE

`steady` (ID 1, always regular) and `burst` (ID 2, Spot by default) each default to two cold slots and 0–2 nodes **across both zones**. For new Kubernetes sites:

- Set `site.burst_capacity_type` to `ON_DEMAND` instead of `SPOT` for two regular pools. Names, IDs and `hydra.io/builder` labels and taints stay the same. Expect no native Spot taint on AKS and `BALANCED` placement on GKE. The Spot budget is then all zeros; check combined regular quotas.
- Set `site.fixed_services` to `true` (default `false`) for fixed service replicas without Hydra HPAs. Omit **both** CPU target maps; both deployment fields will be null. Service nodes and builder autoscaling are unchanged. As on fixed EKS, this gives **one listener per journal**, two replicas per stateless service and no listener disruption budget. A single listener failure can interrupt evaluation. The chart prefers zone spread rather than requiring it. Keep the cluster dedicated: verify every builder pool has its `hydra.io/builder` `NoSchedule` taint (and AKS system nodes accept only critical add-ons). Permit no additional untainted pools. Check the actual service Pod placements before admitting work.

For example, `"fixed_services": true, "burst_capacity_type": "ON_DEMAND"` inside a new Kubernetes `site` keeps four cold slots with a regular ceiling of four nodes and 512 GiB of builder disks at default sizes. These choices are stored at installation. Changing a node pool can replace machines **before** an operator can reject the changed settings. Never change profiles in place.

For seven slots, two warm workers, larger Spot disks and listener growth, add inside the Kubernetes `site`:

```json
{
  "shapes": {"burst": {"disk_gib": 256}},
  "builder_pools": {
    "steady": {"worker_slots": 4, "min_nodes": 2, "max_nodes": 3, "warm_workers": 1},
    "burst":  {"worker_slots": 3, "min_nodes": 0, "max_nodes": 2, "warm_workers": 1}
  },
  "control_cpu_targets": {"coordinator": 40, "gateway": 75, "highs": 90},
  "listener_cpu_targets": {"eval-a": 55, "eval-b": 70}
}
```

- Specify both entries of `builder_pools` or omit it: integers `1 <= max_nodes <= worker_slots`, ≤32 slots combined; `min_nodes` and `warm_workers` each 0 through `max_nodes`. Leave room for a cold worker if any slots are cold. GKE needs startup headroom for one extra node at odd minima in two-zone pools. Hydra keeps the first `warm_workers` **Pods** ready; the autoscaler manages **nodes**. Workers need separate hosts. Neither Spot nor floors guarantee supply.
- Check `builder_budget` by capacity type: `idle_nodes` sums `max(min_nodes, warm_workers)` per pool after settling. Here regular/Spot idle counts are 2/1, caps 3/2 and `max_root_gib` 384/512. Excludes system/service nodes, upgrades, managed services and persistent data. Investigate pending Pods or surplus nodes before smoke testing.
- For elastic services, override all control targets together (defaults coordinator 75, gateway 65, highs 70). Use integer percentages of requested Pod CPU (40–90); verify metrics and `ScalingActive` per HPA. Controls scale 2–3. Listeners stay at two **per journal** unless both targets are set, then grow to three without automatic downscale. Growth requires independent HTTPS staging: pass `--staging-cache-url` and `--staging-public-key` to `install`. For a [custom workload](consumer.md#site-handoff) stage the exact two signed input derivation closures selected from the consumer’s x86_64 sources, not the stock inputs or built outputs. Keep the staging key independent of the artifact signer. Verify reachability, signatures and trust separately; the [installer](../scripts/deploy-eks-fleet.sh) checks inputs, not availability.

### Custom builder pools

For a **fresh Kubernetes** installation, `site.custom_builder_pools` replaces both `site.builder_pools` and `site.burst_capacity_type`. Keep the same `shapes` and service options. For example, to place larger Spot disks only in the second zone:

```json
{
  "shapes": {"accel": {"disk_gib": 256}},
  "custom_builder_pools": {
    "core":  {"id": 17, "capacity_type": "ON_DEMAND", "worker_slots": 4, "min_nodes": 2, "max_nodes": 3, "warm_workers": 1},
    "accel": {"id": 31, "capacity_type": "SPOT", "worker_slots": 2, "min_nodes": 1, "max_nodes": 1, "warm_workers": 0, "zone_indexes": [1]}
  }
}
```

- Pool keys become node pool names, builder labels and taints. Start with a lowercase letter. Use 2–12 lowercase letters or digits on AKS; GKE allows 2–31 characters including internal hyphens. Reserve `system`, `service1`, `service2` and `default-pool`; AKS also reserves `aksmanagedap`.
- Assign distinct integer IDs 1–999. The [worker roster](../examples/eks-fleet/pools.nix) uses the name and slot for `worker-<pool>-<slot>`, the ID and slot for claimant and operation identities. Map order does not matter. These are not cloud identities. Never reassign names, IDs or slots on an installation.
- Keep the same per-pool limits, ≤32 slots and ≥2 possible nodes in total. Use `ON_DEMAND` or `SPOT` with one or both distinct zero-based indexes into `site.zones` (default both). At least one regular pool must span both zones. A one-zone pool loses all capacity if that zone fails.
- The example has six slots and one warm worker. Check `deployment.builder_pools` and `worker_capacity` against the logical inventory; verify **zones, types and disks separately** in the provider plan and live pools, including pools scaled to zero. Record both before installation. Keep the private subnet, service placement and disruption rules unchanged.

## Loss of a service zone and maintenance

Reserve **each** service node for ≥20 vCPU, 40 GiB and 32 application Pods. At control ceilings including one surge and one terminating Pod per rolling Deployment, allow 13,250m CPU and 24,192 MiB for 27 service Pods (25 with growing listeners and external staging), plus four overlapping [TLS Pods](cloud-ingress.md) (1,000m, 2,048 MiB) and [system reserve](../examples/eks-fleet/control-capacity.json) (2,400m, 6,144 MiB). Check actual allocatable resources, Pod IPs, DaemonSets, terminating Pods and placement on the survivor. Requests aren't limits; builders don't count.

In elastic profiles listener disruption budgets forbid voluntary eviction. In fixed profiles there is no such protection. Schedule maintenance while supported. Before replacement fence submissions, retries and starts; reconcile outstanding work and independently establish producer quiescence. Preserve original journals, receipts, profiles, release and recovery evidence. Never force a drain, relax the PDB or infer termination from node loss. Plan replacements separately; verify placement, metrics, recovery and both lanes before reopening.
