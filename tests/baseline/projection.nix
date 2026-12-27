# Synthetic setup inputs are independent of the renderer being checked.
f:
let
  inherit (f.inputs.nixpkgs) lib;
  eksFleet = f.lib.eksFleet;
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
  inherit (builtins.fromJSON (builtins.readFile ./receipts.json)) receiptA receiptB;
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
  renderer =
    sharedEvaluation:
    import (f.outPath + "/examples/eks-fleet/manifests.nix") {
      inherit lib sharedEvaluation;
    };
  shared = renderer true;
  paired = renderer false;
  rejected = v: !(builtins.tryEval (builtins.deepSeq v true)).success;
  primary = receiptA.managedWarmQueue.rule.authority;
  backup = receiptB.managedWarmQueue.rule.authority;
  authorities = [
    primary
    backup
  ];
  endpoint = r: { inherit (r) host port; };
  b = lib.recursiveUpdate receiptB (
    endpoint receiptA
    // {
      managedWarmQueue = {
        rule.authority = primary;
        evaluator = {
          evaluationOrigin = lib.concatStrings (lib.replicate 64 "5");
          realizationOrigin = lib.concatStrings (lib.replicate 64 "6");
        };
      };
    }
  );
  inputs = {
    inherit receiptA authorities;
    receiptB = b;
  };
  altSources = {
    a.source = "a.nix";
    b.source = "b.nix";
  };
  args = inputs // {
    sources = altSources;
  };
  boot = shared.bootstrapConfig { sources = altSources; };
  fleet = shared.fleetConfigs args;
  orig = paired.fleetConfigs { inherit sources receiptA receiptB; };
  # A fresh installation can be reopened, not silently rebound to another
  # source or history. Use the same independent observations as fleet-contracts.
  reopen =
    isShared:
    let
      inherit
        (import ../contracts/observations.nix {
          inherit lib;
          ec2 = false;
          shared = isShared;
        })
        boot
        live
        ;
      install =
        args:
        (renderer isShared).installation (
          {
            inherit sources live;
            bindings.cluster = "test";
          }
          // args
        );
      saved = install { inherit boot; };
      replay = patch: install (lib.recursiveUpdate { inherit saved sources; } patch);
    in
    assert replay { } == saved;
    assert rejected (replay {
      sources.a.source = "changed.nix";
    });
    assert rejected (replay {
      saved.receipt_a.managedWarmQueue.wireHistory = "foreign";
    });
    saved;
  rendererPath = (import (f.outPath + "/nix/eks-renderer.nix") { inherit lib; }).renderer;
in
{
  paired = {
    inherit receiptA receiptB orig;
    id = paired.installationFingerprint { inherit receiptA receiptB; };
  };
  shared = {
    inherit inputs fleet boot;
    id = shared.installationFingerprint inputs;
  };
  replay = {
    paired = reopen false;
    shared = reopen true;
  };
  refused = [
    (rejected (shared.installationFingerprint (removeAttrs inputs [ "authorities" ])))
    (rejected (paired.fleetConfigs args))
  ];
  resources = {
    inherit
      found
      evals
      blds
      cp
      ;
  };
  renderer = rendererPath;
}
