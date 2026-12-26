{
  description = "Deployable examples for the Hydra denotational-design branch";

  inputs = {
    hydra.url = "github:ConnorBaker/hydra/57fd6fd54a3a5f9caa45639606a4cc288ccefe61";
    # No implicit upgrade of the fixed EC2 deployment or its existing histories.
    hydra-fixed = {
      url = "github:ConnorBaker/hydra/d289fb7744b1b96fd493f43f8458244e10880e95";
      # Both published sources have the identical flake.lock.
      inputs = {
        crane.follows = "hydra/crane";
        flake-compat.follows = "hydra/flake-compat";
        iets.follows = "hydra/iets";
        nix.follows = "hydra/nix";
        nix-eval-jobs.follows = "hydra/nix-eval-jobs";
        nix-grpc-store.follows = "hydra/nix-grpc-store";
        nixpkgs.follows = "hydra/nixpkgs";
        treefmt-nix.follows = "hydra/treefmt-nix";
        tribuchet.follows = "hydra/tribuchet";
      };
    };
    nixpkgs.follows = "hydra/nixpkgs";
    flake-parts.url = "github:hercules-ci/flake-parts";
    flake-parts.inputs.nixpkgs-lib.follows = "nixpkgs";
    treefmt-nix.follows = "hydra/treefmt-nix";
  };

  outputs =
    inputs@{ flake-parts, treefmt-nix, ... }:
    flake-parts.lib.mkFlake { inherit inputs; } (
      let
        inherit (inputs) hydra nixpkgs;
        inherit (nixpkgs) lib;
        eksFleet = import ./examples/eks-fleet/manifests.nix { inherit lib; };
        mkEc2Fleet =
          settings:
          assert lib.assertMsg (
            !(settings ? static_fleet) && !(settings ? shared_evaluation)
          ) "Use mkStaticEc2 for grouped inventory, not the fixed installer";
          let
            hydra = inputs.hydra-fixed;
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
              system = "x86_64-linux";
              modules = [
                (import ./modules/nixos/ec2.nix (args // { inherit name node; }))
                (
                  if node.role == "database" then
                    import ./modules/nixos/patroni.nix (args // { inherit name; })
                  else
                    roles.${node.role}
                )
              ];
            }
          ) settings.nodes;
        nixosHaFixture = import ./nix/fixed-fleet.nix;
      in
      {
        systems = [
          "x86_64-linux"
          "aarch64-linux"
          "aarch64-darwin"
        ];
        imports = [ treefmt-nix.flakeModule ];

        flake = {
          nixosModules.ec2-capacity = import ./modules/ec2/capacity-service.nix;
          lib = {
            inherit mkEc2Fleet eksFleet;
            mkStaticEc2 =
              deployment:
              let
                group = import ./modules/ec2/inventory.nix { inherit lib deployment; };
              in
              group
              // {
                databaseSystems = lib.mapAttrs (
                  name: node:
                  nixpkgs.lib.nixosSystem {
                    system = "x86_64-linux";
                    modules = [
                      { services.amazon-ssm-agent.enable = true; }
                      (import ./modules/nixos/ec2.nix {
                        inherit hydra name node;
                        settings = deployment;
                      })
                      (import ./modules/nixos/patroni.nix {
                        inherit hydra name;
                        settings = deployment;
                      })
                    ];
                  }
                ) group.databases;
                applicationSystems = import ./modules/ec2/applications.nix {
                  inherit
                    hydra
                    nixpkgs
                    deployment
                    group
                    ;
                };
              };
            mkStaticInventory = args: import ./modules/nixos/fleet-inventory.nix (args // { inherit lib; });
            mkHydraFleet = args: import ./modules/hydra (args // { inherit lib; });
          };
          nixosConfigurations = mkEc2Fleet nixosHaFixture;
        };

        perSystem =
          {
            config,
            system,
            pkgs,
            ...
          }:
          let
            # Use a Git flake reference, never path:. on an operator checkout
            # containing local state. EKS deploys from nix/eks-renderer.nix.
            source = inputs.self.outPath;
            appsPkg = import ./nix/apps.nix { inherit pkgs source; };
            commands = import ./nix/commands.nix { inherit pkgs appsPkg lib; };
            fixtures = import ./nix/fixtures.nix {
              inherit pkgs system hydra;
              fixedHydra = inputs.hydra-fixed;
            };
          in
          {
            treefmt = {
              projectRootFile = "flake.nix";
              programs.nixfmt.enable = true;
              programs.terraform = {
                enable = true;
                package = pkgs.opentofu;
              };
            };

            inherit (commands) apps;
            packages = lib.optionalAttrs (system == "x86_64-linux") (
              import ./nix/packages.nix {
                inherit
                  pkgs
                  hydra
                  system
                  config
                  appsPkg
                  nixpkgs
                  fixtures
                  ;
              }
            );
            checks = import ./nix/checks.nix {
              inherit
                pkgs
                system
                config
                lib
                hydra
                nixpkgs
                appsPkg
                commands
                source
                fixtures
                mkEc2Fleet
                nixosHaFixture
                eksFleet
                ;
            };

            devShells.default = pkgs.mkShell {
              packages = with pkgs; [
                awscli2
                curl
                jq
                kubectl
                kubernetes-helm
                openssl
                opentofu
                postgresql
                python3
                skopeo
                ssm-session-manager-plugin
                statix
                tflint
              ];
            };
          };
      }
    );
}
