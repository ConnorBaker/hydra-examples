# Opt-in, database-free H6 diagnostic for the actual packaged entry points.
# Report loader bindings, not a claim that a program negotiated TLS.
{ hydra, pkgs }:
let
  packages = hydra.packages.${pkgs.stdenv.hostPlatform.system};
  lean = packages.hydra-lean-runtime.interpreterFor [
    "services/managed-warm-worker-postgres/HydraManagedWarmWorkerPostgresMain.lean"
  ];
  # Query the documented help path; a missing CONFIG is a parser error,
  # not a uniform interface across the services.
  help = package: [
    (pkgs.lib.getExe package)
    "--help"
  ];
  commands = pkgs.writeText "postgres-linkage.json" (
    builtins.toJSON {
      psql = [
        "${pkgs.postgresql}/bin/psql"
        "--version"
      ];
      interpreter = [
        "${lean}/bin/hydra-lean"
        "--version"
      ];
      scaler = help packages.hydra-managed-warm-scaler-postgres;
      scheduler = help packages.hydra-scheduler-postgres;
      reconciler = help packages.hydra-evaluation-reconciler-postgres;
      evaluator = help packages.hydra-evaluator-worker;
      worker = help packages.hydra-managed-warm-worker-postgres;
      pod = help packages.hydra-managed-warm-worker-postgres-pod;
    }
  );
in
pkgs.runCommand "hydra-postgres-linkage" { } ''
  ${pkgs.python3}/bin/python3 ${./postgres_linkage.py} ${commands} > "$out"
''
