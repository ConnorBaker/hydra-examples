{
  lib,
  spec,
  endpoints,
  routing,
}:
let
  inherit (spec) slots lanes;
  evaluationPlacement = spec.evaluationPlacement or null;
  workerNames = spec.placementOrder;
  profiles = spec.laneOrder;
  profileKeys = map (lane: "lane-${lane}") profiles;
  evaluatorNames = map (slot: "eval-${slot}") routing.slots;
  evaluatorServices = map (slot: "journal_${slot}") routing.slots;
  controlDatabases =
    lib.concatMap (lane: [
      "source_${lane}"
      "ledger_${lane}"
    ]) profiles
    ++ [ "managed" ];
  fleetDatabases = controlDatabases ++ evaluatorServices;
  roleDatabases = {
    control = controlDatabases;
    worker = [ "managed" ];
  }
  // lib.genAttrs evaluatorNames (name: [ "journal_${lib.removePrefix "eval-" name}" ]);
  invocationRanges = map (lane: {
    authority = "lane-${lane}";
    inherit (lanes.${lane}) first last;
  }) profiles;
  claimants = map (id: slots.${id}.claimant) workerNames;
  # The pinned worker is a single claimant with one execution at a time.
  # A staged expansion may reserve the resource names before admitting
  # the corresponding worker. A reserved name is not a placement.
  future = spec.reservedWorkerLimits or [ ];
  reserved = map (entry: entry.name) future;
  validName =
    id:
    builtins.isString id
    && builtins.match "[a-z][a-z0-9-]*[a-z0-9]" id != null
    && builtins.stringLength id <= 52;
  sortLimits = builtins.sort (a: b: a.name < b.name);
  realizationLimits = sortLimits (
    future
    ++ map (name: {
      inherit name;
      maximum = 1;
    }) workerNames
  );
  workerPlacements = map (id: {
    inherit id;
    worker = id;
    inherit (slots.${id}) claimant operation;
    profile = "builder";
    targetStore = "local";
    demand = [
      {
        name = id;
        units = 1;
      }
    ];
  }) workerNames;
  unique = xs: lib.length (lib.unique xs) == lib.length xs;
  exact =
    ids: attrs:
    builtins.isAttrs attrs && builtins.attrNames attrs == builtins.sort builtins.lessThan ids;
  # Canonical positive UInt64 strings. "019" must not alias claimant "19".
  validId =
    x:
    builtins.isString x
    && builtins.match "[1-9][0-9]{0,19}" x != null
    && (builtins.stringLength x < 20 || x <= "18446744073709551615");
  validIds = ids: unique ids && lib.all validId ids;
  positive = n: builtins.isInt n && n > 0;
  validLane =
    lane:
    let
      l = lanes.${lane};
    in
    positive l.first
    && positive l.last
    && l.first <= l.last
    && (routing.shared || (l.successor != lane && lanes ? ${l.successor}))
    && lib.all (
      other: lane == other || l.last < lanes.${other}.first || l.first > lanes.${other}.last
    ) profiles;
  laneLimits = lib.mapAttrs (
    _: lane:
    lane.evaluationLimits or [
      {
        name = "cpu";
        maximum = 1;
      }
    ]
  ) lanes;
  # Limits and charges are exact wire records. Nix integers already have the
  # signed 64-bit bound required by the PostgreSQL adapter.
  nonblank = value: builtins.isString value && lib.strings.trim value != "";
  validResources =
    quantity: entries:
    builtins.isList entries
    && lib.all (
      entry:
      exact [ "name" quantity ] entry
      && nonblank entry.name
      && builtins.isInt entry.${quantity}
      && entry.${quantity} >= 0
    ) entries
    && unique (map (entry: entry.name) entries);
  inherit (evaluationPlacement) demand;
  validPlacement =
    exact [ "worker" "operation" "claimant" "demand" ] evaluationPlacement
    && nonblank evaluationPlacement.worker
    && validResources "units" demand
    && demand != [ ]
    && lib.all (charge: charge.units > 0) demand;
  # One attempt must fit every lane and the empty shared pool, not necessarily
  # at the same time as another lane. Extra capacity dimensions are allowed.
  validLimits =
    limits:
    validResources "maximum" limits
    && lib.all (
      charge: lib.any (limit: charge.name == limit.name && charge.units <= limit.maximum) limits
    ) demand;
  # Retain the existing positive lane limits. A pool can additionally carry
  # zero-capacity dimensions so long as no placement charges them.
  validLaneLimits = limits: validLimits limits && lib.all (limit: limit.maximum > 0) limits;
  budget = spec.evaluationGroupBudget or null;
  validBudget =
    builtins.isAttrs budget
    && exact [ "pool" "resourceLimits" ] (removeAttrs budget [ "maxPerLane" ])
    && nonblank budget.pool
    && ((budget.maxPerLane or null) == null || positive budget.maxPerLane)
    && validLimits budget.resourceLimits;
  validEndpoint =
    e:
    exact [ "host" "port" ] e
    && builtins.isString e.host
    && lib.strings.trim e.host == e.host
    && e.host != ""
    && positive e.port
    && e.port <= 65535;
  validRoutes =
    ids: routes:
    exact ids routes
    && lib.all validEndpoint (builtins.attrValues routes)
    && unique (
      lib.mapAttrsToList (_: e: [
        e.host
        e.port
      ]) routes
    );
  validWarm = warm: unique warm && lib.all (id: slots ? ${id}) warm;
in
assert lib.assertMsg (builtins.seq routing (
  lib.all validLane profiles
)) "Invalid successor or overlapping invocation ranges";
assert lib.assertMsg (
  workerNames != [ ]
  && exact workerNames slots
  && unique (workerNames ++ reserved)
  && lib.all validName (workerNames ++ reserved)
  && lib.all (
    limit:
    builtins.attrNames limit == [
      "maximum"
      "name"
    ]
    && builtins.elem limit.maximum [
      0
      1
    ]
  ) future
) "Invalid slot IDs or placement order";
assert lib.assertMsg validPlacement "Invalid evaluation placement or demand";
assert lib.assertMsg (validIds (
  [ evaluationPlacement.claimant ] ++ claimants
)) "Invalid or duplicate claimant";
assert lib.assertMsg (validIds (
  [ evaluationPlacement.operation ] ++ map (id: slots.${id}.operation) workerNames
)) "Invalid or duplicate operation";
assert lib.assertMsg (lib.all validLaneLimits (
  builtins.attrValues laneLimits
)) "Invalid evaluation limits or demand";
assert lib.assertMsg (
  !(spec ? evaluationGroupBudget) || validBudget
) "Invalid evaluation group budget or insufficient capacity";
assert lib.assertMsg (
  validRoutes routing.slots endpoints.evaluators
  && validRoutes workerNames endpoints.workers
  && validEndpoint endpoints.planner
) "Missing, duplicate or invalid fleet route";
{
  inherit
    workerNames
    profiles
    profileKeys
    evaluatorNames
    evaluatorServices
    fleetDatabases
    roleDatabases
    invocationRanges
    claimants
    realizationLimits
    workerPlacements
    validWarm
    slots
    exact
    ;
  # Native setup sorts limits before writing the binding and the receipt.
  evaluationLimits = lib.mapAttrs (_: sortLimits) laneLimits;
}
