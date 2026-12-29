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
  authorities = [
    primary
    backup
  ];
  other = "hydra-journal-v1:${lib.concatStrings (lib.replicate 64 "c")}";
  endpoint = r: { inherit (r) host port; };
  b = lib.recursiveUpdate receiptB (
    endpoint receiptA
    // {
      managedWarmQueue = {
        rule.authority = primary;
        evaluator = {
          evaluationOrigin = lib.concatStrings (lib.replicate 64 "5");
          realizationOrigin = lib.concatStrings (lib.replicate 64 "6");
        };
      };
    }
  );
  inputs = {
    inherit receiptA authorities;
    receiptB = b;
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
  # Pure rendering proof: a third source needs its own history and range,
  # not an evaluator service, database login or a third authority. This is
  # intentionally not a claim that the two-jobset installers provision it.
  demo = (import groupedPostgres).exampleSpec;
  catalogs =
    lastStart:
    demo
    // {
      laneOrder = [
        "a"
        "b"
        "more"
      ];
      lanes = lib.mapAttrs (_: l: removeAttrs l [ "successor" ]) (
        demo.lanes
        // {
          more = demo.lanes.a // {
            first = lastStart;
            last = 3000;
          };
        }
      );
    };
  model =
    lastStart:
    (import groupedPostgres).mkFleet {
      inherit lib;
      elastic = true;
      sharedEvaluation = true;
      spec = catalogs lastStart;
      serviceFile = receiptA.managedWarmQueue.evaluator.ledger.serviceFile;
      endpoints = {
        evaluators = {
          a = endpoint receiptA;
          b = endpoint receiptB;
        };
        workers = lib.genAttrs demo.placementOrder (host: {
          inherit host;
          port = 20070;
        });
        planner = {
          host = "planner";
          port = 50080;
        };
      };
    };
  three = model 2001;
  extraSources = sources // {
    more.source = "third.nix";
  };
  templates = three.bootstrapConfig { sources = extraSources; };
  threeReceipts =
    lib.mapAttrs
      (
        lane: r:
        let
          setup = templates."setup_${lane}";
        in
        lib.recursiveUpdate r {
          jobset = lane;
          managedWarmQueue = {
            rule = setup.rule // {
              authority = primary;
            };
            evaluator = {
              inherit (setup) invocationRange ledger;
              registry = setup.source;
            }
            // lib.optionalAttrs (lane == "more") {
              ledgerHistory = lib.concatStrings (lib.replicate 32 "f");
              evaluationOrigin = lib.concatStrings (lib.replicate 64 "7");
              realizationOrigin = lib.concatStrings (lib.replicate 64 "8");
            };
          };
        }
      )
      {
        a = receiptA;
        inherit b;
        more = b;
      };
  threeMembers =
    (three.fleetConfigs {
      inherit authorities;
      sources = extraSources;
      receipts = threeReceipts;
    })."gateway.json".remote.managedWarmQueues;
  original = paired.fleetConfigs { inherit sources receiptA receiptB; };
in
assert
  three.evaluatorNames == [
    "eval-a"
    "eval-b"
  ];
assert
  three.evaluatorServices == [
    "journal_a"
    "journal_b"
  ];
assert !(templates ? eval_more) && !(three.roleDatabases ? eval-more);
assert
  templates.eval_a.profiles == templates.eval_b.profiles && lib.length templates.eval_a.profiles == 3;
assert
  map (m: m.jobset) threeMembers == three.profiles
  && lib.all (
    m:
    m.managedSuccessor == successor
    && m.remote.evaluator.authority == primary
    && endpoint m.remote.evaluator == endpoint receiptA
  ) threeMembers;
assert rejected (model 2000).invocationRanges;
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
