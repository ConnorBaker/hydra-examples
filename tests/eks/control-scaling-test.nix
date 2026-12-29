# Exercise the installer overlay on the real service bundles. Use the same
# placement, HPA ownership and identity checks for all three elastic profiles.
{
  lib,
  capacity,
  found,
  external,
  evals,
  cp,
  blds,
}:
let
  controls = {
    gateway = 65;
    highs = 70;
    coordinator = 75;
  };
  settings = {
    service_groups = {
      fleet-0 = "az-a";
      fleet-1 = "az-b";
    };
    control_cpu_targets = controls;
  };
  growth.listener_cpu_targets = {
    eval-a = 50;
    eval-b = 55;
  };
  listeners = builtins.attrNames growth.listener_cpu_targets;
  overlay = settings: import ../../examples/eks-fleet/control-scaling.nix { inherit lib settings; };
  apply = overlay settings;
  byName = name: lib.findSingle (o: o.metadata.name == name) null null;
  names = map (o: o.metadata.name);
  deployments = bundle: lib.filter (o: o.kind == "Deployment") bundle.items;
  staging = byName "staging-cache" (deployments (apply found));
  evaluator = byName "eval-a" (deployments evals);
  rejected = expr: !(builtins.tryEval (builtins.deepSeq expr true)).success;
  rate = stabilizationWindowSeconds: periodSeconds: {
    inherit stabilizationWindowSeconds;
    policies = [
      {
        type = "Pods";
        value = 1;
        inherit periodSeconds;
      }
    ];
  };
  check =
    base: extra: expected:
    let
      render = overlay (settings // extra);
      targets = controls // (extra.listener_cpu_targets or { });
      rendered = lib.concatMap (bundle: (render bundle).items) [
        base
        evals
        cp
      ];
      objects = lib.groupBy (o: o.kind) rendered;
      original = lib.groupBy (o: o.kind) (base.items ++ evals.items ++ cp.items);
      deployment = name: byName name objects.Deployment;
      pdb = name: (byName name objects.PodDisruptionBudget).spec;
      saturated = map (
        o:
        if o.kind == "HorizontalPodAutoscaler" && o.metadata.name == "coordinator" then
          lib.recursiveUpdate o { spec.maxReplicas = 6; }
        else
          o
      ) rendered;
    in
    assert capacity.elasticRequests rendered == expected;
    assert capacity.fitsElastic rendered && !capacity.fitsElastic saturated;
    assert !(extra ? listener_cpu_targets) || !capacity.fitsElastic (rendered ++ [ staging ]);
    assert names objects.Deployment == names original.Deployment;
    assert
      lib.sort builtins.lessThan (names objects.HorizontalPodAutoscaler) == builtins.attrNames targets;
    # Both peers must keep the same immutable protected journal and Service.
    assert objects.ConfigMap == original.ConfigMap && objects.Service == original.Service;
    assert lib.all (
      name:
      let
        dep = deployment name;
        config = lib.findSingle (v: v.name == "config") null null dep.spec.template.spec.volumes;
        cm = byName config.configMap.name objects.ConfigMap;
        cfg = builtins.fromJSON cm.data."evaluator.json";
        fixed = byName name (deployments (apply evals));
      in
      cm.immutable
      && cfg.postgresJournal.service == "journal_${lib.removePrefix "eval-" name}"
      && cfg.postgresJournal.epoch == 0
      && cfg ? prelaunchAuthority
      && !(cfg ? journal)
      && (byName name objects.Service).spec.selector == dep.spec.selector.matchLabels
      &&
        pdb name == {
          maxUnavailable = 0;
          inherit (dep.spec) selector;
        }
      && dep.spec.strategy.type == "Recreate"
      && dep.spec.template == fixed.spec.template
    ) listeners;
    assert lib.all (
      old:
      let
        inherit (old.metadata) name;
        o = deployment name;
        listener = builtins.elem name listeners;
        fixed = [ "scaler" ] ++ lib.optional (base == found) "staging-cache";
      in
      o.metadata.labels."hydra.io/control-scaling" == "cpu-v1"
      && o.spec.selector == old.spec.selector
      && o.spec.strategy == old.spec.strategy
      # Placement and the eviction annotation are the only allowed template
      # changes. This also protects probes, credentials and soft preferences.
      &&
        o.spec.template == lib.recursiveUpdate old.spec.template (
          {
            spec.affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms = [
              {
                matchExpressions = [
                  {
                    key = "eks.amazonaws.com/nodegroup";
                    operator = "In";
                    values = builtins.attrNames settings.service_groups;
                  }
                ];
              }
            ];
            spec.topologySpreadConstraints = [
              {
                maxSkew = 1;
                topologyKey = "topology.kubernetes.io/zone";
                whenUnsatisfiable = "DoNotSchedule";
                nodeAffinityPolicy = "Honor";
                nodeTaintsPolicy = "Honor";
                labelSelector = old.spec.selector;
              }
            ];
          }
          // lib.optionalAttrs listener {
            metadata.annotations."cluster-autoscaler.kubernetes.io/safe-to-evict" = "false";
          }
        )
      && (
        if builtins.hasAttr name targets then
          !(o.spec ? replicas) && o.spec.minReadySeconds == 15
        else if listener then
          o.spec.replicas == 2
        else
          builtins.elem name fixed && o.spec.replicas == old.spec.replicas
      )
    ) original.Deployment;
    assert lib.all (
      h:
      let
        inherit (h.metadata) name;
        dep = deployment name;
        listener = builtins.elem name listeners;
      in
      h.apiVersion == "autoscaling/v2"
      && h.metadata.namespace == dep.metadata.namespace
      && h.metadata.labels == dep.metadata.labels
      && (listener || (pdb name).minAvailable == 1)
      && lib.all (
        c: builtins.match "[1-9][0-9]*m" c.resources.requests.cpu != null
      ) dep.spec.template.spec.containers
      &&
        h.spec == {
          scaleTargetRef = {
            apiVersion = "apps/v1";
            kind = "Deployment";
            inherit name;
          };
          minReplicas = 2;
          maxReplicas = 3;
          metrics = [
            {
              type = "Resource";
              resource = {
                name = "cpu";
                target = {
                  type = "Utilization";
                  averageUtilization = targets.${name};
                };
              };
            }
          ];
          behavior.scaleUp = rate 0 60;
          behavior.scaleDown = if listener then { selectPolicy = "Disabled"; } else rate 600 120;
        }
    ) objects.HorizontalPodAutoscaler;
    true;
