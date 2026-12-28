# Scaling a new AKS or GKE fleet

Use the [grouped Kubernetes profile](cloud-fleet.md), not the two-host demo.
Choose capacity, routing and staging **before** bootstrap. Do not change the
roster, pool identities or listener profile of an existing fleet.

By default `steady` (ID 1, regular) and `burst` (ID 2, Spot) each have two
cold slots, zero idle nodes and a two-node cap **across both zones**. For
example, to plan seven slots with two warm workers and listener growth, add
these fields **inside `site`** in your private Kubernetes input:

```json
{
  "builder_pools": {
    "steady": {"worker_slots": 4, "min_nodes": 2, "max_nodes": 3, "warm_workers": 1},
    "burst":  {"worker_slots": 3, "min_nodes": 0, "max_nodes": 2, "warm_workers": 1}
  },
  "control_cpu_targets": {"coordinator": 40, "gateway": 75, "highs": 90},
  "listener_cpu_targets": {"eval-a": 55, "eval-b": 70}
}
```

- Set both pools or omit the map. Choose `1 <= max_nodes <= worker_slots`
  and at most 32 slots combined. Set `min_nodes` and `warm_workers` per
  pool, not via the VM settings. Both are integers from zero through
  `max_nodes`. GKE needs one node of startup headroom for an odd `min_nodes`.
  Leave room for at least
  one cold worker if there are any cold slots. Hydra keeps the first
  `warm_workers` **Pods** ready; the cloud autoscaler manages **nodes**.
  Workers require separate hosts. Neither Spot nor a floor guarantees supply.
- Review `builder_budget` in the plan. Per capacity type, expect
  `idle_nodes = max(min_nodes, warm_workers)` once settled. Here that is
  two regular and one Spot node, with caps of three and two respectively
  (384 + 256 GiB of boot disks). This excludes service and system nodes,
  upgrades, managed services and persistent data. Verify the actual baseline
  before smoke testing; investigate pending Pods or excess nodes.
- Control targets default to coordinator 75, gateway 65 and highs 70. Supply
  all three to override. Targets are integer percentages of requested Pod CPU
  (40–90); check metrics and `ScalingActive` on each HPA. Controls scale 2–3.
  Listeners stay at two **per journal** unless both targets are set, then
  grow to three without automatic downscale. Growth requires independent
  HTTPS staging: pass `--staging-cache-url` and `--staging-public-key` to
  `install`. Verify reachability, signatures and trust separately; the
  [installer](../scripts/deploy-eks-fleet.sh) checks inputs, not availability.

## Loss of a service zone and maintenance

Budget **each** service node for at least 20 vCPU, 40 GiB and 32 application
Pods. At control ceilings, counting one surge and one terminating Pod per
rolling Deployment, allow 13,250m CPU and 24,192 MiB for up to 27 service
Pods (25 with growing listeners and external staging). Add four
[TLS Pods](cloud-ingress.md) including overlap (1,000m, 2,048 MiB) and the
[system reserve](../examples/eks-fleet/control-capacity.json) of 2,400m
and 6,144 MiB. Check actual allocatable resources, Pod IPs, DaemonSets,
terminating Pods and placement on the survivor; requests aren't usage limits.
Never count builder nodes as service capacity.

Listener disruption budgets forbid voluntary eviction, so a drain can block.
Schedule maintenance while supported. Fence submissions, retries and new
starts, reconcile outstanding work and independently establish producer
quiescence before any replacement. Preserve the original journals, receipts,
profiles, release and recovery evidence. Don't force a drain, relax the PDB
or infer termination from node loss. Plan replacements separately; verify
placement, metrics, recovery and both lanes before reopening.
