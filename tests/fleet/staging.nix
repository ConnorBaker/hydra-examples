{ hydra, pkgs }:
let
  leaf = pkgs.writeText "staged-leaf" "payload";
  closure = pkgs.closureInfo { rootPaths = [ leaf ]; };
  lean = hydra.packages.${pkgs.stdenv.hostPlatform.system}.hydra-lean-runtime.interpreterFor [
    "services/managed-warm-worker-postgres/HydraManagedWarmWorkerPostgresMain.lean"
  ];
in
pkgs.runCommand "hydra-input-staging" {
  STAGED_LEAF = leaf;
  STAGED_CLOSURE = closure;
  STAGING_RUNTIME = lean;
  STAGING_PROBE = ./Staging.lean;
  STAGING_NIX = pkgs.nix;
  nativeBuildInputs = [
    pkgs.nix
    pkgs.jq
  ];
} (builtins.readFile ./staging.sh)
