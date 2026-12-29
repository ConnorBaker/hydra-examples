{
  pkgs,
  fixture ? null,
  fleetSource ? null,
  fleetObserver,
  fleetObservation,
  fleetBootstrap,
}:
let
  guest = fixture != null;
  python = if guest then pkgs.python3 else pkgs.python3.withPackages (p: [ p.psycopg2 ]);
  program = pkgs.linkFarm "hydra-fleet-operator-python" {
    "__main__.py" = ./distributed.py;
    "static_operator.py" = ./static_operator.py;
    "host_identity.py" = ./host_identity.py;
    "ssh_transport.py" = ./ssh_transport.py;
    "cli.py" = ./cli.py;
    "ec2_boot.py" = ./ec2_boot.py;
    "observer.py" = ./observer.py;
    "coordination.py" = ./coordination.py;
    "cloud_vm.py" = ./cloud_vm.py;
    postgres = fleetObserver;
    "grant-capacity.sql" = ./grant-capacity.sql;
    "runner.py" = ../hydra/runner.py;
  };
  bootstrap = fleetBootstrap;
  observer = pkgs.writeShellApplication {
    name = "observe-static-fleet";
    runtimeInputs = [
      pkgs.postgresql
      pkgs.jq
    ];
    text = ''
      readonly FLEET_INSPECT=${fleetObserver}/fleet-inspect.sql
    ''
    + builtins.readFile fleetObservation;
  };
in
assert pkgs.lib.assertMsg (builtins.pathExists (
  fleetObserver + "/fleet-inspect.sql"
)) "The pinned Hydra release must provide fleet inspection";
assert guest == (fleetSource == null);
pkgs.writeShellApplication {
  passthru = { inherit bootstrap; };
  name = "hydra-fleet-operator";
  runtimeInputs = [
    pkgs.openssh
    pkgs.nix
    pkgs.postgresql
    observer
  ]
  ++ pkgs.lib.optionals (!guest) [
    pkgs.coreutils # SSH LocalCommand signals readiness with touch.
    pkgs.openssl
    pkgs.awscli2
    pkgs.ssm-session-manager-plugin
  ];
  runtimeEnv = {
    HYDRA_STATIC_BOOTSTRAP = "${bootstrap}";
  }
  // pkgs.lib.optionalAttrs (!guest) { HYDRA_FLAKE = "${fleetSource}"; };
  text =
    let
      command = "exec ${python}/bin/python3 -I ${program}";
    in
    if guest then
      ''${command} fixture "$@" < ${pkgs.writeText "fixture-inventory.json" (builtins.toJSON fixture)}''
    else
      ''${command} ec2 "$@"'';
}
