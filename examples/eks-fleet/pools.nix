# Expand the explicit, persistent pool ID and one-based slot number, never
# the map index, into stable Hydra identities. The two namespaces leave
# room for 99 slots per pool, disjoint from the legacy demo identities.
{ lib, pools }:
let
  names = builtins.attrNames pools;
  ids = map (n: pools.${n}.id) names;
  between =
    value: lo: hi:
    builtins.isInt value && lo <= value && value <= hi;
  validPool =
    name:
    let
      p = pools.${name};
    in
    builtins.match "[a-z][a-z0-9-]{0,29}[a-z0-9]" name != null
    && between p.id 1 999
    && between p.worker_slots 1 32
    && between p.max_nodes 1 p.worker_slots
    && between p.min_nodes 0 p.max_nodes
    && between p.warm_workers 0 p.max_nodes
    # A full warm pool can never make room for another claimant.
    && (p.warm_workers < p.max_nodes || p.max_nodes == p.worker_slots);
  expand =
    pool:
    let
      p = pools.${pool};
    in
    map (
      i:
      let
        n = p.id * 100 + i;
      in
      {
        inherit pool;
        name = "worker-${pool}-${toString i}";
        warm = i <= p.warm_workers;
        slot = {
          claimant = toString (1000 + n);
          operation = toString (1000000 + n);
        };
      }
    ) (lib.range 1 p.worker_slots);
  rows = lib.concatMap expand (builtins.sort (a: b: pools.${a}.id < pools.${b}.id) names);
  byName = f: builtins.listToAttrs (map (r: lib.nameValuePair r.name (f r)) rows);
in
assert lib.assertMsg (
  lib.all validPool names && lib.unique ids == ids
) "Invalid builder pool or duplicate pool ID";
# The grouped protocol accepts a singleton. Deployment redundancy is a
# separate requirement enforced by the OpenTofu root and installer.
assert lib.assertMsg (between (lib.length rows) 1 32) "Expected 1–32 logical workers";
{
  slots = byName (r: r.slot);
  placementOrder = map (r: r.name) rows;
  poolFor = byName (r: r.pool);
  baseline = map (r: r.name) (builtins.filter (r: r.warm) rows);
}
