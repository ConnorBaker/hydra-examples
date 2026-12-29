# The frozen gateway and reconciliation files plus the independent transport
# contract check both routes. Mutate the same historical inputs through the
# packaged renderer: no second hand-built journal or successor configuration.
{
  lib,
  base,
  rejected,
}:
let
  inherit (base) renderer;
  inherit (base.paired) receiptA receiptB;
  inherit (base.shared) inputs;
  paired = import renderer { inherit lib; };
  shared = import renderer {
    inherit lib;
    sharedEvaluation = true;
  };
  primary = receiptA.managedWarmQueue.rule.authority;
  sources = {
    a.source = "a.nix";
    b.source = "b.nix";
  };
  args = inputs // {
    inherit sources;
  };
  # Even mutually consistent receipts cannot authorize a different placement
  # or capacity. Check the direct fleetConfigs API, not just installation.
  checkSchedule =
    site: valid:
    let
      schedule = patch: (site.fleetConfigs (lib.recursiveUpdate valid patch))."shared-schedule.json";
      q = receiptA.managedWarmQueue;
      inherit (q.rule) placements;
      stale.managedWarmQueue.rule.placements = lib.reverseList placements;
      short.managedWarmQueue.destination.resourceLimits = lib.take 1 q.destination.resourceLimits;
      inherit (schedule { }) routes;
    in
    map (r: r.host) routes == map (p: site.dnsHost p.id) placements
    && map (r: r.claimant) routes == map (p: p.claimant) placements
    && lib.all (patch: rejected (schedule patch)) [
      {
        receiptA = stale;
        receiptB = stale;
      }
      { receiptB = stale; }
      {
        receiptA = short;
        receiptB = short;
      }
      { receiptB.managedWarmQueue.scope = "foreign"; }
    ];
  original = { inherit sources receiptA receiptB; };
  bad = patch: rejected (shared.fleetConfigs (lib.recursiveUpdate args patch));
  inherit (receiptA.managedWarmQueue) evaluator;
in
assert checkSchedule paired original && checkSchedule shared args;
assert !(shared ? safetyFingerprint) && !(paired ? safetyFingerprint) && !(paired ? pgSecret);
assert shared.fleetConfigs args == base.shared.fleet;
assert
  shared.installationFingerprint inputs != shared.installationFingerprint (
    inputs
    // {
      authorities = [
        primary
        "hydra-journal-v1:${lib.concatStrings (lib.replicate 64 "c")}"
      ];
    }
  );
assert rejected (shared.installationFingerprint (removeAttrs inputs [ "authorities" ]));
assert rejected (paired.fleetConfigs args);
assert lib.all (authorities: bad { inherit authorities; }) [
  null
  (lib.replicate 2 primary)
  (lib.reverseList inputs.authorities)
  [
    primary
    ""
  ]
];
assert bad { inherit receiptB; } && bad { receiptB.host = receiptB.host; };
lib.all (patch: bad { receiptB.managedWarmQueue = patch; }) [
  { evaluator.realizationOrigin = evaluator.evaluationOrigin; }
  { rule.profile = "lane-a"; }
  { evaluator.invocationRange.owner = "lane-a"; }
  { evaluator.invocationRange.ranges = [ ]; }
  { evaluator.ledgerHistory = evaluator.ledgerHistory; }
  { evaluator.ledger.service = "ledger_a"; }
]
