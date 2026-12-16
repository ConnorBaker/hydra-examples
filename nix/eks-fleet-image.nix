{ hydra, pkgs }:
let
  inherit (pkgs) lib;
  system = pkgs.stdenv.hostPlatform.system;
  packages = hydra.packages.${system};
  programs = [
    packages.hydra-scheduler
    packages.hydra-scheduler-highs
    packages.hydra-evaluator-worker
    hydra.inputs.iets.packages.${system}.default
    packages.hydra-realization-worker
    packages.hydra-lean-runtime.components.hydra-web-gateway
    pkgs.nix
    pkgs.sqlite
    pkgs.kubectl
    pkgs.grpc-health-probe
    pkgs.bash
    pkgs.coreutils
    pkgs.jq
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
  publish = pkgs.writeShellApplication {
    name = "hydra-nix-publish";
    runtimeInputs = [
      pkgs.nix
      pkgs.jq
    ];
    text = ''
      if [[ "''${5:-}" != build ]]; then
        exec nix "$@"
      fi

      # The direct worker reads the original build JSON after this command
      # returns. Keep it intact and finish publication before reporting success.
      report=$(nix "$@")
      outputs=$(jq -er '
        [.[].outputs[]] |
        select(length > 0 and all(.[]; type == "string" and test("^/nix/store/[a-z0-9]{32}-[^/]+$"))) |
        unique[]
      ' <<<"$report")
      mapfile -t paths <<<"$outputs"
      store=$2
      nix --extra-experimental-features nix-command copy --from "$store" \
        --to "''${HYDRA_BINARY_CACHE}&secret-key=/run/hydra-cache/signing-key" "''${paths[@]}" >&2
      printf '%s\n' "$report"
    '';
  };
  root = pkgs.buildEnv {
    name = "hydra-fleet-root";
    paths = programs ++ [
      run
      publish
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
