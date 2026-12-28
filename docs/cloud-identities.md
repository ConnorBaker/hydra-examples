# Pin the grouped VM identities

For a **fresh, separately approved** [VM deployment](cloud-fleet.md) only.
Keep ingress and delivery closed. Exclude concurrent administration, automatic
power changes and replacement throughout collection, admission and power
operations. A read followed by a power request is **not** an atomic comparison.
Use a trusted noninteractive CLI profile for the intended public cloud.

For **every** role, including HA databases, reconcile `deployment.json` with
the reviewed plan, independent creation records and the provider's current
observations. Check both sides of the boot attachment, the image build,
VM ID, private IP, zone and a separately authenticated SSH host key. Only
workers may have a service identity: exactly `cache.writer`, never the reader.
No extra disks. Do not infer continuity from an address, resource name or
path. Keep the independent evidence and pinned deployment outside Git.

## Azure: add `nodes.<name>.disk_id` once

Follow the [Azure VM checks](../examples/azure/fleet/vm.md). In addition to
VM, instance-view and NIC reads, grant the operator and managed supervisors
`Microsoft.Compute/disks/read` on these OS disks. This is not disk export
or write access. The [VM](https://learn.microsoft.com/rest/api/compute/virtual-machines/get)
must have exactly the expected user-assigned client ID on workers, and no
system-assigned identity anywhere.

The OS disk ARM ID in `root_volume` can be reused. Collect the managed disk's
[`properties.uniqueId`](https://learn.microsoft.com/rest/api/compute/disks/get?view=rest-compute-2024-03-02)
from ARM, **not** the filesystem UUID or the VM ID. In Bash, set `record` to
the private absolute directory holding the original output, and `subscription`
to the independently approved lowercase subscription UUID. Review all paths
first. Use a new directory; do not overwrite earlier evidence.

```bash
set -euo pipefail
umask 077
raw=${record:?}/deployment.json
d=$record/azure-disks
mkdir -m 700 "$d"
jq -er --arg sub "${subscription:?}" '
  select(.provider == "azure" and .account == $sub and .ingress == false)
  | .nodes[] | .root_volume
  | if test("^/subscriptions/" + $sub + "/resourceGroups/[A-Za-z0-9_.-]+/providers/Microsoft[.]Compute/disks/[A-Za-z0-9_.-]+$")
    then . else error("invalid OS disk path") end' "$raw" > "$d/paths"
while IFS= read -r disk; do
  az rest --method get --subscription "$subscription" --only-show-errors \
    --url "https://management.azure.com${disk}?api-version=2024-03-02" \
    --query '{id:id,owner:managedBy,others:managedByExtended,uniqueId:properties.uniqueId}' \
    --output json </dev/null
done < "$d/paths" > "$d/observations.json"
jq -s . "$d/observations.json"
```

**Stop for independent review.** Match each GUID, disk and owner against
creation evidence; never refresh these pins on a retry. Only after approval,
join by disk ID, not by output order, in the same shell:

```bash
set -C
jq -e --slurpfile disks "$d/observations.json" '
  def lower: ascii_downcase;
  select((.nodes | length) > 0 and (.nodes | length) == ($disks | length))
  | .nodes[] |= (
      . as $vm
      | [$disks[] | select((.id | lower) == ($vm.root_volume | lower))]
      | if length == 1 and ($vm | has("disk_id") | not)
           and (.[0].owner | lower) == ($vm.resource | lower)
           and (.[0].others // [] | length) == 0
           and (.[0].uniqueId | lower | test("^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"))
        then $vm + {disk_id: (.[0].uniqueId | lower)}
        else error("missing, ambiguous or mismatched OS disk") end)
  | select(([.nodes[].disk_id] | unique | length) == (.nodes | length))' \
  "$raw" > "$record/pinned.json"
```

Use **only a successfully generated, reviewed** `pinned.json` as the Azure
VM deployment input for Nix and the operator. Retain `deployment.json` too;
a later OpenTofu output cannot substitute for the installation's pins.

## Google Cloud: verify the computed IDs

Use the [Compute Engine checks](../examples/gcp/fleet/vm.md) with read access
to the [instances](https://cloud.google.com/compute/docs/reference/rest/v1/instances)
and [disks](https://cloud.google.com/compute/docs/reference/rest/v1/disks).
Compare every `nodes.<name>.disk_id` and `source_image_id` with the disk's
`id` and `sourceImageId` respectively. Keep these and `instance_id` as
**decimal strings**, not JSON numbers. Require the same approved image ID
on all nodes and only the writer email on workers. Use the verified
`deployment.json` unchanged.

Missing or conflicting evidence on either cloud means stop and investigate,
not re-enrolment. Neither a stopped VM nor an identity mismatch proves loss.

## Read-only loss preflight

As on [EC2](ec2.md#termination-evidence), this is an evidence check, **not** a deletion command, release, replan or proof of physical termination. Stop new work, capacity changes, name reuse, restarts and disk recovery. Authenticate the original positive, idle `admissions[workerName]` object from before dispatch, including its exact invocation, route, disk and provider ID. Without it leave the charge intact. Later automatic registrations may not have this evidence.

On the original installer, retain this individual object as `binding` and the separately authenticated evidence below as `evidence` (private absolute paths, owner-only regular files). Trust the original provider source, not JSON from the worker. Confirm timestamps, ordering, outcome, absence of competing requests, and the assignment independently. These files are not self-authenticating.

- **Google:** the complete, verified [zonal operation](https://docs.cloud.google.com/compute/docs/reference/rest/v1/zoneOperations/get) for an independently authorized deletion. Fetch with `gcloud compute operations describe "$operation" --project="$project" --zone="$zone" --format=json`. Match the permanent numeric `targetId`, instance URL, operation self-link, `operationType=delete`, `DONE` and no error. A VM in `TERMINATED` state is merely stopped.
- **Azure:** [Activity Log](https://learn.microsoft.com/azure/azure-monitor/fundamentals/activity-log-schema) identifies a **reusable path**, not `vmId`. Supply one object with `before` and `event`. `before` must be an independently retained record made under an exclusive management fence immediately before the [approved deletion](https://learn.microsoft.com/rest/api/compute/virtual-machines/delete), with `id` (ARM VM path), `vmId`, `diskId` (OS disk `uniqueId`) and that request's fresh lowercase UUID `clientRequestId`. `event` must be the corresponding complete administrative REST log event, with the same request ID in `httpRequest`, original subscription and VM path, successful delete and `subStatus.value=OK`. Deallocation, acceptance, already absent, and missing event fields do not qualify. Never reconstruct `before` from a later event. If the provider does not report these fields or concurrent replacement cannot be excluded, stop.

Restore the verified writer forward and the [VM operator function](cloud-fleet.md#install-grouped-vms), then run `fleet check-loss "$binding" "$evidence"`. It compares the pinned machine, a live read-only Hydra inspection and the evidence. A positive result identifies only the matching deletion record and charged, unreachable actor. Never automate retirement based on it. On any uncertainty preserve the original charge, disks, receipts, witnesses and provider audit trail.
