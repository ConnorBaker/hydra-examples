# Synthetic setup inputs are independent of the renderer being checked.
f:
let
  inherit (f.inputs.nixpkgs) lib;
  inherit (f.inputs.hydra.lib) groupedPostgres groupedKubernetes;
  eksFleet = f.lib.eksFleet;
  inherit (import ./paired.nix { inherit lib eksFleet; })
    sources
    receiptA
    receiptB
    resources
    ;
  renderer =
    sharedEvaluation:
    import (f.outPath + "/examples/eks-fleet/manifests.nix") {
      inherit
        lib
        groupedPostgres
        groupedKubernetes
        sharedEvaluation
        ;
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
  rendererPath =
    (import (f.outPath + "/nix/eks-renderer.nix") {
      inherit lib groupedPostgres groupedKubernetes;
    }).renderer;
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
  inherit resources;
  renderer = rendererPath;
}
