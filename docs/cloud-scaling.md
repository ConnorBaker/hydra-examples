# Sizing a new grouped Azure or Google Cloud fleet

Set capacity, routing and staging **before** [installation](cloud-fleet.md). Never resize existing fleets here or change roster, pool identities or listener profile.

## Machine and disk choices

`site.shapes` optionally sets `instance_type`, `disk_gib` or both per VM role (`managed`, `nixos-ha`) or builder pool (`kubernetes`). Only these x86-64 types (default first) and numeric root sizes of default, **256** or **512** GiB are accepted.

| Key | Azure | Google Cloud | Default GiB |
| --- | --- | --- | ---: |
| `control` | `Standard_D2s_v4`, `Standard_D4s_v4` | `n2-standard-2`, `n2-standard-4` | 40 |
| `evaluator` | `Standard_E2s_v4`, `Standard_E4s_v4` | `n2-highmem-2`, `n2-highmem-4` | 64 |
| `worker` | `Standard_F8s_v2`, `Standard_F16s_v2` | `n2-custom-8-16384`, `n2-custom-16-32768` | 200 |
| `steady`, `burst` | `Standard_D4s_v5`, `Standard_D8s_v5` | `e2-standard-4`, `e2-standard-8` | 128 |

For example, add `"shapes": {"worker": {"instance_type": "Standard_F16s_v2", "disk_gib": 512}}` inside an Azure VM `site`. Larger types double CPU and memory, **not** slots. VM defaults: 3 controls (2 vCPU / 8 GiB), 4 evaluators (2 / 16), 2 workers (8 / 16). HA adds 3 database VMs (control default, 32 GiB disk). Database servers and system/service nodes stay fixed.

Check SKU support, availability and capacity in **every** zone and [Azure](https://learn.microsoft.com/azure/virtual-machines/quotas) or [Google](https://docs.cloud.google.com/compute/resource-usage) quotas for VM count, disks, total and family vCPUs, Spot and any global limit. Include stopped workers, bootstrap, upgrade surge, disk performance, retained disks, backups, load balancing and cross-zone traffic. Match live types and disks to the plan (`deployment` includes VM disks, not types).

## AKS and GKE

`steady` (ID 1, regular) and `burst` (ID 2, Spot) each default to two cold slots and 0–2 nodes **across both zones**. For seven slots, two warm workers, larger Spot disks and listener growth, add inside the Kubernetes `site`:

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

- Specify both entries of `builder_pools` or omit it: integers `1 <= max_nodes <= worker_slots`, ≤32 slots combined; `min_nodes` and `warm_workers` each 0 through `max_nodes`. Leave room for a cold worker if any slots are cold. GKE needs startup headroom for one extra node at odd minima. Hydra keeps the first `warm_workers` **Pods** ready; the autoscaler manages **nodes**. Workers need separate hosts. Neither Spot nor floors guarantee supply.
- Check `builder_budget` by capacity type: `idle_nodes = max(min_nodes, warm_workers)` after settling. Here regular/Spot idle counts are 2/1, caps 3/2 and `max_root_gib` 384/512. Excludes system/service nodes, upgrades, managed services and persistent data. Investigate pending Pods or surplus nodes before smoke testing.
- Override all control targets together (defaults coordinator 75, gateway 65, highs 70). Use integer percentages of requested Pod CPU (40–90); verify metrics and `ScalingActive` per HPA. Controls scale 2–3. Listeners stay at two **per journal** unless both targets are set, then grow to three without automatic downscale. Growth requires independent HTTPS staging: pass `--staging-cache-url` and `--staging-public-key` to `install`. Verify reachability, signatures and trust separately; the [installer](../scripts/deploy-eks-fleet.sh) checks inputs, not availability.

## Loss of a service zone and maintenance

Reserve **each** service node for ≥20 vCPU, 40 GiB and 32 application Pods. At control ceilings including one surge and one terminating Pod per rolling Deployment, allow 13,250m CPU and 24,192 MiB for 27 service Pods (25 with growing listeners and external staging), plus four overlapping [TLS Pods](cloud-ingress.md) (1,000m, 2,048 MiB) and [system reserve](../examples/eks-fleet/control-capacity.json) (2,400m, 6,144 MiB). Check actual allocatable resources, Pod IPs, DaemonSets, terminating Pods and placement on the survivor. Requests aren't limits; builders don't count.

Listener disruption budgets forbid voluntary eviction. Schedule maintenance while supported. Before replacement fence submissions, retries and starts; reconcile outstanding work and independently establish producer quiescence. Preserve original journals, receipts, profiles, release and recovery evidence. Never force a drain, relax the PDB or infer termination from node loss. Plan replacements separately; verify placement, metrics, recovery and both lanes before reopening.
