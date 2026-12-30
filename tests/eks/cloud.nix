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
  annotation =
    if azure then "azure.workload.identity/client-id" else "iam.gke.io/gcp-service-account";
  bound =
    a:
    a.metadata.annotations.${annotation} == cache.${lib.removePrefix "hydra-cache-" a.metadata.name}
    && (azure || a.metadata.annotations."iam.gke.io/return-principal-id-as-email" == "true");
  pools = plan.builder_pools;
  fixed = plan.control_cpu_targets == null;
  growing = (plan.listener_cpu_targets or null) != null;
  expectedHpas = if fixed then 0 else 3 + (if growing then 2 else 0);
  protected =
    name:
    lib.any (
      o: o.kind == "PodDisruptionBudget" && o.metadata.name == name && o.spec.maxUnavailable == 0
    ) services;
  image = "${plan.repository}@sha256:${lib.concatStrings (lib.replicate 64 "0")}";
  # Distinct role wiring, inspired by Rio Build 59e832144.
  cacheImage = "${plan.repository}@sha256:${lib.concatStrings (lib.replicate 64 "2")}";
  workerImage = "${plan.repository}@sha256:${lib.concatStrings (lib.replicate 64 "1")}";
  ingress = import ../../modules/eks/cloud-ingress.nix {
    inherit lib provider image;
    inherit (repo.inputs.hydra.lib) groupedKubernetes;
    inherit (plan) hostname;
    clientCidr = plan.client_cidr;
  };
  reader = repo.lib.eksFleet.cacheReader {
    inherit cache;
    image = cacheImage;
  };
  identityMount = m: m.name == "azure-identity";
  hasToken = lib.any (c: lib.any identityMount (c.volumeMounts or [ ]));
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
  limits = import ../../examples/eks-fleet/pools.nix { inherit lib pools; };
  load = services ++ ingress.items;
in
assert plan.profile == "kubernetes" && cache.provider == provider;
assert capacity.fitsElastic load;
assert protected "eval-a" == !fixed && protected "eval-b" == !fixed;
assert lib.all (
  o:
  let
    c = lib.head o.spec.template.spec.containers;
  in
  !(c ? livenessProbe) && c.readinessProbe.failureThreshold == 1 && c.readinessProbe ? exec
) (lib.filter (d: lib.hasPrefix "eval-" d.metadata.name) deps);
assert growing -> !(lib.any (d: d.metadata.name == "staging-cache") deps);
assert lib.count (o: o.kind == "HorizontalPodAutoscaler") services == expectedHpas;
assert lib.all (o: !(lib.any (v: v ? hostPath) o.spec.template.spec.volumes)) deps;
assert
  lib.length builders == lib.length (builtins.attrNames limits.slots) && lib.length accounts == 2;
assert lib.all bound accounts;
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
  && side.image == cacheImage
  && side.command == [ "/bin/native-cache" ]
  && builtins.elem cache.writer side.args
  && !(builtins.elem cache.reader side.args)
  && !(builtins.elem "--read-only" side.args)
  && !hasToken pod.containers
  && hasToken pod.initContainers == azure
  && lib.all identityMount (side.volumeMounts or [ ])
  &&
    (lib.any (t: t.key == "kubernetes.azure.com/scalesetpriority") pod.tolerations)
    == (azure && pools.${pod.nodeSelector."hydra.io/builder"}.capacity_type == "SPOT")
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
  && (lib.head reader.initContainers).image == cacheImage
  && builtins.elem cache.reader (lib.head reader.initContainers).args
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
