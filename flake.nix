{
  description = "Hydra deployment recipes for AWS, Azure and Google Cloud";

  inputs = {
    hydra.url = "github:ConnorBaker/hydra/67d9c6f4e08e9884d8e7da48c15219b19cf3e32a";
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
        inherit (hydra.lib) groupedPostgres groupedKubernetes;
        groupedSystems =
          deployment:
          let
            group = import ./modules/ec2/inventory.nix { inherit lib deployment groupedPostgres; };
          in
          group
          // {
            databaseSystems = lib.mapAttrs (
              name: node:
              nixpkgs.lib.nixosSystem {
                system = "x86_64-linux";
                modules = [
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
        eksFleet = import ./examples/eks-fleet/manifests.nix {
          inherit lib groupedPostgres groupedKubernetes;
        };
      in
      {
        systems = [
          "x86_64-linux"
          "aarch64-linux"
          "aarch64-darwin"
        ];
        imports = [ treefmt-nix.flakeModule ];

        flake = {
          nixosModules.ec2-capacity = import ./modules/ec2/capacity-service.nix {
            inherit hydra;
          };
          lib = {
            inherit eksFleet;
            mkEc2Receiver = import ./examples/ec2-receiver {
              inherit lib;
              inherit (inputs.self.lib) mkStaticEc2;
            };
            mkCloudReceiver = import ./examples/ec2-receiver {
              inherit lib;
              mkStaticEc2 = inputs.self.lib.mkCloudFleet;
            };
            mkStaticEc2 =
              deployment:
              assert !(deployment ? provider);
              groupedSystems deployment;
            mkCloudFleet =
              deployment:
              assert deployment ? provider;
              groupedSystems deployment;
            mkCloudImage =
              { provider, ssh_public_key }:
              assert builtins.elem provider [
                "azure"
                "gcp"
              ];
              assert
                builtins.match "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}( [[:print:]]+)?" ssh_public_key
                != null;
              (nixpkgs.lib.nixosSystem {
                system = "x86_64-linux";
                modules = [
                  (import ./modules/nixos/cloud.nix {
                    settings = { inherit provider ssh_public_key; };
                    name = "bootstrap";
                  })
                ];
              }).config.system.build.image;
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
            appsPkg = import ./nix/apps.nix {
              inherit
                pkgs
                source
                groupedPostgres
                groupedKubernetes
                ;
              inherit (hydra.lib) groupedChart groupedJSON;
              inherit (hydra.lib) fleetObserver fleetBootstrap;
              fleetObserve = hydra.packages.${system}.hydra-fleet-observe;
            };
            commands = import ./nix/commands.nix { inherit pkgs appsPkg lib; };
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
            packages = lib.optionalAttrs (lib.hasSuffix "-linux" system) (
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
