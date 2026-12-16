{
  description = "Deployable examples for the Hydra denotational-design branch";

  inputs = {
    hydra.url = "github:ConnorBaker/hydra/682e5c068e424553db5899af3f57bc8cde0d9a57";
    nixpkgs.follows = "hydra/nixpkgs";
    flake-parts.url = "github:hercules-ci/flake-parts";
    flake-parts.inputs.nixpkgs-lib.follows = "nixpkgs";
    treefmt-nix.follows = "hydra/treefmt-nix";
  };

  outputs =
    inputs@{ flake-parts, treefmt-nix, ... }:
    flake-parts.lib.mkFlake { inherit inputs; } {
      systems = [
        "x86_64-linux"
        "aarch64-linux"
        "aarch64-darwin"
      ];
      imports = [
        treefmt-nix.flakeModule
        ./nix/aws.nix
      ];
      perSystem =
        { pkgs, ... }:
        {
          treefmt = {
            projectRootFile = "flake.nix";
            programs.nixfmt.enable = true;
            programs.terraform = {
              enable = true;
              package = pkgs.opentofu;
            };
          };
          checks.terraform-lint =
            pkgs.runCommand "hydra-terraform-lint" { nativeBuildInputs = [ pkgs.tflint ]; }
              ''
                cd ${./aws}
                tflint --recursive --config "$PWD/.tflint.hcl"
                touch "$out"
              '';
          checks.nix-lint = pkgs.runCommand "hydra-nix-lint" { nativeBuildInputs = [ pkgs.statix ]; } ''
            statix check ${./.}
            touch "$out"
          '';
          devShells.default = pkgs.mkShell {
            packages = with pkgs; [
              awscli2
              curl
              jq
              kubectl
              kubernetes-helm
              openssl
              opentofu
              postgresql_17
              python3
              skopeo
              ssm-session-manager-plugin
              statix
              tflint
            ];
          };
        };
    };
}
