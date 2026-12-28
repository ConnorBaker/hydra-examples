# Synthetic inputs from before the model extraction; never derive receipts
# from the renderer under test. Both checks inspect these same four bundles.
{ lib, eksFleet }:
let
  inherit (lib.importJSON ./receipts.json) receiptA receiptB;
  image = "example.invalid/hydra@sha256:${lib.concatStrings (lib.replicate 64 "0")}";
  workerImage = "example.invalid/hydra@sha256:${lib.concatStrings (lib.replicate 64 "1")}";
  authA = "hydra-journal-v1:${lib.concatStrings (lib.replicate 64 "a")}";
  authB = "hydra-journal-v1:${lib.concatStrings (lib.replicate 64 "b")}";
  sources = lib.genAttrs [ "a" "b" ] (lane: {
    source = "/nix/store/source/${lane}.nix";
    evaluationArgs = [
      "--impure"
      "--eval-store"
      "daemon"
    ];
  });
in
{
  inherit
    receiptA
    receiptB
    authA
    authB
    image
    workerImage
    sources
    ;
  resources = {
    found = eksFleet.mkFoundation {
      inherit image;
      albVpcCidr = "10.42.0.0/16";
    };
    evals = eksFleet.mkEvaluators {
      inherit image;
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
      inherit workerImage;
      inherit receiptA;
      cacheBucket = "hydra-bucket";
      region = "us-east-2";
      advertisedDerivationCaches.builder = eksFleet.stagingUrl;
      trustedPublicKeys = [ "staging-1:AAAA" ];
    };
    cp = eksFleet.mkControlPlane {
      inherit image;
      inherit receiptA receiptB sources;
      deploymentUids = {
        worker-a = "uid-a";
        worker-b = "uid-b";
      };
      hostname = "hydra.example.internal";
      certificateArn = "arn:aws:acm:us-east-2:123456789012:certificate/abc";
      albVpcCidr = "10.42.0.0/16";
    };
  };
}
