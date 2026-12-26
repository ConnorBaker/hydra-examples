# Exercise the actual installer overlay, selector, container requests,
# HPA ownership and single-node budget with both staging profiles.
{
  lib,
  found,
  external,
  evals,
  cp,
  blds,
}:
let
  capacity = import ../../examples/eks-fleet/service-capacity.nix { inherit lib; };
  settings = {
    service_groups = {
      fleet-0 = "az-a";
      fleet-1 = "az-b";
    };
    control_cpu_targets = {
      gateway = 65;
      highs = 70;
      coordinator = 75;
    };
  };
  mkOverlay =
    args:
    import ../../examples/eks-fleet/control-scaling.nix {
      inherit lib;
      settings = args;
    };
  apply = mkOverlay settings;
  byKind = kind: builtins.filter (o: o.kind == kind);
  byName = name: lib.findFirst (o: o.metadata.name == name) null;
  rejected = expr: !(builtins.tryEval (builtins.deepSeq expr true)).success;
  roles = {
    gateway = 3;
    coordinator = 3;
    highs = 3;
  };
  listeners = [
    "eval-a"
    "eval-b"
  ];
  grow = mkOverlay (
    settings
    // {
      listener_cpu_targets = {
        eval-a = 50;
        eval-b = 55;
      };
    }
  );
  growing = lib.concatMap (bundle: (grow bundle).items) [
    external
    evals
    cp
  ];
  growingServices = byKind "Deployment" growing;
  growingHpas = byKind "HorizontalPodAutoscaler" growing;
  check =
    base:
    let
      rendered = lib.concatMap (bundle: (apply bundle).items) [
        base
        evals
        cp
      ];
      hpas = byKind "HorizontalPodAutoscaler" rendered;
      services = byKind "Deployment" rendered;
      original = byKind "Deployment" (base.items ++ evals.items ++ cp.items);
      fixed = [ "scaler" ] ++ lib.optional (base == found) "staging-cache";
      saturated = map (
        o:
        if o.kind == "HorizontalPodAutoscaler" && o.metadata.name == "coordinator" then
          o
          // {
            spec = o.spec // {
              maxReplicas = 6;
            };
          }
        else
          o
      ) rendered;
    in
    assert (mkOverlay { } base) == base;
    assert (mkOverlay { control_cpu_targets = null; } cp) == cp;
    assert capacity.fitsElastic rendered;
    assert !capacity.fitsElastic saturated;
    assert
      capacity.elasticRequests rendered == (
        if base == found then
          {
            cpuMillis = 13250;
            memoryMiB = 24192;
            pods = 27;
          }
        else
          {
            cpuMillis = 12250;
            memoryMiB = 22144;
            pods = 23;
          }
      );
    # Only the number of listeners and their placement/protection change.
    # Each pair still mounts its original immutable protected journal config
    # and stays behind its original single Service, not a new authority.
    assert byKind "ConfigMap" (apply evals).items == byKind "ConfigMap" evals.items;
    assert lib.all (
      name:
      let
        dep = byName name services;
        cmName = (lib.findFirst (v: v.name == "config") null dep.spec.template.spec.volumes).configMap.name;
        cm = byName cmName (byKind "ConfigMap" rendered);
        cfg = builtins.fromJSON cm.data."evaluator.json";
        svc = byName name (byKind "Service" rendered);
        pdb = byName name (byKind "PodDisruptionBudget" rendered);
      in
      cm.immutable
      && cfg.postgresJournal.service == "journal_${lib.removePrefix "eval-" name}"
      && cfg.postgresJournal.epoch == 0
      && cfg ? prelaunchAuthority
      && !(cfg ? journal)
      && svc.spec.selector == dep.spec.selector.matchLabels
      &&
        pdb.spec == {
          maxUnavailable = 0;
          inherit (dep.spec) selector;
        }
      && dep.spec.replicas == 2
      && dep.spec.strategy.type == "Recreate"
      &&
        dep.spec.template.metadata.annotations."cluster-autoscaler.kubernetes.io/safe-to-evict" == "false"
    ) listeners;
    assert builtins.length services == builtins.length original;
    assert lib.sort builtins.lessThan (map (o: o.metadata.name) hpas) == builtins.attrNames roles;
    assert lib.all (
      o:
      let
        inherit (o.metadata) name;
        old = byName name original;
        pod = o.spec.template.spec;
        was = old.spec.template.spec;
        terms = pod.affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms;
        zone = builtins.head pod.topologySpreadConstraints;
        scaled = builtins.hasAttr name roles;
        listener = builtins.elem name listeners;
      in
      o.metadata.labels."hydra.io/control-scaling" == "cpu-v1"
      && o.spec.selector == old.spec.selector
      && o.spec.strategy == old.spec.strategy
      && o.spec.template.metadata.labels == old.spec.template.metadata.labels
      && (listener || o.spec.template.metadata == old.spec.template.metadata)
      &&
        removeAttrs pod [
          "affinity"
          "topologySpreadConstraints"
        ] == removeAttrs was [
          "affinity"
          "topologySpreadConstraints"
        ]
      && (pod.affinity.podAntiAffinity or null) == (was.affinity.podAntiAffinity or null)
      &&
        (pod.affinity.nodeAffinity.preferredDuringSchedulingIgnoredDuringExecution or null)
        == (was.affinity.nodeAffinity.preferredDuringSchedulingIgnoredDuringExecution or null)
      &&
        terms == [
          {
            matchExpressions = [
              {
                key = "eks.amazonaws.com/nodegroup";
                operator = "In";
                values = [
                  "fleet-0"
                  "fleet-1"
                ];
              }
            ];
          }
        ]
      && (
        if scaled then
          !(o.spec ? replicas) && o.spec.minReadySeconds == 15
        else
          listener || (builtins.elem name fixed && o.spec.replicas == old.spec.replicas)
      )
      && (
        builtins.length pod.topologySpreadConstraints == 1
        &&
          zone == {
            maxSkew = 1;
            topologyKey = "topology.kubernetes.io/zone";
            whenUnsatisfiable = "DoNotSchedule";
            nodeAffinityPolicy = "Honor";
            nodeTaintsPolicy = "Honor";
            labelSelector = old.spec.selector;
          }
      )
    ) services;
    assert lib.all (
      h:
      let
        inherit (h.metadata) name;
        dep = byName name services;
        s = h.spec;
        inherit (s) behavior;
      in
      h.apiVersion == "autoscaling/v2"
      && h.metadata.namespace == dep.metadata.namespace
      && h.metadata.labels == dep.metadata.labels
      &&
        s.scaleTargetRef == {
          apiVersion = "apps/v1";
          kind = "Deployment";
          inherit name;
        }
      && s.minReplicas == 2
      && s.maxReplicas == roles.${name}
      &&
        s.metrics == [
          {
            type = "Resource";
            resource = {
              name = "cpu";
              target = {
                type = "Utilization";
                averageUtilization = settings.control_cpu_targets.${name};
              };
            };
          }
        ]
      && lib.all (
        c: builtins.match "[1-9][0-9]*m" c.resources.requests.cpu != null
      ) dep.spec.template.spec.containers
      && behavior.scaleDown.stabilizationWindowSeconds == 600
      &&
        behavior.scaleDown.policies == [
          {
            type = "Pods";
            value = 1;
            periodSeconds = 120;
          }
        ]
      &&
        behavior.scaleUp.policies == [
          {
            type = "Pods";
            value = 1;
            periodSeconds = 60;
          }
        ]
      && (byName name (byKind "PodDisruptionBudget" rendered)).spec.minAvailable == 1
    ) hpas;
    true;
