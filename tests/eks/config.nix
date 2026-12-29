{
  lib,
  hydra,
  pkgs,
  eksFleet,
  appsPkg,
}:

let
  inherit (import ../baseline/paired.nix { inherit lib eksFleet; })
    image
    sources
    authA
    authB
    receiptA
    receiptB
    resources
    ;
  inherit (resources)
    found
    evals
    blds
    cp
    ;
  pgConf = eksFleet.pgServiceConf {
    writer = "rds.example.internal";
    password = "a\\b'c";
  };
  capacity = import ../../examples/eks-fleet/service-capacity.nix { inherit lib; };
  external = eksFleet.mkFoundation {
    inherit image;
    includeBuiltInStaging = false;
  };
  servicePods = foundation: foundation.items ++ evals.items ++ cp.items;
  findBy = kind: name: lib.findFirst (o: o.kind == kind && o.metadata.name == name) null;
  stagingDep = findBy "Deployment" "staging-cache" found.items;
  evalADep = findBy "Deployment" "eval-a" evals.items;
  evalBDep = findBy "Deployment" "eval-b" evals.items;
  workerADep = findBy "Deployment" "worker-a" blds.items;
  workerACm = lib.findFirst (
    o: o.kind == "ConfigMap" && lib.hasPrefix "worker-a-" o.metadata.name
  ) null blds.items;
  workerACfg = builtins.fromJSON workerACm.data."worker.json";
  scalerDep = findBy "Deployment" "scaler" cp.items;
  gwDep = findBy "Deployment" "gateway" cp.items;
  gwCm = lib.findFirst (
    o: o.kind == "ConfigMap" && lib.hasPrefix "gateway-" o.metadata.name
  ) null cp.items;
  gwCfg = builtins.fromJSON gwCm.data."gateway.json";
  gwIngress = findBy "Ingress" "gateway" cp.items;
  coordDep = findBy "Deployment" "coordinator" cp.items;
  pgVolSecret =
    dep:
    (lib.findFirst (v: v.name == "postgres") null dep.spec.template.spec.volumes).secret.secretName;
in
assert lib.all
  (
    r:
    r.host == eksFleet.dnsHost "eval-${r.jobset}"
    && r.port == eksFleet.evalPort
    && lib.all (db: db.serviceFile == eksFleet.pgServiceFile) (
      lib.concatMap
        (q: [
          q.registry
          q.ledger
        ])
        (
          with r.managedWarmQueue;
          [
            evaluator
            destination
          ]
        )
    )
  )
  [
    receiptA
    receiptB
  ];
assert lib.hasInfix "password=a\\b'c\n" pgConf;
assert lib.hasInfix "sslmode=verify-full\n" pgConf;
assert
  !(builtins.any (o: o.kind == "PersistentVolumeClaim" || o.kind == "StorageClass") found.items);
assert import ./control-scaling-test.nix {
  inherit
    lib
    found
    external
    evals
    cp
    blds
    ;
};
assert capacity.fits (servicePods found);
assert capacity.fits (servicePods external);
assert !(capacity.fits (servicePods found ++ [ coordDep ]));
assert stagingDep.spec.replicas == 2;
assert findBy "PodDisruptionBudget" "staging-cache" found.items != null;
assert !(evalADep.spec.template.spec ? nodeSelector) && (evalADep.spec.template.spec ? affinity);
assert workerADep.spec.replicas == 0;
assert workerADep.spec.template.spec.serviceAccountName == "hydra-cache-writer";
assert !(workerADep.spec.template.spec ? securityContext);
assert !(builtins.any (v: v ? hostPath) workerADep.spec.template.spec.volumes);
assert workerACfg.publicationCache.privateS3Cache.bucket == "hydra-bucket";
assert workerACfg.advertisedDerivationCaches.builder == eksFleet.stagingUrl;
assert gwDep.spec.replicas == 2;
assert gwIngress.spec.ingressClassName == "alb";
assert
  gwIngress.metadata.annotations."alb.ingress.kubernetes.io/healthcheck-path" == "/api/v1/ready";
assert gwIngress.metadata.annotations."alb.ingress.kubernetes.io/inbound-cidrs" == "10.42.0.0/16";
assert !(coordDep.spec.template.spec ? serviceAccountName);
assert builtins.length coordDep.spec.template.spec.containers == 4;
assert pgVolSecret evalADep == "hydra-postgres-eval-a";
assert pgVolSecret evalBDep == "hydra-postgres-eval-b";
assert pgVolSecret workerADep == "hydra-postgres-worker";
assert pgVolSecret scalerDep == "hydra-postgres-worker";
assert pgVolSecret coordDep == "hydra-postgres-control";
assert pgVolSecret gwDep == "hydra-postgres-control";
assert (builtins.elemAt gwCfg.jobsets 0).evaluationArgs == sources.a.evaluationArgs;
assert workerACfg.importAdvertisedSignatures == true;
assert
  !(lib.hasInfix "store copy-sigs" (
    builtins.elemAt (builtins.elemAt workerADep.spec.template.spec.containers 0).command 2
  ));
assert
  !(
    (eksFleet.workerConfig {
      inherit receiptA;
      claimant = "19";
      cacheBucket = "hydra-bucket";
      region = "us-east-2";
    })
      ? importAdvertisedSignatures
  );
assert (builtins.elemAt gwCfg.remote.managedWarmQueues 0).managedSuccessor.authority == authB;
assert (builtins.elemAt gwCfg.remote.managedWarmQueues 1).managedSuccessor.authority == authA;
assert
  eksFleet.installationFingerprint { inherit receiptA receiptB; } == eksFleet.installationFingerprint
    {
      receiptA = receiptA // {
        host = "other.dns.local";
      };
      inherit receiptB;
    };
import ../fleet/model.nix {
  inherit (appsPkg) smoke;
  objects = blds.items ++ cp.items;
  inherit
    hydra
    pkgs
    eksFleet
    receiptA
    receiptB
    ;
}
