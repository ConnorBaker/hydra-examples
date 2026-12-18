{ inputs, ... }:
let
  inherit (inputs) hydra nixpkgs;
  system = "x86_64-linux";
  pkgs = nixpkgs.legacyPackages.${system};
  fixture = {
    profile = "nixos-ha";
    region = "us-east-2";
    cache_bucket = "hydra-fixture-cache";
    writer = "writer.hydra.internal";
    execution = "10.42.0.20";
    ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAII3HyM8AJ1OFj0dHKk7aE93WlAsKTPOGn5kAhyxnoR8b fixture";
    nodes = {
      db1 = {
        role = "database";
        ip = "10.42.0.30";
      };
      db2 = {
        role = "database";
        ip = "10.42.1.30";
      };
      db3 = {
        role = "database";
        ip = "10.42.2.30";
      };
      front1 = {
        role = "frontend";
        ip = "10.42.0.21";
      };
      front2 = {
        role = "frontend";
        ip = "10.42.1.21";
      };
      execution = {
        role = "execution";
        ip = "10.42.0.20";
      };
    };
  };
  mkFleet =
    settings:
    let
      args = { inherit hydra settings; };
      roles = import (hydra + "/examples/managed-cloud/roles.nix") {
        inherit hydra;
        inherit (settings) writer;
        executor = settings.execution;
      };
    in
    builtins.mapAttrs (
      name: node:
      nixpkgs.lib.nixosSystem {
        inherit system;
        modules = [
          (import ./ec2.nix (args // { inherit name node; }))
          (
            if node.role == "database" then
              import ./patroni.nix (args // { inherit name; })
            else
              roles.${node.role}
          )
        ];
      }
    ) settings.nodes;
  mkImage = settings: import ./eks-image.nix { inherit hydra pkgs settings; };
in
{
  flake.lib.aws = {
    inherit mkFleet mkImage;
    mkObjects = import ./eks-objects.nix;
  };

  flake.nixosConfigurations = mkFleet fixture;

  perSystem =
    { system, pkgs, ... }:
    {
      packages = nixpkgs.lib.optionalAttrs (system == "x86_64-linux") {
        eks-fleet-image = import ./eks-fleet-image.nix { inherit hydra pkgs; };
        eks-fleet-worker-image = hydra.packages.${system}.hydra-managed-warm-worker-postgres-pod-image;
      };
      checks = nixpkgs.lib.optionalAttrs (system == "x86_64-linux") {
        builder-cache = import ./cache-publisher-test.nix { inherit hydra pkgs; };
        eks-fleet-postgres = import ./eks-fleet-postgres-test.nix { inherit hydra pkgs; };
        eks-fleet-config =
          pkgs.runCommand "hydra-eks-fleet-config" { nativeBuildInputs = [ pkgs.python3 ]; }
            ''
              export PYTHONDONTWRITEBYTECODE=1
              python -m unittest discover -s ${../aws/eks-fleet}
              touch "$out"
            '';
        aws-config =
          let
            fleet = mkFleet fixture;
            database = fleet.db1.config;
            execution = fleet.execution.config;
            frontend = fleet.front1.config;
            objects = import ./eks-objects.nix {
              image = "example.invalid/hydra@sha256:${nixpkgs.lib.concatStrings (nixpkgs.lib.replicate 64 "0")}";
            };
          in
          assert database.services.patroni.settings.bootstrap.dcs.synchronous_mode_strict;
          assert database.services.etcd.enable;
          assert execution.systemd.services.hydra-cloud-worker.serviceConfig.ExecStart != "";
          assert builtins.elem "hydra-cache-publish.socket"
            execution.systemd.services.hydra-cloud-worker.requires;
          assert execution.systemd.sockets.hydra-cache-publish.socketConfig.SocketMode == "0600";
          assert !(frontend.systemd.sockets ? hydra-cache-publish);
          assert frontend.systemd.services.hydra-cloud-controller.serviceConfig.User == "hydra-cloud";
          assert (builtins.elem 8080 frontend.networking.firewall.allowedTCPPorts);
          assert (builtins.length objects.items == 4);
          pkgs.runCommand "hydra-aws-config" { } "touch $out";
      };
    };
}
