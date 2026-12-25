{ pkgs }:
let
  program = pkgs.linkFarm "hydra-history-python" {
    "__main__.py" = ./history.py;
    "static_operator.py" = ../ec2/static_operator.py;
    "host_identity.py" = ../ec2/host_identity.py;
  };
  observer = pkgs.writeShellApplication {
    name = "observe-static-fleet";
    runtimeInputs = [
      pkgs.postgresql
      pkgs.jq
    ];
    text = builtins.readFile ../hydra/observe.sh;
  };
in
pkgs.writeShellApplication {
  name = "upgrade-history";
  runtimeInputs = [
    pkgs.postgresql
    observer
  ];
  text = ''
    umask 077
    exec ${pkgs.python3}/bin/python3 -I ${program} "$@"
  '';
}
