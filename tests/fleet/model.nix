{
  hydra,
  pkgs,
  eksFleet,
  receiptA,
  receiptB,
  objects,
  smoke,
}:
let
  inherit (pkgs) lib;
  jsonFile = (pkgs.formats.json { }).generate;
  receiptFile = jsonFile "fleet-receipts.json" { receipt_a = receiptA; };
  objectFile = jsonFile "fleet-objects.json" objects;
  spec = (import groupedPostgres).exampleSpec;
  staticHosts = import ../systemd-fleet/hosts.nix;
  inherit (hydra.lib) groupedPostgres groupedKubernetes;
  inventory =
    hosts:
    import ../../modules/nixos/fleet-inventory.nix {
      inherit
        lib
        groupedPostgres
        hosts
        spec
        ;
    };
  inherit (inventory staticHosts) endpoints;
  swappedHosts = staticHosts // {
    worker1 = staticHosts.worker1 // {
      slot = "worker-b";
    };
    worker2 = staticHosts.worker2 // {
      slot = "worker-a";
    };
  };
  mk =
    overrides:
    (import groupedPostgres).mkFleet (
      {
        inherit lib spec endpoints;
        serviceFile = "/run/postgres.conf";
        elastic = false;
      }
      // overrides
    );
  fleet = mk { };
  elected = mk { scalerElection = true; };
  fixed = removeAttrs receiptA [ "reserveWhileCold" ];
  drain = elected.hostGroupConfig {
    receipt = fixed;
    drain = [ "worker-b" ];
  };
  rejected = x: !(builtins.tryEval (builtins.deepSeq x true)).success;
  demand = units: {
    evaluationPlacement.demand = [
      {
        name = "cpu";
        inherit units;
      }
    ];
  };
  badSpec = diff: rejected (mk { spec = lib.recursiveUpdate spec diff; }).workerPlacements;
  badEndpoints =
    workers:
    rejected
      (mk {
        endpoints = endpoints // {
          inherit workers;
        };
      }).workerPlacements;
  scaler =
    deploymentUids: warmWorkers: eksFleet.scalerConfig { inherit receiptA deploymentUids warmWorkers; };
  uids = {
    worker-b = "uid-b";
    worker-a = "uid-a";
  };
  swap = mk {
    spec = spec // {
      placementOrder = lib.reverseList spec.placementOrder;
    };
  };
  # The independent flake fixture predates the extraction. Check both setup
  # rules against it; fresh attachments now reserve overlap on both lanes.
  setupA = eksFleet.setupAConfig { authorityA = receiptA.managedWarmQueue.rule.authority; };
  setupB = eksFleet.setupBConfig {
    inherit receiptA;
    authorityB = receiptB.managedWarmQueue.rule.authority;
  };
  # Exercise more than two slots without implying the platform has actually
  # scaled. Neither lexicographic nor numeric sort matches this preference.
  order = [
    "slot-5"
    "slot-2"
    "slot-21"
    "slot-9"
    "slot-3"
    "slot-6"
    "slot-7"
    "slot-8"
  ];
  expanded = mk {
    spec = spec // {
      placementOrder = order;
      slots = lib.genAttrs order (name: {
        claimant = lib.removePrefix "slot-" name;
        operation = "1" + lib.removePrefix "slot-" name;
      });
    };
    endpoints = endpoints // {
      workers = lib.genAttrs (lib.reverseList order) (host: {
        inherit host;
        port = 20070;
      });
    };
  };
  withRoster =
    r:
    lib.recursiveUpdate r {
      managedWarmQueue = {
        rule.placements = expanded.workerPlacements;
        destination.resourceLimits = expanded.realizationLimits;
      };
    };
  schedule =
    a: b:
    (expanded.fleetConfigs {
      receipts = { inherit a b; };
      sources = {
        a.source = "a.nix";
        b.source = "b.nix";
      };
    })."shared-schedule.json";
  inherit (schedule (withRoster receiptA) (withRoster receiptB)) routes;
  inherit (import ../../nix/eks-renderer.nix { inherit lib groupedPostgres groupedKubernetes; })
    source
    renderer
    ;
  fixture = {
    inherit
      lib
      groupedPostgres
      groupedKubernetes
      receiptA
      receiptB
      ;
  };
in
assert (inventory swappedHosts).endpoints.workers.worker-a.host == "worker2";
assert lib.all (hosts: rejected (inventory hosts)) [
  (removeAttrs staticHosts [ "worker1" ])
  (staticHosts // { extra = staticHosts.worker2; })
  (
    staticHosts
    // {
      worker1 = staticHosts.worker1 // {
        slot = "other";
      };
    }
  )
  (staticHosts // { evaluator2 = staticHosts.evaluator1; })
  (staticHosts // { peer = staticHosts.control; })
  (
    staticHosts
    // {
      worker2 = staticHosts.worker2 // {
        az = "zone-1";
      };
    }
  )
  (
    staticHosts
    // {
      evaluator1 = staticHosts.evaluator1 // {
        az = "zone-2";
      };
    }
  )
  (
    staticHosts
    // {
      peer = staticHosts.peer // {
        slot = "worker-a";
      };
    }
  )
];
assert import ./shared-routing.nix fixture;
assert import ./pools.nix fixture;
# Keep the paired installation fingerprint stable across renderer changes.
assert
  eksFleet.installationFingerprint { inherit receiptA receiptB; }
  == "f1f378adb2924a70bc04349aa11f468d2cc6778a216cdb16633afbf0860d535e";
assert
  (elected.setup {
    lane = "a";
    authority = "journal-a";
  }).scalerElection;
