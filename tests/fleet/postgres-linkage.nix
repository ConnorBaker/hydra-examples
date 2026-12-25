# Opt-in, database-free H6 diagnostic for the actual packaged entry points.
# Report loader bindings, not a claim that a program negotiated TLS.
{ hydra, pkgs }:
let
  packages = hydra.packages.${pkgs.stdenv.hostPlatform.system};
  lean = packages.hydra-lean-runtime.interpreterFor [
    "services/managed-warm-worker-postgres/HydraManagedWarmWorkerPostgresMain.lean"
  ];
  inherit (pkgs.lib) getExe;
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
      scaler = [ (getExe packages.hydra-managed-warm-scaler-postgres) ];
      scheduler = [ (getExe packages.hydra-scheduler-postgres) ];
      reconciler = [ (getExe packages.hydra-evaluation-reconciler-postgres) ];
      evaluator = [ (getExe packages.hydra-evaluator-worker) ];
      worker = [ (getExe packages.hydra-managed-warm-worker-postgres) ];
      pod = [ (getExe packages.hydra-managed-warm-worker-postgres-pod) ];
    }
  );
in
pkgs.runCommand "hydra-postgres-linkage" { } ''
  ${pkgs.python3}/bin/python3 ${./postgres_linkage.py} ${commands} > "$out"
''
