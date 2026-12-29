# Per-node budget: on loss of an AZ the other service node must accommodate
# every non-builder replica and the profile's rollout allowance.
{
  lib,
  elastic ? lib.importJSON ./control-capacity.json,
}:
let
  budget = lib.importJSON ./service-capacity.json;
  cpuMillis =
    v: if lib.hasSuffix "m" v then lib.toInt (lib.removeSuffix "m" v) else 1000 * lib.toInt v;
  memoryMiB =
    v:
    if lib.hasSuffix "Gi" v then
      1024 * lib.toInt (lib.removeSuffix "Gi" v)
    else
      lib.toInt (lib.removeSuffix "Mi" v);
  sum = lib.foldl' builtins.add 0;
  max = lib.foldl' lib.max 0;
  # Non-restartable init containers run sequentially, before the app containers.
  podRequest =
    quantity: dep:
    let
      pod = dep.spec.template.spec;
      init = pod.initContainers or [ ];
      request = c: quantity c.resources.requests;
    in
    assert !(pod ? overhead) && lib.all (c: !(c ? restartPolicy)) init;
    lib.max (sum (map request pod.containers)) (max (map request init));
  requests =
    scaled: items:
    let
      services = lib.filter (o: o.kind == "Deployment") items;
      hpas = lib.filter (o: o.kind == "HorizontalPodAutoscaler") items;
      rolling = dep: dep.spec.strategy.type == "RollingUpdate";
      rollout = {
        maxSurge = 1;
        maxUnavailable = 0;
      };
      count =
        dep:
        let
          inherit (dep.spec) replicas strategy;
          hpa = lib.findFirst (o: o.spec.scaleTargetRef.name == dep.metadata.name) null hpas;
          ceiling = if hpa == null then replicas else hpa.spec.maxReplicas;
        in
        if !scaled then
          assert !(rolling dep) || (replicas == 2 && strategy.rollingUpdate.maxSurge == 1);
          replicas
        else
          # At all ceilings, add one surge AND one terminating Pod per
          # rolling role. The installer must still serialize the rollouts.
          assert !(rolling dep) || strategy.rollingUpdate == rollout;
          ceiling + (if rolling dep then 2 else 0);
      # Fixed fleets instead reserve one global surge of the largest role.
      peak =
        quantity:
        sum (map (dep: count dep * quantity dep) services)
        + (if scaled then 0 else max (map quantity (lib.filter rolling services)));
    in
    {
      cpuMillis = peak (podRequest (r: cpuMillis r.cpu));
      memoryMiB = peak (podRequest (r: memoryMiB r.memory));
      pods = peak (_: 1);
    };
  withinBudget =
    { node, reserve, ... }:
    peak:
    peak.cpuMillis + reserve.cpuMillis <= node.vcpus * 1000
    && peak.memoryMiB + reserve.memoryMiB <= node.memoryMiB;
  elasticRequests = requests true;
in
{
  inherit (budget) node;
  inherit elasticRequests;
  fits = items: withinBudget budget (requests false items);
  fitsElastic =
    items:
    let
      peak = elasticRequests items;
    in
    withinBudget elastic peak && peak.pods <= elastic.pods;
}
