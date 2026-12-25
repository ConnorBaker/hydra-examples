# Only for the peer-loss VM suite. Exercise the operator's real EC2 transport,
# including OpenSSH %-expansion and host verification, without an AWS client,
# account, credentials or Session Manager plugin. The stub can reach only the
# six application VMs on the NixOS test network.
{ pkgs, roles }:
let
  inherit (pkgs) lib;
  hosts = builtins.listToAttrs (
    lib.imap1 (
      n: name:
      lib.nameValuePair name (roles.${name} // { instance_id = "i-${lib.fixedWidthNumber 17 n}"; })
    ) (builtins.attrNames roles)
  );
  region = "us-east-2";
  stub = pkgs.writeShellApplication {
    name = "aws";
    text = ''
      [[ $# == 10 && $* == "--region ${region} ssm start-session --target $6 --document-name AWS-StartSSHSession --parameters portNumber=22" ]]
      case "$6" in
      ${lib.concatStringsSep "\n" (
        lib.mapAttrsToList (name: host: "${host.instance_id}) target=${name} ;;") hosts
      )}
      *) exit 11 ;;
      esac
      if [[ $target == control && -e /run/misroute ]]; then
        target=peer
      fi
      echo "$6 $target" >> /run/session-targets
      exec ${pkgs.socat}/bin/socat STDIO "TCP4:$target:22"
    '';
  };
  operator = import ../../modules/ec2/static-operator.nix {
    pkgs = pkgs // {
      awscli2 = stub;
      ssm-session-manager-plugin = pkgs.writeShellScriptBin "session-manager-plugin" "exit 99";
    };
  };
in
{
  inherit hosts;
  scaleIn =
    let
      python = pkgs.python3.withPackages (p: [
        p.botocore
        p.psycopg2
      ]);
      program = pkgs.linkFarm "hydra-scale-in-lab" {
        "__main__.py" = ./scale_in.py;
        "capacity.py" = ../ec2/capacity.py;
        "elected.py" = ../ec2/elected.py;
        "simulated_provider.py" = ../ec2/simulated_provider.py;
        "host_identity.py" = ../../modules/ec2/host_identity.py;
        "termination.py" = ../../modules/ec2/termination.py;
      };
    in
    pkgs.writeShellScriptBin "simulate-drain" ''
      export AWS_EC2_METADATA_DISABLED=true
      exec ${python}/bin/python3 -I ${program} "$@"
    '';
  provider =
    let
      python = pkgs.python3.withPackages (p: [ p.botocore ]);
      program = pkgs.linkFarm "hydra-simulated-ec2" {
        "__main__.py" = ./provider.py;
        "host_identity.py" = ../../modules/ec2/host_identity.py;
        "termination.py" = ../../modules/ec2/termination.py;
      };
    in
    pkgs.writeShellScriptBin "simulate-ec2" ''
      export AWS_EC2_METADATA_DISABLED=true
      exec ${python}/bin/python3 -I ${program}
    '';
  cli =
    fixture:
    pkgs.writeShellScriptBin "ssm-operator" ''
      exec ${operator}/bin/hydra-static-operator "$@" < ${
        pkgs.writeText "ssm-inventory.json" (builtins.toJSON (fixture // { inherit region; }))
      }
    '';
}