in
assert rejected (apply blds);
assert rejected (grow found);
assert rejected (
  mkOverlay {
    listener_cpu_targets = {
      eval-a = 50;
      eval-b = 55;
    };
  } evals
);
assert rejected (
  mkOverlay (
    settings
    // {
      listener_cpu_targets = {
        eval-a = 50;
      };
    }
  ) evals
);
assert rejected (
  mkOverlay (
    settings
    // {
      listener_cpu_targets = {
        eval-a = 50;
        eval-b = 95;
      };
    }
  ) evals
);
assert capacity.fitsElastic growing;
assert
  capacity.elasticRequests growing == {
    cpuMillis = 13250;
    memoryMiB = 24192;
    pods = 25;
  };
assert
  !(capacity.fitsElastic (
    growing
    ++
      builtins.filter (o: o.kind == "Deployment" && o.metadata.name == "staging-cache")
        (apply found).items
  ));
assert builtins.length growingHpas == 5;
assert lib.all (
  name:
  let
    h = (byName name growingHpas).spec;
    deployment = byName name growingServices;
    fixed = byName name (byKind "Deployment" (apply evals).items);
  in
  h.scaleTargetRef.name == name
  && h.minReplicas == 2
  && h.maxReplicas == 3
  && h.behavior.scaleDown == { selectPolicy = "Disabled"; }
  &&
    h.behavior.scaleUp.policies == [
      {
        type = "Pods";
        value = 1;
        periodSeconds = 60;
      }
    ]
  &&
    (builtins.head h.metrics).resource.target.averageUtilization
    == (if name == "eval-a" then 50 else 55)
  && !(deployment.spec ? replicas)
  && deployment.spec.template == fixed.spec.template
  && (byName name (byKind "PodDisruptionBudget" growing)).spec.maxUnavailable == 0
) listeners;
assert rejected (
  mkOverlay (
    settings // { control_cpu_targets = removeAttrs settings.control_cpu_targets [ "highs" ]; }
  ) cp
);
assert rejected (
  mkOverlay (
    settings
    // {
      service_groups = {
        a = "same";
        b = "same";
      };
    }
  ) found
);
assert lib.all
  (
    bad:
    rejected (mkOverlay (settings // { control_cpu_targets = settings.control_cpu_targets // bad; }) cp)
  )
  [
    { gateway = 99; }
    { coordinator = 30; }
    { highs = 55.1; }
    { eval-a = 60; }
  ];
check found && check external
