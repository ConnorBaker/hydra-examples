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
  apps = rec {
    vm = deploy-ec2;
    kubernetes = deploy-eks-fleet;
    check-ec2-termination = mkApp "Read-only EC2 termination preflight for a grouped systemd fleet" ec2Preflight;
    deploy-eks-fleet = mkApp "Operate grouped EKS, AKS and GKE deployments" appsPkg.deployEksFleet;
    deploy-ec2 = mkApp "Install and verify grouped AWS, Azure and Google Cloud VMs" appsPkg.deployEc2;
    test-terraform = mkApp "Validate, test, and lint all example OpenTofu roots" appsPkg.testTerraform;
  };
}
