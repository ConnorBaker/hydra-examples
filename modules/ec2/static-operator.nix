{
  pkgs,
  fixture ? null,
  fleetSource ? null,
  fleetObserver,
}:
let
  grouped = fleetSource != null;
  python = if grouped then pkgs.python3.withPackages (p: [ p.psycopg2 ]) else pkgs.python3;
  program = pkgs.linkFarm "hydra-${if grouped then "distributed" else "static"}-operator-python" (
    {
      "__main__.py" = if grouped then ./distributed.py else ./static_operator.py;
      "host_identity.py" = ./host_identity.py;
      "ssh_transport.py" = ./ssh_transport.py;
      "cli.py" = ./cli.py;
    }
    // pkgs.lib.optionalAttrs grouped {
      "static_operator.py" = ./static_operator.py;
      "ec2_boot.py" = ./ec2_boot.py;
      "observer.py" = ./observer.py;
      "coordination.py" = ./coordination.py;
      "cloud_vm.py" = ./cloud_vm.py;
      postgres = fleetObserver;
      "grant-capacity.sql" = ./grant-capacity.sql;
      "runner.py" = ../hydra/runner.py;
    }
  );
  # Inline the shared input: the same file runs on hosts and in the bootstrap Pod.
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
      ${builtins.readFile ../hydra/bootstrap-rds.sql}
      \echo initialized
    \endif
  '';
  observer = pkgs.writeShellApplication {
    name = "observe-static-fleet";
    runtimeInputs = [
      pkgs.postgresql
      pkgs.jq
    ];
    text = ''
      readonly FLEET_INSPECT=${fleetObserver}/fleet-inspect.sql
    ''
    + builtins.readFile ../hydra/observe.sh;
  };
in
assert pkgs.lib.assertMsg (builtins.pathExists (
  fleetObserver + "/fleet-inspect.sql"
)) "The pinned Hydra release must provide fleet inspection";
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
