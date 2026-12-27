{
  pkgs,
  fixture ? null,
  fleetSource ? null,
}:
let
  grouped = fleetSource != null;
  python = if grouped then pkgs.python3.withPackages (p: [ p.psycopg2 ]) else pkgs.python3;
  program =
    if grouped then
      pkgs.linkFarm "hydra-distributed-operator-python" {
        "__main__.py" = ./distributed.py;
        "ec2_boot.py" = ./ec2_boot.py;
        "observer.py" = ./observer.py;
        "coordination.py" = ./coordination.py;
        "grant-observer.sql" = ./grant-observer.sql;
        "grant-retirement-audit.sql" = ./grant-retirement-audit.sql;
        "grant-release-audit.sql" = ./grant-release-audit.sql;
        "grant-settlement-audit.sql" = ./grant-settlement-audit.sql;
        "grant-capacity.sql" = ./grant-capacity.sql;
        "runner.py" = ../hydra/runner.py;
        "static_operator.py" = ./static_operator.py;
        "host_identity.py" = ./host_identity.py;
        "ssh_transport.py" = ./ssh_transport.py;
        "cli.py" = ./cli.py;
      }
    else
      pkgs.linkFarm "hydra-static-operator-python" {
        "__main__.py" = ./static_operator.py;
        "host_identity.py" = ./host_identity.py;
        "ssh_transport.py" = ./ssh_transport.py;
        "cli.py" = ./cli.py;
      };
  # Acquire the same session lock as the shared SQL, without a gap between
  # the empty-cluster check and the first CREATE. The first reconnect in
  # that script releases the remaining hold after all DBs have been created.
  bootstrap = pkgs.writeText "static-bootstrap.sql" ''
    SELECT pg_advisory_lock(71564371);
    SELECT EXISTS (SELECT FROM pg_database WHERE datname IN
      ('source_a','source_b','ledger_a','ledger_b','managed','journal_a','journal_b'))
      OR EXISTS (SELECT FROM pg_roles WHERE rolname IN
      ('hydra_control','hydra_worker','hydra_managed_owner','hydra_eval_a','hydra_eval_b'${pkgs.lib.optionalString grouped ", 'hydra_observer', 'hydra_capacity'"}))
      AS occupied \gset
    \if :occupied
      \echo occupied
    \else
      \i ${../hydra/bootstrap-rds.sql}
      \echo initialized
    \endif
  '';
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
  passthru = { inherit bootstrap; };
  name = if grouped then "hydra-fleet-operator" else "hydra-static-operator";
  runtimeInputs = [
    pkgs.openssh
    pkgs.nix
    pkgs.postgresql
    observer
  ]
  ++ pkgs.lib.optionals grouped [
    pkgs.coreutils # SSH LocalCommand signals readiness with touch.
    pkgs.openssl
  ]
  ++ pkgs.lib.optionals (fixture == null) [
    pkgs.awscli2
    pkgs.ssm-session-manager-plugin
  ];
  text = ''
    export HYDRA_STATIC_BOOTSTRAP=${bootstrap}
    ${pkgs.lib.optionalString grouped "export HYDRA_FLAKE=${fleetSource}\n    "}exec ${python}/bin/python3 -I ${program} ${
      if fixture == null then "ec2" else "fixture"
    } "$@" ${
      pkgs.lib.optionalString (
        fixture != null
      ) "< ${pkgs.writeText "fixture-inventory.json" (builtins.toJSON fixture)}"
    }
  '';
}