assert !drain.allowReopen && drain.allowDrain && drain.quietMs > 0;
assert
  map (m: m.drainRequested) drain.members == [
    false
    true
  ];
assert map (m: m.claimant) drain.members == fleet.claimants;
assert
  map (m: m.host) drain.members == [
    "worker1"
    "worker2"
  ];
assert rejected (fleet.hostGroupConfig { receipt = fixed; });
assert lib.all (args: rejected (elected.hostGroupConfig ({ receipt = fixed; } // args))) [
  { receipt = receiptA; }
  {
    receipt = fixed // {
      scalerElection = false;
    };
  }
  { receipt = removeAttrs fixed [ "groupedManaged" ]; }
  { drain = [ "missing" ]; }
  {
    drain = [
      "worker-a"
      "worker-a"
    ];
  }
  { quietMs = 0; }
  { allowReopen = "true"; }
];
assert setupA.rule == receiptA.managedWarmQueue.rule;
assert setupB.rule == receiptB.managedWarmQueue.rule;
assert setupA.invocationRange == receiptA.managedWarmQueue.evaluator.invocationRange;
assert setupB.invocationRange == receiptB.managedWarmQueue.evaluator.invocationRange;
assert
  setupA.evaluationResourceLimits == [
    {
      name = "cpu";
      maximum = 4;
    }
  ];
assert setupB.evaluationResourceLimits == setupA.evaluationResourceLimits;
assert
  setupB.existingManaged == (
    let
      q = receiptA.managedWarmQueue;
    in
    {
      inherit (q) wireHistory scope;
      inherit (q.destination)
        evaluationOrigin
        realizationOrigin
        ledgerHistory
        pool
        resourceLimits
        ;
    }
  );
assert
  expanded.claimants == [
    "5"
    "2"
    "21"
    "9"
    "3"
    "6"
    "7"
    "8"
  ];
assert rejected (schedule receiptA receiptB);
assert rejected (schedule (withRoster receiptA) receiptB);
assert rejected (
  schedule (withRoster receiptA) (
    lib.recursiveUpdate (withRoster receiptB) { managedWarmQueue.scope = "foreign"; }
  )
);
assert map (r: r.host) routes == order;
assert map (r: r.claimant) routes == expanded.claimants;
assert map (p: p.id) expanded.workerPlacements == order;
assert lib.length expanded.realizationLimits == 8;
assert
  (scaler uids [ "worker-a" ]).workers == [
    {
      name = "worker-a";
      uid = "uid-a";
      claimant = "19";
      baseline = true;
    }
    {
      name = "worker-b";
      uid = "uid-b";
      claimant = "20";
      baseline = false;
    }
  ];
assert fleet.workerPlacements == lib.reverseList swap.workerPlacements;
assert fleet.realizationLimits == swap.realizationLimits;
assert !(badSpec (demand 4));
assert lib.all badSpec [
  { slots.worker-b.claimant = "19"; }
  { slots.worker-a.claimant = "4"; }
  { slots.worker-a.operation = "82"; }
  { slots.worker-a.operation = "081"; }
  { slots.worker-a.operation = "18446744073709551616"; }
  { lanes.b.first = 1000; }
  { lanes.a.successor = "a"; }
  (
    (demand 2)
    // {
      lanes.b.evaluationLimits = [
        {
          name = "cpu";
          maximum = 1;
        }
      ];
    }
  )
  (demand 5)
  {
    placementOrder = [
      "worker-a"
      "worker-a"
    ];
  }
];
assert badEndpoints (removeAttrs endpoints.workers [ "worker-a" ]);
assert badEndpoints (endpoints.workers // { worker-b = endpoints.workers.worker-a; });
assert rejected (scaler [ "uid-a" "uid-b" ] [ ]);
assert rejected (scaler { worker-a = "uid-a"; } [ ]);
assert rejected (scaler (uids // { worker-b = "uid-a"; }) [ ]);
assert rejected (scaler uids [ "worker-c" ]);
assert rejected (
  scaler uids [
    "worker-a"
    "worker-a"
  ]
);
# Resolve the roster through Hydra's public model. Only the example
# configuration and cloud adapter belong in the local renderer source.
assert (import groupedPostgres).rosterPlan.lanes == fleet.profiles;
assert
  let
    bad = {
      cacheBucket = "bucket";
      region = "region";
      cacheUrl = "http://unapproved.invalid/cache";
    };
  in
  rejected (
    eksFleet.workerConfig (
      bad
      // {
        inherit receiptA;
        claimant = "19";
      }
    )
  )
  && rejected (
    eksFleet.recoveryConfig (
      bad
      // {
        receipt = receiptA;
        trustedPublicKey = "key";
      }
    )
  );
assert
  builtins.attrNames (builtins.readDir "${source}/modules/hydra") == [
    "cache-gateway.nix"
  ];
pkgs.runCommand "hydra-fleet-contract"
  {
    nativeBuildInputs = [
      pkgs.python3
      pkgs.jq
    ];
  }
  ''
    test ! -e ${source}/.aws-local
    test ! -e ${source}/flake.nix
    test ! -e ${source}/modules/hydra/demo-job.nix
    test ! -e ${source}/modules/hydra/demo.nix
    test ! -e ${source}/modules/hydra/runner.py
    test -f ${renderer}
    bash ${./worker-identity.sh} ${../../examples/eks-fleet/installation.sh} ${receiptFile} ${objectFile}
    export PYTHONPATH=${smoke}
    python3 -B -m unittest discover -v -s ${./.}
    touch "$out"
  ''
