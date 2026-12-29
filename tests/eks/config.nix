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
  find =
    bundle: kind: name:
    lib.findSingle (o: o.kind == kind && o.metadata.name == name) null null bundle.items;
  evaluator = (find evals "Deployment" "eval-a").spec.template.spec;
  worker = (find blds "Deployment" "worker-a").spec;
  ingress = find cp "Ingress" "gateway";
  coordinator = find cp "Deployment" "coordinator";
  matchesSite =
    r:
    let
      inherit (r.managedWarmQueue) evaluator destination;
      usesServiceFile = db: db.serviceFile == eksFleet.pgServiceFile;
    in
    r.host == eksFleet.dnsHost "eval-${r.jobset}"
    && r.port == eksFleet.evalPort
    && lib.all (q: usesServiceFile q.registry && usesServiceFile q.ledger) [
      evaluator
      destination
    ];
in
assert matchesSite receiptA && matchesSite receiptB;
assert lib.hasInfix "password=a\\b'c\n" pgConf;
assert lib.hasInfix "sslmode=verify-full\n" pgConf;
assert
  !(builtins.any (o: o.kind == "PersistentVolumeClaim" || o.kind == "StorageClass") found.items);
assert import ./control-scaling-test.nix (resources // { inherit lib capacity external; });
assert capacity.fits (servicePods found);
assert capacity.fits (servicePods external);
assert !(capacity.fits (servicePods found ++ [ coordinator ]));
assert (find found "Deployment" "staging-cache").spec.replicas == 2;
assert find found "PodDisruptionBudget" "staging-cache" != null;
assert !(evaluator ? nodeSelector) && evaluator ? affinity;
assert worker.replicas == 0;
assert (find cp "Deployment" "gateway").spec.replicas == 2;
assert ingress.spec.ingressClassName == "alb";
assert ingress.metadata.annotations."alb.ingress.kubernetes.io/healthcheck-path" == "/api/v1/ready";
assert ingress.metadata.annotations."alb.ingress.kubernetes.io/inbound-cidrs" == "10.42.0.0/16";
# fleet-contracts checks every credential consumer, worker cache configuration
# and gateway route. Signature import must not be a second shell operation.
assert
  !(lib.hasInfix "store copy-sigs" (
    builtins.elemAt (lib.head worker.template.spec.containers).command 2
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
