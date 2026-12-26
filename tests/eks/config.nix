{
  lib,
  pkgs,
  eksFleet,
  appsPkg,
}:

let
  img = "example.invalid/hydra@sha256:${lib.concatStrings (lib.replicate 64 "0")}";
  wImg = "example.invalid/hydra@sha256:${lib.concatStrings (lib.replicate 64 "1")}";
  authA = "hydra-journal-v1:${lib.concatStrings (lib.replicate 64 "a")}";
  authB = "hydra-journal-v1:${lib.concatStrings (lib.replicate 64 "b")}";
  sources = {
    a = {
      source = "/nix/store/source/a.nix";
      evaluationArgs = [
        "--impure"
        "--eval-store"
        "daemon"
      ];
    };
    b = {
      source = "/nix/store/source/b.nix";
      evaluationArgs = [
        "--impure"
        "--eval-store"
        "daemon"
      ];
    };
  };
  mkReceipt = jobset: authority: evalHist: srcSvc: ledSvc: owner: {
    project = "demo";
    inherit jobset;
    host = eksFleet.dnsHost "eval-${jobset}";
    port = eksFleet.evalPort;
    groupedManaged = true;
    reserveWhileCold = true;
    scalerElection = true;
    managedWarmQueue = {
      wireHistory = lib.concatStrings (lib.replicate 32 "a");
      scope = lib.concatStrings (lib.replicate 64 "b");
      evaluator = {
        registry = {
          service = srcSvc;
          serviceFile = eksFleet.pgServiceFile;
        };
        ledger = {
          service = ledSvc;
          serviceFile = eksFleet.pgServiceFile;
        };
        evaluationOrigin = lib.concatStrings (lib.replicate 64 "1");
        realizationOrigin = lib.concatStrings (lib.replicate 64 "2");
        ledgerHistory = evalHist;
        pool = "eval-pool";
        resourceLimits = [
          {
            name = "cpu";
            maximum = 4;
          }
        ];
        invocationRange = {
          inherit owner;
          ranges = [
            {
              authority = "lane-a";
              first = 1;
              last = 1000;
            }
            {
              authority = "lane-b";
              first = 1001;
              last = 2000;
            }
          ];
        };
      };
      destination = {
        registry = {
          service = "managed";
          serviceFile = eksFleet.pgServiceFile;
        };
        ledger = {
          service = "managed";
          serviceFile = eksFleet.pgServiceFile;
        };
        evaluationOrigin = lib.concatStrings (lib.replicate 64 "3");
        realizationOrigin = lib.concatStrings (lib.replicate 64 "4");
        ledgerHistory = lib.concatStrings (lib.replicate 32 "c");
        pool = "managed-pool";
        resourceLimits = [
          {
            name = "worker-a";
            maximum = 1;
          }
          {
            name = "worker-b";
            maximum = 1;
          }
        ];
      };
      evaluationPlacement = {
        worker = "eval";
        operation = "3";
        claimant = "4";
        demand = [
          {
            name = "cpu";
            units = 1;
          }
        ];
      };
      rule = {
        inherit authority;
        profile = owner;
        name = [
          "ci"
          "job"
        ];
        output = "out";
        originStore = "local";
        storeDir = "/nix/store";
        placements = [
          {
            id = "worker-a";
            worker = "worker-a";
            operation = "81";
            claimant = "19";
            profile = "builder";
            targetStore = "local";
            demand = [
              {
                name = "worker-a";
                units = 1;
              }
            ];
          }
          {
            id = "worker-b";
            worker = "worker-b";
            operation = "82";
            claimant = "20";
            profile = "builder";
            targetStore = "local";
            demand = [
              {
                name = "worker-b";
                units = 1;
              }
            ];
          }
        ];
      };
    };
  };
  receiptA = mkReceipt "a" authA (lib.concatStrings (
    lib.replicate 32 "d"
  )) "source_a" "ledger_a" "lane-a";
  receiptB = mkReceipt "b" authB (lib.concatStrings (
    lib.replicate 32 "e"
  )) "source_b" "ledger_b" "lane-b";
  pgConf = eksFleet.pgServiceConf {
    writer = "rds.example.internal";
    password = "a\\b'c";
  };
  found = eksFleet.mkFoundation {
    image = img;
    albVpcCidr = "10.42.0.0/16";
  };
  evals = eksFleet.mkEvaluators {
    image = img;
    authorities = [
      authA
      authB
    ];
    inherit sources;
    zones = [
      "us-east-2a"
      "us-east-2b"
    ];
  };
  blds = eksFleet.mkBuilders {
    workerImage = wImg;
    inherit receiptA;
    cacheBucket = "hydra-bucket";
    region = "us-east-2";
    advertisedDerivationCaches.builder = eksFleet.stagingUrl;
    trustedPublicKeys = [ "staging-1:AAAA" ];
  };
  cp = eksFleet.mkControlPlane {
    image = img;
    inherit receiptA receiptB sources;
    deploymentUids = {
      worker-a = "uid-a";
      worker-b = "uid-b";
    };
    hostname = "hydra.example.internal";
    certificateArn = "arn:aws:acm:us-east-2:123456789012:certificate/abc";
    albVpcCidr = "10.42.0.0/16";
  };
  capacity = import ../../examples/eks-fleet/service-capacity.nix { inherit lib; };
  external = eksFleet.mkFoundation {
    image = img;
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
    pkgs
    eksFleet
    receiptA
    receiptB
    ;
}
