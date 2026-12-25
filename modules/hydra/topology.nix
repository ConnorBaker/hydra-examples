{
  lib,
  spec,
  endpoints,
  routing,
}:
let
  inherit (spec)
    slots
    lanes
    evaluationPlacement
    ;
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
  realizationLimits = map (name: {
    inherit name;
    maximum = 1;
  }) (builtins.sort builtins.lessThan workerNames);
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
  exact = ids: attrs: builtins.attrNames attrs == builtins.sort builtins.lessThan ids;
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
  evaluationLimits = lib.mapAttrs (
    _: lane:
    lane.evaluationLimits or [
      {
        name = "cpu";
        maximum = 1;
      }
    ]
  ) lanes;
  validLimits =
    lane:
    let
      configured = evaluationLimits.${lane};
      limits = builtins.listToAttrs (map (l: lib.nameValuePair l.name l.maximum) configured);
    in
    lib.length configured == lib.length (builtins.attrNames limits)
    && lib.all positive (builtins.attrValues limits)
    && lib.all (d: positive d.units && d.units <= (limits.${d.name} or 0)) evaluationPlacement.demand;
  validEndpoint =
    e:
    builtins.isString e.host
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
assert lib.assertMsg (
  profiles != [ ] && exact profiles lanes && lib.all validLane profiles
) "Invalid lanes, successor or overlapping invocation ranges";
assert lib.assertMsg (
  workerNames != [ ]
  && exact workerNames slots
  && lib.all (
    id: builtins.match "[a-z][a-z0-9-]*[a-z0-9]" id != null && builtins.stringLength id <= 52
  ) workerNames
) "Invalid slot IDs or placement order";
assert lib.assertMsg (validIds (
  [ evaluationPlacement.claimant ] ++ claimants
)) "Invalid or duplicate claimant";
assert lib.assertMsg (validIds (
  [ evaluationPlacement.operation ] ++ map (id: slots.${id}.operation) workerNames
)) "Invalid or duplicate operation";
assert lib.assertMsg (
  lib.all validLimits profiles
  && evaluationPlacement.demand != [ ]
  && unique (map (d: d.name) evaluationPlacement.demand)
) "Invalid evaluation limits or demand";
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
    evaluationLimits
    realizationLimits
    workerPlacements
    validWarm
    slots
    exact
    ;
}
