# Render the provider's actual OpenTofu output, reusing the same frozen
# receipts as EKS. No API access, credentials, or new installer here.
{ repo, plan }:
let
  inherit (repo.inputs.nixpkgs) lib;
  inherit (plan) provider cache;
  base = import ../baseline/projection.nix repo;
  bundles = import ../baseline/profiles.nix { inherit repo base plan; };
  services = bundles.foundation.items ++ bundles.evals.items ++ bundles.control.items;
  all = services ++ bundles.builders.items;
  deps = lib.filter (o: o.kind == "Deployment") all;
  builders = lib.filter (o: o.spec.template.spec ? nodeSelector) deps;
  accounts = lib.filter (
    o: o.kind == "ServiceAccount" && lib.hasPrefix "hydra-cache-" o.metadata.name
  ) services;
  azure = provider == "azure";
  fixed = plan.control_cpu_targets == null;
  image = "${plan.repository}@sha256:${lib.concatStrings (lib.replicate 64 "0")}";
  # Distinct role wiring, inspired by Rio Build 59e832144. The control
  # image provides the native storage sidecar, never the worker executable.
  workerImage = "${plan.repository}@sha256:${lib.concatStrings (lib.replicate 64 "1")}";
  ingress = import ../../modules/eks/cloud-ingress.nix {
    inherit lib provider image;
    inherit (repo.inputs.hydra.lib) groupedKubernetes;
    inherit (plan) hostname;
    clientCidr = plan.client_cidr;
  };
  reader = repo.lib.eksFleet.cacheReader { inherit cache image; };
  hasToken =
    containers: lib.any (c: lib.any (m: m.name == "azure-identity") (c.volumeMounts or [ ])) containers;
  # Lower bound for the 32 vCPU service nodes, including rollout overlap,
  # system reserve, TLS and all HPA ceilings on one surviving node.
  capacity = import ../../examples/eks-fleet/service-capacity.nix {
    inherit lib;
    elastic = (lib.importJSON ../../examples/eks-fleet/control-capacity.json) // {
      node = {
        vcpus = 32;
        memoryMiB = 120000;
      };
      pods = 64;
    };
  };
  limits = import ../../examples/eks-fleet/pools.nix {
    inherit lib;
    pools = plan.builder_pools;
  };
  load = services ++ ingress.items;
in
assert plan.profile == "kubernetes" && cache.provider == provider;
assert capacity.fitsElastic load;
assert lib.all
  (
    name:
    (lib.any (
      o: o.kind == "PodDisruptionBudget" && o.metadata.name == name && o.spec.maxUnavailable == 0
    ) services) == !fixed
  )
  [
    "eval-a"
    "eval-b"
  ];
assert lib.all (
  o:
  let
    c = lib.head o.spec.template.spec.containers;
  in
  !(c ? livenessProbe) && c.readinessProbe.failureThreshold == 1 && c.readinessProbe ? exec
) (lib.filter (d: lib.hasPrefix "eval-" d.metadata.name) deps);
assert
  (plan.listener_cpu_targets or null) == null
  || !(lib.any (d: d.metadata.name == "staging-cache") deps);
assert
  lib.length (lib.filter (o: o.kind == "HorizontalPodAutoscaler") services) == (
    if fixed then
      0
    else if (plan.listener_cpu_targets or null) == null then
      3
    else
      5
  );
assert lib.all (o: !(lib.any (v: v ? hostPath) o.spec.template.spec.volumes)) deps;
assert
  lib.length builders == lib.length (builtins.attrNames limits.slots) && lib.length accounts == 2;
assert lib.all (
  a:
  let
    role = lib.removePrefix "hydra-cache-" a.metadata.name;
  in
  a.metadata.annotations.${
    if azure then "azure.workload.identity/client-id" else "iam.gke.io/gcp-service-account"
  } == cache.${role}
) accounts;
assert lib.all (
  o:
  let
    pod = o.spec.template.spec;
    side = lib.head pod.initContainers;
  in
  o.spec.replicas == (if builtins.elem o.metadata.name limits.baseline then 1 else 0)
  && pod.serviceAccountName == "hydra-cache-writer"
  && side.restartPolicy == "Always"
  && (lib.head pod.containers).image == workerImage
  && side.image == image
  && !(builtins.elem "--read-only" side.args)
  && !hasToken pod.containers
  && hasToken pod.initContainers == azure
  && (lib.all (m: m.name == "azure-identity") (side.volumeMounts or [ ]))
  &&
    (lib.any (t: t.key == "kubernetes.azure.com/scalesetpriority") pod.tolerations)
    == (azure && plan.builder_pools.${pod.nodeSelector."hydra.io/builder"}.capacity_type == "SPOT")
) builders;
assert lib.all (
  o:
  let
    target = (builtins.fromJSON o.data."worker.json").publicationCache;
  in
  target.cache == "http://127.0.0.1:18082/cache" && !(target ? privateS3Cache)
) (lib.filter (o: o.kind == "ConfigMap") bundles.builders.items);
assert
  builtins.elem "--read-only" (lib.head reader.initContainers).args
  && hasToken reader.initContainers == azure;
assert lib.all (
  d:
  let
    terms =
      d.spec.template.spec.affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms;
  in
  if fixed then
    # Fixed Helm workloads rely on the dedicated node pools' NoSchedule taints.
    (d.spec.template.spec.tolerations or [ ]) == [ ]
    && d.spec.replicas == (if lib.hasPrefix "eval-" d.metadata.name then 1 else 2)
  else
    (lib.head (lib.head terms).matchExpressions) == {
      key = "hydra.io/service";
      operator = "In";
      values = [
        "service1"
        "service2"
      ];
    }
) (lib.filter (o: o.kind == "Deployment") services);
{
  inherit provider reader;
  requests = capacity.elasticRequests load;
  items = all ++ ingress.items;
}
