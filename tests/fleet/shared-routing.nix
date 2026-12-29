# Exercise the API using the independent, pre-sharing receipt fixtures. A
# compatibility renderer cannot consume a shared record, or vice versa.
{
  lib,
  groupedPostgres,
  groupedKubernetes,
  receiptA,
  receiptB,
}:
let
  renderer =
    sharedEvaluation:
    import ../../examples/eks-fleet/manifests.nix {
      inherit
        lib
        groupedPostgres
        groupedKubernetes
        sharedEvaluation
        ;
    };
  shared = renderer true;
  paired = renderer false;
  rejected = v: !(builtins.tryEval (builtins.deepSeq v true)).success;
  primary = receiptA.managedWarmQueue.rule.authority;
  backup = receiptB.managedWarmQueue.rule.authority;
  other = "hydra-journal-v1:${lib.concatStrings (lib.replicate 64 "c")}";
  endpoint = r: { inherit (r) host port; };
  # Apply just the observed listener and distinct origins to the historical
  # receipts. Their original pool names are not the fresh installation's.
  observed =
    (import ../contracts/observations.nix {
      inherit lib;
      shared = true;
      ec2 = false;
    }).boot;
  inputs = {
    inherit receiptA;
    inherit (observed) authorities;
    receiptB = lib.recursiveUpdate receiptB {
      inherit (observed.receipt_b) host port;
      managedWarmQueue = {
        rule.authority = observed.receipt_b.managedWarmQueue.rule.authority;
        evaluator = {
          inherit (observed.receipt_b.managedWarmQueue.evaluator) evaluationOrigin realizationOrigin;
        };
      };
    };
  };
  sources = {
    a.source = "a.nix";
    b.source = "b.nix";
  };
  args = inputs // {
    inherit sources;
  };
  boot = shared.bootstrapConfig { inherit sources; };
  fleet = shared.fleetConfigs args;
  members = fleet."gateway.json".remote.managedWarmQueues;
  successor = endpoint receiptB // {
    authority = backup;
    maxConcurrent = 2;
  };
  pairedArgs = { inherit sources receiptA receiptB; };
  original = paired.fleetConfigs pairedArgs;
  # Check the installed two-worker schedule in each mode. Even two mutually
  # consistent receipts cannot authorize a different placement or capacity.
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
in
assert checkSchedule paired pairedArgs && checkSchedule shared args;
assert boot.evaluationRouting == "shared-v1";
assert endpoint boot.setup_a == endpoint boot.setup_b && endpoint boot.setup_a == endpoint receiptA;
assert boot.setup_a.rule.profile != boot.setup_b.rule.profile;
assert boot.eval_a.profiles == boot.eval_b.profiles && lib.length boot.eval_a.profiles == 2;
assert
  boot.eval_a.postgresJournal.service == "journal_a"
  && boot.eval_b.postgresJournal.service == "journal_b";
assert
  shared.installationFingerprint inputs != shared.installationFingerprint (
    inputs
    // {
      authorities = [
        primary
        other
      ];
    }
  );
assert rejected (shared.installationFingerprint (removeAttrs inputs [ "authorities" ]));
assert !(shared ? safetyFingerprint) && !(paired ? safetyFingerprint) && !(paired ? pgSecret);
assert original."reconcile-b.json".managedSuccessor.authority == primary;
assert endpoint original."reconcile-b.json" == endpoint receiptB;
assert rejected (paired.fleetConfigs args);
assert
  lib.length members == 2
  && lib.all (
    member:
    let
      route = member.remote.evaluator;
      recConfig = fleet."reconcile-${member.jobset}.json";
    in
    endpoint route == endpoint receiptA
    && route.authority == primary
    && endpoint recConfig == endpoint receiptA
    && member.managedSuccessor == successor
    && recConfig.managedSuccessor == successor
    &&
      member.remote.profiles == [
        {
          project = "demo";
          inherit (member) jobset;
          profile = "lane-${member.jobset}";
        }
      ]
  ) members;
assert lib.all (bad: rejected (shared.fleetConfigs (lib.recursiveUpdate args bad))) [
  { inherit receiptB; }
  { authorities = null; }
  {
    authorities = [
      primary
      primary
    ];
  }
  {
    authorities = [
      backup
      primary
    ];
  }
  {
    authorities = [
      primary
      ""
    ];
  }
  { receiptB.host = receiptB.host; }
  {
    receiptB.managedWarmQueue.evaluator.realizationOrigin =
      receiptA.managedWarmQueue.evaluator.evaluationOrigin;
  }
  { receiptB.managedWarmQueue.rule.profile = "lane-a"; }
  { receiptB.managedWarmQueue.evaluator.invocationRange.owner = "lane-a"; }
  { receiptB.managedWarmQueue.evaluator.invocationRange.ranges = [ ]; }
  {
    receiptB.managedWarmQueue.evaluator.ledgerHistory =
      receiptA.managedWarmQueue.evaluator.ledgerHistory;
  }
  { receiptB.managedWarmQueue.evaluator.ledger.service = "ledger_a"; }
];
true
