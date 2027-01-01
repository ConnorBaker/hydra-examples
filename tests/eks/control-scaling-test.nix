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
  controls = (lib.importJSON ../../examples/eks-fleet/example.tfvars.json).control_cpu_targets;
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
    # Frozen elastic and growth profiles pin the complete affinity, budgets,
    # timing and metric objects. Check the actual overlay delta on the fixed
    # bundles, including external staging and non-default listener targets.
    assert objects.ConfigMap == original.ConfigMap && objects.Service == original.Service;
    assert lib.all (
      old:
      let
        inherit (old.metadata) name;
        dep = deployment name;
        listener = builtins.elem name listeners;
        pod = dep.spec.template.spec;
        term = lib.head pod.affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms;
      in
      dep.metadata.labels."hydra.io/control-scaling" == "cpu-v1"
      && dep.spec.selector == old.spec.selector
      && dep.spec.strategy == old.spec.strategy
      && (lib.head term.matchExpressions).values == builtins.attrNames settings.service_groups
      && (
        if listener then
          (pdb name).maxUnavailable == 0
          && (pdb name).selector == dep.spec.selector
          && dep.spec.template == (byName name (deployments (apply evals))).spec.template
        else
          (pdb name).minAvailable == 1
      )
      && (
        if builtins.hasAttr name targets then
          !(dep.spec ? replicas) && dep.spec.minReadySeconds == 15
        else
          dep.spec.replicas == 2
      )
    ) original.Deployment;
    assert lib.all (
      h:
      let
        inherit (h.metadata) name;
        dep = deployment name;
      in
      h.spec.scaleTargetRef.name == name
      && h.metadata.labels == dep.metadata.labels
      && lib.all (
        c: builtins.match "[1-9][0-9]*m" c.resources.requests.cpu != null
      ) dep.spec.template.spec.containers
      &&
        h.spec.metrics == [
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
        ]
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
