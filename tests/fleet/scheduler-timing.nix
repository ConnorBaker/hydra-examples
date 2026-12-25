# Optional measurement only. Time the exact group service call sites from
# the locked input. Do not fork scheduler logic or substitute these programs
# for the packaged services in deployment or acceptance checks.
{ hydra, pkgs }:
let
  inherit (pkgs) lib;
  scheduler = "services/scheduler-postgres/HydraSchedulerPostgresMain.lean";
  planner = "services/scheduler-highs/HydraSchedulerHighsMain.lean";
  runtime = hydra.packages.${pkgs.stdenv.hostPlatform.system}.hydra-lean-runtime;
  lean = runtime.interpreterFor [
    scheduler
    planner
  ];
  worker = runtime.interpreterFor [
    "services/managed-warm-worker-postgres/HydraManagedWarmWorkerPostgresMain.lean"
    scheduler
  ];
  claim = pkgs.writeShellScript "occupy" ''
    exec ${worker}/bin/hydra-lean --run ${./Claim.lean} "$@"
  '';
  # Fail at evaluation if the measurement boundaries move after a pin change.
  source = path: lib.removePrefix "module\n" (builtins.readFile "${hydra}/${path}");
  timed =
    text: edits:
    let
      keys = builtins.attrNames edits;
    in
    assert lib.all (
      key:
      lib.assertMsg (
        lib.length (lib.splitString key text) == 2
      ) "Expected one scheduler measurement anchor: ${key}"
    ) keys;
    lib.replaceStrings keys (map (k: edits.${k}) keys) text;
  instant = label: ''IO.eprintln s!"BENCH ${label} {← IO.monoNanosNow}"'';
  # The CLI now imports runGroupFleet. Measure exactly that definition in
  # its original namespace with the same dependencies and both CLI routes.
  group = source "packages/control/elasticity/implementations/scheduler-postgres/HydraElasticitySchedulerPostgres/GroupFleet/Runtime.lean";
  between =
    left: right:
    let
      parts = lib.splitString left group;
      rest = lib.splitString right (lib.last parts);
    in
    assert lib.length parts == 2 && lib.length rest == 2;
    left + lib.head rest;
  definition =
    between "namespace Hydra.Controller.SchedulerPostgresHost.GroupFleet" "-- Observation transactions"
    + between "def runGroupFleet " "def replanSetup ";
  pass = timed definition {
    "def runGroupFleet " = "def measuredGroupFleet ";
    "  ManagedWarm.validateInventoryBatch realizationBatch\n  let some firstLane" =
      "  ${instant "setup"}\n  ManagedWarm.validateInventoryBatch realizationBatch\n  let some firstLane";
    "  g.verify realizationBatch" = "  g.verify realizationBatch\n  ${instant "admit"}";
    "if !snapshot.requests.isEmpty then request snapshot else return snapshot.plan" = ''
      if !snapshot.requests.isEmpty then
                ${instant "request"}
                let choice ← request snapshot
                ${instant "reply"}
                return choice
              else return snapshot.plan'';
    "    fun _ => g.visitPage realizationBatch (some laneMeta)" =
      "    fun _ => do\n      ${instant "visit"}\n      g.visitPage realizationBatch (some laneMeta)\n  ${instant "end"}";
  };
  schedule = pkgs.writeText (baseNameOf scheduler) (
    timed (source scheduler) {
      "private def execute :" =
        pass + "end Hydra.Controller.SchedulerPostgresHost.GroupFleet\n\nprivate def execute :";
      "runGroupFleet psql nixStore #[" = "measuredGroupFleet psql nixStore #[";
      "runGroupFleet psql nixStore c.lanes" = "measuredGroupFleet psql nixStore c.lanes";
    }
  );
  advise = pkgs.writeText (baseNameOf planner) (
    timed (source planner) {
      "  match ← Highs.solve config snapshot with" =
        "  ${instant "model"}\n  let result ← Highs.solve config snapshot\n  ${instant "checked"}\n  match result with";
    }
  );
  elapsed = pkgs.runCommandCC "hydra-process-timer" { } ''
    $CC -O2 -Wall -Werror -o "$out" ${./elapsed.c}
  '';
  measure =
    what: binary:
    pkgs.writeShellScript "timed-${what}" ''
      exec ${elapsed} ${what} ${binary} "$@"
    '';
  # A custom wrapper filename would select Hydra's subprocess fallback.
  # Keep stock psql and measure the actual pooled client via pg_stat_database.
  sql = "${pkgs.postgresql}/bin/psql";
  solve = measure "solver" "${pkgs.highs}/bin/highs";
  interpret = "${lean}/bin/hydra-lean";
in
{
  inherit claim;
  client = pkgs.writeShellScript "profile-scheduler" ''
    export NIX_CONFIG="extra-experimental-features = nix-command flakes"
    exec ${interpret} --run ${schedule} ${sql} ${pkgs.nix}/bin/nix ${pkgs.nix}/bin/nix-store "$@"
  '';
  server = pkgs.writeShellScript "profile-planner" ''
    exec ${interpret} --run ${advise} ${solve} ${pkgs.coreutils}/bin/timeout "$@"
  '';
  typecheck = pkgs.runCommand "hydra-scheduler-probe-cli" { } ''
    ${interpret} --run ${schedule} --help | grep -F 'schedule-managed-warm-shared-group'
    ${interpret} --run ${advise} --help | grep -F 'hydra-scheduler-highs'
    # Go beyond elaboration and help: exercise the actual server bind.
    status=0
    ${pkgs.coreutils}/bin/timeout --kill-after=2 5 ${interpret} --run ${advise} ${solve} ${pkgs.coreutils}/bin/timeout 127.0.0.1:21890 || status=$?
    test "$status" -eq 124
    ${claim} --check
    PROBE_TIMES=$PWD/times ${solve} --version
    test "$(wc -l < times)" -eq 1
    touch "$out"
  '';
}
