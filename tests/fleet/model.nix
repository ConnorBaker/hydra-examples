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
  inherit (hydra.lib) groupedPostgres groupedKubernetes;
  rejected = x: !(builtins.tryEval (builtins.deepSeq x true)).success;

  # Use the settings the static inventory actually passes to Hydra.
  staticHosts = import ../systemd-fleet/hosts.nix;
  inventory =
    hosts: import ../../modules/nixos/fleet-inventory.nix { inherit lib groupedPostgres hosts; };
  inherit (inventory staticHosts) settings;
  inherit (settings) spec endpoints;
  swappedHosts = lib.recursiveUpdate staticHosts {
    worker1.slot = "worker-b";
    worker2.slot = "worker-a";
  };
  mk = args: (import groupedPostgres).mkFleet (args // { inherit lib; });
  fleet = mk settings;
  unelected = mk (removeAttrs settings [ "scalerElection" ]);
  fixed =
    (import ../contracts/observations.nix {
      inherit lib;
      shared = false;
      ec2 = true;
    }).boot.receipt_a;
  drain = fleet.hostGroupConfig {
    receipt = fixed;
    drain = [ "worker-b" ];
  };
  badSpec = diff: rejected (mk (lib.recursiveUpdate settings { spec = diff; })).workerPlacements;
  badEndpoints =
    workers:
    let
      routes = endpoints // {
        inherit workers;
      };
    in
    rejected (mk (settings // { endpoints = routes; })).workerPlacements;
  swap = mk (
    lib.recursiveUpdate settings { spec.placementOrder = lib.reverseList spec.placementOrder; }
  );

  scaler =
    deploymentUids: warmWorkers: eksFleet.scalerConfig { inherit receiptA deploymentUids warmWorkers; };
  uids = {
    worker-b = "uid-b";
    worker-a = "uid-a";
  };
  # Check the site's setup requests against the independent receipts.
  matchesSetup =
    setup: receipt:
    let
      q = receipt.managedWarmQueue;
    in
    setup.rule == q.rule
    && setup.evaluationPlacement == q.evaluationPlacement
    && setup.invocationRange == q.evaluator.invocationRange
    && setup.evaluationResourceLimits == q.evaluator.resourceLimits;
  setupA = eksFleet.setupAConfig { authorityA = receiptA.managedWarmQueue.rule.authority; };
  setupB = eksFleet.setupBConfig {
    inherit receiptA;
    authorityB = receiptB.managedWarmQueue.rule.authority;
  };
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
assert rejected (inventory (removeAttrs staticHosts [ "worker1" ]));
assert lib.all (patch: rejected (inventory (lib.recursiveUpdate staticHosts patch))) [
  { extra = staticHosts.worker2; }
  { worker1.slot = "other"; }
  { evaluator2 = staticHosts.evaluator1; }
  { peer = staticHosts.control; }
  { worker2.az = "zone-1"; }
  { evaluator1.az = "zone-2"; }
  { peer.slot = "worker-a"; }
];
assert import ./shared-routing.nix fixture;
assert import ./pools.nix fixture;
# Keep the paired installation fingerprint stable across renderer changes.
assert
  eksFleet.installationFingerprint { inherit receiptA receiptB; }
  == "f1f378adb2924a70bc04349aa11f468d2cc6778a216cdb16633afbf0860d535e";
assert
  (fleet.setup {
    lane = "a";
    authority = fixed.managedWarmQueue.rule.authority;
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
assert
  (fleet.hostGroupConfig { receipt = removeAttrs receiptA [ "reserveWhileCold" ]; }).members
  == (fleet.hostGroupConfig { receipt = fixed; }).members;
assert rejected (unelected.hostGroupConfig { receipt = fixed; });
assert lib.all (args: rejected (fleet.hostGroupConfig ({ receipt = fixed; } // args))) [
  { receipt = receiptA; }
  {
    receipt = fixed // {
      reserveWhileCold = true;
    };
  }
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
assert matchesSetup setupA receiptA && matchesSetup setupB receiptB;
assert setupA.realizationResourceLimits == receiptA.managedWarmQueue.destination.resourceLimits;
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
# The sites assign slot identities and worker routes, not lane policy.
assert lib.all badSpec [
  { slots.worker-b.claimant = "19"; }
  { slots.worker-a.claimant = "4"; }
  { slots.worker-a.operation = "82"; }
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
    FLEET_OBJECT=${hydra.lib.groupedJSON} bash ${./worker-identity.sh} ${../../examples/eks-fleet/installation.sh} ${receiptFile} ${objectFile}
    export PYTHONPATH=${smoke}
    python3 -B -m unittest discover -v -s ${./.}
    touch "$out"
  ''
