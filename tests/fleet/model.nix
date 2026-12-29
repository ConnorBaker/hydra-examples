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
  inherit (settings) endpoints;
  inherit (endpoints) workers;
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
  badSpec = spec: rejected (mk (lib.recursiveUpdate settings { inherit spec; })).workerPlacements;
  badRoute =
    workers:
    let
      routes = endpoints // {
        inherit workers;
      };
    in
    rejected (mk (settings // { endpoints = routes; })).workerPlacements;
  duplicate = lib.replicate 2 "worker-a";

  scaler =
    deploymentUids: warmWorkers: eksFleet.scalerConfig { inherit receiptA deploymentUids warmWorkers; };
  uids = {
    worker-b = "uid-b";
    worker-a = "uid-a";
  };
  # fleet-contracts checks the actual setup/attach requests. Also exercise
  # the public setup helpers against the historical managed pool.
  q = receiptA.managedWarmQueue;
  matchesSetup =
    setup: queue:
    setup.rule == queue.rule
    && setup.evaluationPlacement == queue.evaluationPlacement
    && setup.invocationRange == queue.evaluator.invocationRange
    && setup.evaluationResourceLimits == queue.evaluator.resourceLimits;
  setupA = eksFleet.setupAConfig { authorityA = q.rule.authority; };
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
      renderer
      receiptA
      receiptB
      rejected
      ;
  };
  cache = {
    cacheBucket = "bucket";
    region = "region";
    cacheUrl = "http://unapproved.invalid/cache";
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
assert lib.all (receipt: rejected (fleet.hostGroupConfig { inherit receipt; })) [
  receiptA
  (fixed // { reserveWhileCold = true; })
  (fixed // { scalerElection = false; })
  (removeAttrs fixed [ "groupedManaged" ])
];
assert lib.all (args: rejected (fleet.hostGroupConfig ({ receipt = fixed; } // args))) [
  { drain = [ "missing" ]; }
  { drain = duplicate; }
  { quietMs = 0; }
  { allowReopen = "true"; }
];
assert matchesSetup setupA q && matchesSetup setupB receiptB.managedWarmQueue;
assert setupA.realizationResourceLimits == q.destination.resourceLimits;
assert
  setupB.existingManaged == removeAttrs q.destination [
    "registry"
    "ledger"
  ]
  // {
    inherit (q) wireHistory scope;
  };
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
# The site assigns slot identities and routes. Hydra's model check covers
# non-lexical placement order and canonical realization limits.
assert lib.all badSpec [
  { slots.worker-b.claimant = "19"; }
  { slots.worker-a.claimant = "4"; }
  { slots.worker-a.operation = "82"; }
  { placementOrder = duplicate; }
];
assert badRoute (removeAttrs workers [ "worker-a" ]);
assert badRoute (workers // { worker-b = workers.worker-a; });
assert rejected (scaler [ "uid-a" "uid-b" ] [ ]);
assert rejected (scaler { worker-a = "uid-a"; } [ ]);
assert rejected (scaler (uids // { worker-b = "uid-a"; }) [ ]);
assert rejected (scaler uids [ "worker-c" ]);
assert rejected (scaler uids duplicate);
# Unlike the generic model, this site permits HTTP only via the sidecar.
assert rejected (
  eksFleet.workerConfig {
    inherit (cache) cacheBucket region cacheUrl;
    inherit receiptA;
    claimant = "19";
  }
);
assert rejected (
  eksFleet.recoveryConfig {
    inherit (cache) cacheBucket region cacheUrl;
    receipt = receiptA;
    trustedPublicKey = "key";
  }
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
    test -f ${renderer}
    FLEET_OBJECT=${hydra.lib.groupedJSON} bash ${./worker-identity.sh} ${../../examples/eks-fleet/installation.sh} ${receiptFile} ${objectFile}
    export PYTHONPATH=${smoke}
    python3 -B -m unittest discover -v -s ${./.}
    touch "$out"
  ''