in
assert overlay { } found == found && overlay { } external == external;
assert overlay { control_cpu_targets = null; } cp == cp;
assert rejected (apply blds);
# Never merge over another placement requirement or silently adopt a rollout.
assert lib.all
  (
    bad:
    rejected (apply {
      items = [ (lib.recursiveUpdate evaluator bad) ];
    })
  )
  [
    { spec.template.spec.affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution = { }; }
    { spec.replicas = 2; }
    { spec.strategy.type = "RollingUpdate"; }
  ];
assert rejected (overlay (settings // growth) found);
assert rejected (overlay growth evals);
assert lib.all (bad: rejected (overlay (settings // { listener_cpu_targets = bad; }) evals)) [
  { eval-a = 50; }
  {
    eval-a = 50;
    eval-b = 95;
  }
];
assert lib.all (bad: rejected (overlay (settings // { service_groups = bad; }) found)) [
  {
    a = "same";
    b = "same";
  }
  { a = "alone"; }
];
assert lib.all (bad: rejected (overlay (settings // { control_cpu_targets = bad; }) cp)) [
  (removeAttrs controls [ "highs" ])
  (controls // { gateway = 99; })
  (controls // { coordinator = 30; })
  (controls // { highs = 55.1; })
  (controls // { eval-a = 60; })
];
assert check found { } {
  cpuMillis = 13250;
  memoryMiB = 24192;
  pods = 27;
};
assert check external { } {
  cpuMillis = 12250;
  memoryMiB = 22144;
  pods = 23;
};
check external growth {
  cpuMillis = 13250;
  memoryMiB = 24192;
  pods = 25;
}
