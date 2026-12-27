{
  description = "Fresh grouped Hydra deployment recipes for AWS";

  inputs = {
    hydra.url = "github:ConnorBaker/hydra/ce70b077bea732e5d4a6668d5edbeb52f2855bae";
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
            inherit eksFleet;
            mkEc2Receiver = import ./examples/ec2-receiver {
              inherit lib;
              inherit (inputs.self.lib) mkStaticEc2;
            };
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
                        inherit name node;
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
          };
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
              inherit
                pkgs
                hydra
                nixpkgs
                appsPkg
                ;
              images = config.packages;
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
              import ./nix/packages.nix { inherit pkgs hydra system; }
            );
            checks = import ./nix/checks.nix {
              inherit
                pkgs
                system
                config
                lib
                hydra
                appsPkg
                commands
                source
                fixtures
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
