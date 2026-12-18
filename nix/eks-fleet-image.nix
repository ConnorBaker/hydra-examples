{ hydra, pkgs }:
let
  inherit (pkgs) lib;
  system = pkgs.stdenv.hostPlatform.system;
  packages = hydra.packages.${system};
  programs = [
    packages.hydra-scheduler
    packages.hydra-scheduler-postgres
    packages.hydra-scheduler-highs
    packages.hydra-evaluator-worker
    packages.hydra-evaluation-reconciler-postgres
    packages.hydra-managed-warm-setup-postgres
    packages.hydra-managed-warm-scaler-postgres
    packages.hydra-managed-warm-issuer-postgres
    hydra.inputs.iets.packages.${system}.default
    packages.hydra-realization-worker
    packages.hydra-lean-runtime.components.hydra-web-gateway
    pkgs.nix
    pkgs.postgresql_17
    pkgs.sqlite
    pkgs.kubectl
    pkgs.grpc-health-probe
    pkgs.bash
    pkgs.coreutils
    pkgs.python3
    pkgs.socat
  ];
  job =
    lane:
    pkgs.writeText "hydra-fleet-${lane}.nix" ''
      let
        bash = builtins.storePath "${pkgs.bash}";
        tools = builtins.storePath "${pkgs.coreutils}";
      in {
        ci.job = derivation {
          name = "hydra-fleet-${lane}";
          system = "x86_64-linux";
          builder = bash + "/bin/bash";
          allowSubstitutes = false;
          args = [ "-ec" "\"$1/bin/sleep\" 75; printf '%s\\n' ${lane} > \"$out\"" "--" tools ];
        };
      }
    '';
  sources = pkgs.linkFarm "hydra-fleet-jobs" {
    "a.nix" = job "a";
    "b.nix" = job "b";
  };
  run = pkgs.writeShellScriptBin "hydra-fleet" ''
    export HYDRA_JOB_SOURCES=${sources}
    export HYDRA_INPUTS_BASH=${builtins.unsafeDiscardStringContext (toString pkgs.bash)}
    export HYDRA_INPUTS_COREUTILS=${builtins.unsafeDiscardStringContext (toString pkgs.coreutils)}
    exec ${lib.getExe pkgs.python3} ${../aws/eks-fleet/runtime.py} "$@"
  '';
  cache = import ./cache-publisher.nix { inherit lib pkgs; };
  root = pkgs.buildEnv {
    name = "hydra-fleet-root";
    paths = programs ++ [
      run
      cache.direct
      pkgs.dockerTools.fakeNss
      pkgs.dockerTools.caCertificates
    ];
    pathsToLink = [
      "/bin"
      "/etc"
    ];
  };
in
pkgs.dockerTools.buildLayeredImage {
  name = "hydra-eks-fleet";
  tag = "example";
  contents = [ root ];
  config = {
    Entrypoint = [ "/bin/hydra-fleet" ];
    Env = [
      "PATH=/bin"
      "HOME=/tmp"
      "NIX_CONFIG=experimental-features = nix-command flakes"
      "SSL_CERT_FILE=/etc/ssl/certs/ca-bundle.crt"
      "NIX_SSL_CERT_FILE=/etc/ssl/certs/ca-bundle.crt"
      "AWS_CA_BUNDLE=/etc/ssl/certs/ca-bundle.crt"
      "IETS_NIX_FALLBACK=never"
    ];
  };
}
