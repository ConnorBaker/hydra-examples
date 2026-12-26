{
  pkgs,
  appsPkg,
  lib,
}:
let
  ec2Python = pkgs.python3.withPackages (p: [ p.botocore ]);
  preflightProgram = pkgs.linkFarm "hydra-ec2-preflight-python" {
    "__main__.py" = ../modules/ec2/termination.py;
    "host_identity.py" = ../modules/ec2/host_identity.py;
  };
  ec2Preflight = pkgs.writeShellApplication {
    name = "check-ec2-termination";
    text = ''
      exec ${ec2Python}/bin/python3 -I ${preflightProgram} "$@"
    '';
  };
  mkApp = description: drv: {
    type = "app";
    program = lib.getExe drv;
    meta.description = description;
  };
in
{
  inherit ec2Python ec2Preflight;
  apps = {
    upgrade-history = mkApp "Archive drained v1 and fence retries from a fresh v2 group" (
      import ../modules/history { inherit pkgs; }
    );
    check-ec2-termination = mkApp "Read-only EC2 termination preflight for a grouped systemd fleet" ec2Preflight;
    deploy-eks-fleet = mkApp "Bootstrap, install, smoke-test, and operate examples/eks-fleet" appsPkg.deployEksFleet;
    deploy-ec2 = mkApp "Fetch, install, bootstrap, and verify examples/nixos-ha and examples/managed-ec2" appsPkg.deployEc2;
    test-terraform = mkApp "Validate, test, and lint all example OpenTofu roots" appsPkg.testTerraform;
  };
}
