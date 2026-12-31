{
  pkgs,
  fixture ? null,
  fleetSource ? null,
  hydra,
  workload ? null,
}:
let
  inherit (hydra.lib) fleetObserver fleetBootstrap;
  guest = fixture != null;
  python = if guest then pkgs.python3 else pkgs.python3.withPackages (p: [ p.psycopg2 ]);
  program = pkgs.linkFarm "hydra-fleet-operator-python" (
    {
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
    }
    // pkgs.lib.optionalAttrs (workload != null) {
      "workload.json" = pkgs.writeText "workload.json" (builtins.toJSON workload);
    }
  );
in
assert pkgs.lib.assertMsg (builtins.pathExists (
  fleetObserver + "/fleet-inspect.sql"
)) "The pinned Hydra release must provide fleet inspection";
assert guest == (fleetSource == null);
pkgs.writeShellApplication {
  passthru.bootstrap = fleetBootstrap;
  name = "hydra-fleet-operator";
  runtimeInputs = [
    pkgs.openssh
    pkgs.nix
    pkgs.postgresql
    hydra.packages.${pkgs.stdenv.hostPlatform.system}.hydra-fleet-observe
  ]
  ++ pkgs.lib.optionals (!guest) [
    pkgs.coreutils # SSH LocalCommand signals readiness with touch.
    pkgs.openssl
    pkgs.awscli2
    pkgs.ssm-session-manager-plugin
  ];
  runtimeEnv = {
    HYDRA_STATIC_BOOTSTRAP = "${fleetBootstrap}";
  }
  // pkgs.lib.optionalAttrs (!guest) { HYDRA_FLAKE = "${fleetSource}"; };
  text =
    let
      command = ''
        export HYDRA_VM_WORKLOAD=${pkgs.lib.escapeShellArg (builtins.toJSON workload)}
        exec ${python}/bin/python3 -I ${program}'';
    in
    if guest then
      ''${command} fixture "$@" < ${pkgs.writeText "fixture-inventory.json" (builtins.toJSON fixture)}''
    else
      ''${command} ec2 "$@"'';
}
