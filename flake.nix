{
  description = "Hydra Recipes: AWS, Azure and Google Cloud deployments";

  inputs = {
    hydra.url = "github:ConnorBaker/hydra/c5bde5aaa8b426bc448d0f76707c2df1098610bc";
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
          {
            deployment,
            workload ? null,
          }:
          let
            group = import ./modules/ec2/inventory.nix {
              inherit
                lib
                deployment
                groupedPostgres
                workload
                ;
            };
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
          templates.project = {
            path = ./templates/project;
            description = "Independent Hydra Recipes consumer with two Nix builds";
          };
          nixosModules.ec2-capacity = import ./modules/ec2/capacity-service.nix {
            inherit hydra;
          };
          lib = {
            inherit eksFleet;
            mkWorkload =
              { system, configuration }:
              let
                pkgs = nixpkgs.legacyPackages.${system};
              in
              assert lib.hasSuffix "-linux" system;
              import ./nix/workload.nix { inherit groupedPostgres pkgs; } (configuration {
                inherit pkgs;
              });
            reviewChange = import ./modules/hydra/maintenance.nix {
              inherit lib groupedPostgres;
              recipesRevision = inputs.self.rev or null;
            };
            mkSite = import ./nix/site.nix {
              inherit hydra nixpkgs;
              recipes = inputs.self;
            };
            mkVmFleet = groupedSystems;
            mkKubernetes =
              args:
              import ./examples/eks-fleet/manifests.nix (
                args // { inherit lib groupedPostgres groupedKubernetes; }
              );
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
              groupedSystems { inherit deployment; };
            mkCloudFleet =
              deployment:
              assert deployment ? provider;
              groupedSystems { inherit deployment; };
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
            appsPkg = import ./nix/apps.nix { inherit pkgs source hydra; };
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
