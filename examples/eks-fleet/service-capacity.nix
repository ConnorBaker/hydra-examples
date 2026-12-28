# Per-node budget: on loss of an AZ the other service node must accommodate
# every non-builder replica and a rolling update of the largest service.
{
  lib,
  elastic ? lib.importJSON ./control-capacity.json,
}:
let
  budget = lib.importJSON ./service-capacity.json;
  inherit (budget) node reserve;
  deployments = items: builtins.filter (o: o.kind == "Deployment") items;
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
  # The opt-in profile can be fully saturated on all three controllers.
  # Count one surge AND one additional terminating Pod per rolling role,
  # not just a single global surge. Unbounded terminating Pods are not a
  # scheduling guarantee: the installer also serializes the rollouts.
  elasticPeak =
    quantity: items:
    let
      hpas = builtins.filter (o: o.kind == "HorizontalPodAutoscaler") items;
      count =
        dep:
        let
          rolling = dep.spec.strategy.type == "RollingUpdate";
          hpa = lib.findFirst (o: o.spec.scaleTargetRef.name == dep.metadata.name) null hpas;
          ceiling = if hpa == null then dep.spec.replicas else hpa.spec.maxReplicas;
        in
        assert
          !rolling
          ||
            dep.spec.strategy.rollingUpdate == {
              maxSurge = 1;
              maxUnavailable = 0;
            };
        ceiling + (if rolling then 2 else 0);
    in
    sum (map (dep: count dep * quantity dep) (deployments items));
  elasticRequests = items: {
    cpuMillis = elasticPeak (podRequest (r: cpuMillis r.cpu)) items;
    memoryMiB = elasticPeak (podRequest (r: memoryMiB r.memory)) items;
    pods = elasticPeak (_: 1) items;
  };
  peak =
    quantity: services:
    let
      rolling = builtins.filter (dep: dep.spec.strategy.type == "RollingUpdate") services;
    in
    assert lib.all (
      dep: dep.spec.replicas == 2 && dep.spec.strategy.rollingUpdate.maxSurge == 1
    ) rolling;
    sum (map (dep: dep.spec.replicas * podRequest quantity dep) services)
    + max (map (podRequest quantity) rolling);
in
{
  inherit node elasticRequests;
  fitsElastic =
    items:
    let
      peak = elasticRequests items;
    in
    peak.cpuMillis + elastic.reserve.cpuMillis <= elastic.node.vcpus * 1000
    && peak.memoryMiB + elastic.reserve.memoryMiB <= elastic.node.memoryMiB
    && peak.pods <= elastic.pods;
  fits =
    items:
    let
      services = deployments items;
    in
    peak (r: cpuMillis r.cpu) services + reserve.cpuMillis <= node.vcpus * 1000
    && peak (r: memoryMiB r.memory) services + reserve.memoryMiB <= node.memoryMiB;
}
