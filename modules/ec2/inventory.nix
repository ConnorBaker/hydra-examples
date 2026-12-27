# Join real OpenTofu deployment output to the grouped Hydra model. This is
# an inventory, NOT an authenticated worker registration or installation.
{
  lib,
  deployment,
}:
let
  inherit (deployment) profile nodes region;
  pools = deployment.static_fleet;
  sharedEvaluation = deployment.shared_evaluation or false;
  patroni = profile == "nixos-ha";
  names = builtins.attrNames;
  hosts = builtins.attrValues nodes;
  indices = count: lib.range 1 count;
  countIn =
    role: max:
    let
      n = pools.${role}.count;
    in
    builtins.isInt n && n >= 2 && n <= max;
  # Persisted IDs follow the slot number, not lexical order (worker10 sorts
  # before worker2), the provider's instance ID, the address or AZ.
  demo = import ../hydra/demo.nix;
  slot =
    i: if i <= 2 then builtins.elemAt demo.placementOrder (i - 1) else "slot-worker${toString i}";
  spec = demo // {
    placementOrder = map slot (indices pools.worker.count);
    slots =
      demo.slots
      // builtins.listToAttrs (
        map (
          i:
          lib.nameValuePair (slot i) {
            claimant = toString (18 + i);
            operation = toString (80 + i);
          }
        ) (lib.range 3 pools.worker.count)
      );
  };
  groupedPostgres = ../hydra/grouped;
  journalSlots = (import groupedPostgres).journalSlots { inherit lib spec sharedEvaluation; };
  # Reconcile requested sizes against actual role membership. Never accept a
  # truncated inventory as a request to provision a smaller worker group.
  roles = lib.mapAttrs (_: pool: pool.count) pools // lib.optionalAttrs patroni { database = 3; };
  expected = builtins.listToAttrs (
    lib.concatLists (
      lib.mapAttrsToList (
        role: count:
        map (
          i:
          lib.nameValuePair "${if role == "database" then "db" else role}${toString i}" (
            {
              inherit role;
            }
            // lib.optionalAttrs (role == "evaluator") {
              # Odd and even listeners share A and B respectively. Increasing
              # the listener count must never extend the journal roster.
              lane = builtins.elemAt journalSlots (lib.mod (i - 1) 2);
            }
            // lib.optionalAttrs (role == "worker") { slot = slot i; }
          )
        ) (indices count)
      ) roles
    )
  );
  distinct = xs: lib.length (lib.unique xs) == lib.length xs;
  # One private /24 per AZ in the network module. Check the correspondence
  # across roles, not only the spread of each role independently.
  subnet = h: builtins.elemAt (lib.splitString "." h.ip) 2;
  zoneCount = if patroni then 3 else 2;
  valid =
    name: h:
    builtins.intersectAttrs {
      role = null;
      lane = null;
      slot = null;
    } h == expected.${name}
    && builtins.match "i-[0-9a-f]{17}" h.instance_id != null
    && builtins.match "vol-[0-9a-f]{17}" h.root_volume != null
    && builtins.match "10\\.42\\.[012]\\.[1-9][0-9]" h.ip != null
    && builtins.match "[a-z]{2}-[a-z-]+-[0-9]+[a-z]" h.az != null
    && lib.hasPrefix region h.az
    && builtins.stringLength h.az == builtins.stringLength region + 1
    && (patroni || subnet h != "2")
    && lib.all (other: (subnet other == subnet h) == (other.az == h.az)) hosts;
  databases = lib.filterAttrs (_: h: h.role == "database") nodes;
  applications = lib.filterAttrs (_: h: h.role != "database") nodes;
  inventory = import ../nixos/fleet-inventory.nix {
    inherit
      lib
      groupedPostgres
      spec
      sharedEvaluation
      ;
    hosts = applications;
  };
  fleet = (import groupedPostgres).mkFleet (inventory.settings // { inherit lib; });
  # Populate networking.hosts on each client. A private name remains stable
  # across diskless replacement; it is never evidence of process identity.
  hostMap = lib.mapAttrs' (name: h: lib.nameValuePair h.ip [ name ]) nodes;
in
assert lib.assertMsg (
  builtins.elem profile [
    "nixos-ha"
    "managed-ec2"
  ]
  && !(deployment ? execution)
  && (deployment.static_fleet or null) != null
) "Not a grouped EC2 deployment";
# The optional HA client is a database access rule, never a fleet member.
assert lib.assertMsg (
  !(deployment ? receiver_ipv4)
  || (
    patroni
    && builtins.isString deployment.receiver_ipv4
    &&
      builtins.match "10[.]42[.][012][.]([4-9]|[1-9][0-9]|1[0-9]{2}|2[0-4][0-9]|25[0-4])" deployment.receiver_ipv4
      != null
    && deployment.receiver_ipv4 != "10.42.0.99"
    && lib.all (h: h.ip != deployment.receiver_ipv4) hosts
  )
) "Expected a dedicated usable receiver address on a private HA subnet";
assert lib.assertMsg (builtins.isBool sharedEvaluation)
  "Expected a boolean shared_evaluation setting";
assert lib.assertMsg (
  names pools == [
    "control"
    "evaluator"
    "worker"
  ]
  && countIn "control" 4
  && countIn "evaluator" 8
  && lib.mod pools.evaluator.count 2 == 0
  && countIn "worker" 32
  && names expected == names nodes
) "EC2 fleet membership mismatch";
assert lib.assertMsg (
  lib.all (name: valid name nodes.${name}) (names nodes)
  && lib.all (key: distinct (map (h: h.${key}) hosts)) [
    "ip"
    "instance_id"
    "root_volume"
  ]
  && lib.length (lib.unique (map (h: h.az) hosts)) == zoneCount
  && distinct (map (h: h.az) (builtins.attrValues databases))
) "Invalid EC2 identity, address, zone or slot";
{
  inherit
    inventory
    spec
    fleet
    databases
    hostMap
    ;
  # JSON-safe projection for review; no operator state, requests or secrets.
  summary = {
    inherit (deployment) writer;
    ami = deployment.ami or null;
    warm_workers = if patroni then pools.worker.count else deployment.warm_workers or 1;
    cache = {
      inherit region;
      bucket = deployment.cache_bucket;
    };
    inherit
      profile
      region
      hostMap
      databases
      pools
      ;
    inherit (inventory) hosts endpoints staging;
    inherit (fleet) workerPlacements realizationLimits;
  }
  // lib.optionalAttrs (deployment ? receiver_ipv4) { inherit (deployment) receiver_ipv4; }
  // lib.optionalAttrs sharedEvaluation { shared_evaluation = true; };
}
