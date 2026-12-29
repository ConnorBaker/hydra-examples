# Exercise the packaged renderer with the same OpenTofu-shaped inventory as
# the larger example. The physical bounds and baseline must not affect history.
{
  lib,
  renderer,
  rejected,
  receiptA,
  receiptB,
}:
let
  load = (import ./builder-pools.nix { inherit lib; }).loadPools;
  render = builderPools: import renderer { inherit lib builderPools; };
  tuned = lib.recursiveUpdate load {
    steady = {
      warm_workers = 1;
      min_nodes = 2;
      max_nodes = 3;
    };
    burst.warm_workers = 1;
  };
  fixture = render load;
  changed = render tuned;
  setup = f: f.setupAConfig { authorityA = receiptA.managedWarmQueue.rule.authority; };
  bad = overrides: rejected (render (lib.recursiveUpdate load overrides)).slots;
  maxName = lib.concatStrings (lib.replicate 31 "z");
  upper = render {
    ${maxName} = load.steady // {
      id = 999;
      worker_slots = 32;
      max_nodes = 32;
    };
  };
  verify =
    f:
    let
      s = setup f;
      withRoster =
        r:
        lib.recursiveUpdate r {
          managedWarmQueue = {
            rule.placements = s.rule.placements;
            destination.resourceLimits = s.realizationResourceLimits;
          };
        };
      image = "example.invalid/ci@sha256:" + lib.concatStrings (lib.replicate 64 "a");
      uids = lib.genAttrs f.workerNames (name: "uid-${name}");
      builders =
        (f.mkBuilders {
          receiptA = withRoster receiptA;
          workerImage = image;
          cacheBucket = "fixture";
          region = "us-east-2";
        }).items;
      foundation = (f.mkFoundation { inherit image; }).items;
      control =
        (f.mkControlPlane {
          inherit image;
          receiptA = withRoster receiptA;
          receiptB = withRoster receiptB;
          sources.a.source = "a.nix";
          sources.b.source = "b.nix";
          deploymentUids = uids;
        }).items;
      find = kind: name: lib.findSingle (o: o.kind == kind && o.metadata.name == name) null null;
      config =
        file:
        let
          cm = lib.findSingle (o: o.kind == "ConfigMap" && o.data ? ${file}) null null control;
        in
        builtins.fromJSON cm.data.${file};
      scaler = config "scaler.json";
      schedule = config "shared-schedule.json";
      role = find "Role" "hydra-scaler" foundation;
      check =
        worker:
        let
          inherit (worker) name;
          d = find "Deployment" name builders;
          p = d.spec.template.spec;
          svc = find "Service" name foundation;
          pool = f.poolFor.${name};
          warm = builtins.elem name f.baseline;
          inherit (f.slots.${name}) claimant;
        in
        d.spec.replicas == (if warm then 1 else 0)
        && d.spec.strategy.type == "Recreate"
        && svc.spec.selector == d.spec.selector.matchLabels
        && svc.spec.selector."hydra.io/claimant" == claimant
        && svc.spec.selector."hydra.io/worker" == name
        && p.nodeSelector."hydra.io/builder" == pool
        &&
          p.tolerations == [
            {
              key = "hydra.io/builder";
              operator = "Equal";
              value = pool;
              effect = "NoSchedule";
            }
          ]
        &&
          p.affinity.podAntiAffinity.requiredDuringSchedulingIgnoredDuringExecution == [
            {
              topologyKey = "kubernetes.io/hostname";
              labelSelector.matchLabels."hydra.io/autoscale" = "true";
            }
          ]
        &&
          worker == {
            inherit name claimant;
            baseline = warm;
            uid = uids.${name};
          };
    in
    # Also guard kubectl's 256 KiB last-applied annotation ceiling.
    lib.all (o: builtins.stringLength (builtins.toJSON o) < 250000) (control ++ builders ++ foundation)
    # Placement is in pool-ID order; resource limits stay canonical by name.
    && map (p: p.id) s.rule.placements == f.workerNames
    &&
      s.realizationResourceLimits == map (name: {
        inherit name;
        maximum = 1;
      }) (builtins.attrNames f.slots)
    && map (w: w.name) scaler.workers == f.workerNames
    && map (r: r.host) schedule.routes == map f.dnsHost f.workerNames
    && map (r: r.claimant) schedule.routes == f.claimants
    && (builtins.head role.rules).resourceNames == f.workerNames
    && lib.all check scaler.workers;
in
assert fixture.claimants == map toString (lib.range 1101 1104 ++ lib.range 1201 1204);
assert fixture.slots == changed.slots && setup fixture == setup changed;
assert
  fixture.baseline == [ ]
  &&
    changed.baseline == [
      "worker-steady-1"
      "worker-burst-1"
    ];
assert !(changed.validWarm [ "worker-steady-1" ]);
assert
  upper.slots."worker-${maxName}-32" == {
    claimant = "100932";
    operation = "1099932";
  };
assert rejected (render { }).slots;
assert verify (render {
  steady = load.steady // {
    worker_slots = 1;
    max_nodes = 1;
  };
});
assert lib.all bad [
  { steady.id = 2; }
  { steady.id = 0; }
  { steady.id = 1.5; }
  { steady.min_nodes = 5; }
  { steady.max_nodes = 5; }
  { steady.warm_workers = 5; }
  {
    steady.max_nodes = 3;
    steady.warm_workers = 3;
  }
  { steady.worker_slots = 29; }
  { burst.worker_slots = -1; }
  {
    "not_a_pool" = load.steady // {
      id = 3;
    };
  }
];
assert rejected (
  fixture.scalerConfig {
    inherit receiptA;
    deploymentUids = lib.genAttrs fixture.workerNames lib.id;
  }
);
lib.all verify [
  fixture
  changed
  upper
]
