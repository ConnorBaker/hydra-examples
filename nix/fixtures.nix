# Preserve the installed stream and revision for each protocol fixture.
{
  pkgs,
  system,
  hydra,
  fixedHydra,
  postgres ? import ../examples/eks-fleet/test.nix,
  systemd ? import ../tests/systemd-fleet,
  k3s ? import ../examples/eks-fleet/k3s-test.nix,
}:
let
  historyHandover =
    sharedEvaluation:
    let
      client = import ../modules/history { inherit pkgs; };
      next = postgres {
        inherit hydra pkgs sharedEvaluation;
        history = { inherit client; };
      };
    in
    postgres {
      hydra = fixedHydra;
      inherit pkgs;
      oldStream = true;
      history = { inherit client next; };
    };
  # Opt-in, independently reproducible scheduler comparisons.
  # A single profile does not boot VMs or contact a real cluster.
  previousTransfer =
    oldest: visit:
    let
      fixed = fixedHydra;
      prior = builtins.getFlake "github:ConnorBaker/hydra/7b3457aecdf2b2835441666c17e0490e704e8219";
      installed = if oldest then prior else fixed;
    in
    assert !oldest || prior.narHash == "sha256-+j24P+y1LrdotuYFCf5/KxjGMg66+Sxbb+CJo41Y+aY=";
    postgres {
      hydra = installed;
      pkgs = installed.inputs.nixpkgs.legacyPackages.${system};
      accountingProbe = true;
      oldStream = true;
      upgradeTo = if oldest then fixed.packages.${system} else null;
      nextVisit = if visit then hydra.packages.${system}.hydra-evaluation-reconciler-postgres else null;
    };
  # The no-ticket disposition is a property of the original v1
  # client, not something a v2 client may apply to a v1 ledger.
  legacyTransfer =
    parallelJournal:
    postgres {
      hydra = fixedHydra;
      pkgs = fixedHydra.inputs.nixpkgs.legacyPackages.${system};
      inherit parallelJournal;
      oldStream = true;
    };
  checkpoint =
    checkpointBarrier:
    postgres {
      inherit hydra pkgs checkpointBarrier;
    };
  # Only these tested releases predate verified poller diagnostics.
  # Unknown inputs must meet the new contract, not self-select a
  # weaker expectation from their stderr or implementation text.
  checkpointPoll =
    gate:
    let
      legacy = builtins.elem (hydra.rev or null) [
        "e974bed7380fa85550a790012a0f15a3886f0fdc"
        "1adb9c20d046870a390576959447e7e1c2638afd"
        "83b0600ba5e606759bdb371a714aa39477f73364"
      ];
    in
    checkpoint (if legacy then "legacy-${gate}" else "poll-${gate}");
  placement = profile: postgres { inherit hydra pkgs profile; };
  expansion =
    migration:
    postgres {
      inherit hydra pkgs migration;
      expansionProbe = true;
    };
in
{
  inherit
    fixedHydra
    postgres
    systemd
    k3s
    historyHandover
    previousTransfer
    legacyTransfer
    checkpoint
    checkpointPoll
    placement
    expansion
    ;
}
