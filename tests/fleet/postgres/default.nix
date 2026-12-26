args@{
  hydra,
  pkgs,
  load ? false,
  expansionProbe ? false,
  migration ? "installed",
  parallelJournal ? null,
  historicalReads ? false,
  history ? null,
  outage ? false,
  checkpointBarrier ? null,
  entryProbe ? false,
  fallbackProbe ? false,
  profile ? null,
  shutdownProbe ? false,
  chargedStop ? false,
  accountingProbe ? false,
  upgradeTo ? null,
  oldStream ? false,
  nextVisit ? null,
  reverse ? null,
  clientProbe ? false,
  smoke ? null,
  tls ? true,
  sharedEvaluation ? false,
  listenerDrain ? false,
  gatewayLookup ? false,
  # Explicitly isolated from deployments and the fixed-pin checks.
  budgetTrial ? null,
  budgetProbe ? { },
}:
assert budgetTrial != null || budgetProbe == { };
assert
  budgetTrial == null
  || (
    builtins.elem budgetTrial [
      "hosts"
      "pods"
    ]
    && sharedEvaluation
    && !listenerDrain
    && !gatewayLookup
    && history == null
  );
assert !listenerDrain || (sharedEvaluation && history == null);
assert !gatewayLookup || (sharedEvaluation && history == null && !listenerDrain);
# Exercise only a fresh shared installation, never reinterpret a paired fixture.
assert
  !sharedEvaluation
  ||
    removeAttrs args [
      "hydra"
      "pkgs"
      "sharedEvaluation"
      "listenerDrain"
      "gatewayLookup"
      "budgetTrial"
      "budgetProbe"
      "history"
      "tls"
    ] == { };
let
  inherit (pkgs) lib;
  system = pkgs.stdenv.hostPlatform.system;
  legacyDisposition = oldStream && parallelJournal != null;
  syntheticResult = history != null || outage;
  pgPort = if history != null && !oldStream then 55442 else 55441;
  build =
    if history != null && !oldStream then
      name: _: text:
      pkgs.writeShellScript name ("set -eo pipefail\n" + text)
    else
      pkgs.runCommand;
  packages = hydra.packages.${system};
  loadPools = (lib.importJSON ../../../examples/eks-fleet/load.tfvars.json).builder_pools;
  poolSlots =
    count:
    lib.mapAttrs (
      _: p:
      p
      // {
        worker_slots = count;
        max_nodes = count;
      }
    ) loadPools;
  timing = import ../scheduler-timing.nix { inherit pkgs hydra; };
  # Keep packaged trials independent of optional source instrumentation.
  timed = profile != null && (profile.native or 0) == 0;

  builderPools =
    if profile != null && profile.slots == 1 then
      { inherit (poolSlots 1) steady; }
    else if profile != null then
      poolSlots (builtins.div profile.slots 2)
    else if expansionProbe then
      poolSlots 2
    else if load then
      loadPools
    else
      null;
  fleet = import ../../../examples/eks-fleet/config.nix {
    inherit lib builderPools sharedEvaluation;
  };
  lean = packages.hydra-lean-runtime.interpreterFor [
    "services/managed-warm-worker-postgres/HydraManagedWarmWorkerPostgresMain.lean"
  ];
  upgradeLean = upgradeTo.hydra-lean-runtime.interpreterFor [
    "services/evaluation-reconciler-postgres/HydraEvaluationReconcilerPostgresMain.lean"
  ];
  postgres = pkgs.postgresql;
  timeout = "${pkgs.coreutils}/bin/timeout";

  producer = pkgs.writeShellScript "eks-fleet-pg-producer" ''
    for arg in "$@"; do
      case "$arg" in
        */a.nix|*/b.nix)
          ${lib.optionalString outage "while [ -f \"$arg.before-first\" ]; do ${pkgs.coreutils}/bin/sleep 0.05; done\n"}printf '%s\n' '{"attrPath":["ci","prefix"],"drvPath":"/nix/store/00000000000000000000000000000000-fleet-prefix.drv","outputs":{"out":null}}'
          # The driver owns both barriers and releases them during cleanup.
          # Never give the producer a shorter lifetime than the scheduler
          # tests between transfer and settlement. The entire driver runs
          # under timeout, including these child processes.
          while [ ! -f "$arg.release" ]; do ${pkgs.coreutils}/bin/sleep 0.05; done
          printf '{"attrPath":["ci","job"],"drvPath":"/nix/store/11111111111111111111111111111111-fleet-%s.drv","outputs":{"out":${
            if !syntheticResult then "null" else ''"/nix/store/11111111111111111111111111111111-fleet-%s"''
          }}}\n' "$(<"$arg")"${lib.optionalString syntheticResult " \"$(<\"$arg\")\""}
          while [ ! -f "$arg.done" ]; do ${pkgs.coreutils}/bin/sleep 0.05; done
          exit 0
          ;;
      esac
    done
    exit 1
  '';

  # One invocation sees a different suffix after its original process
  # resumes. Select its barrier at producer launch, never at report time.
  lateProducer = pkgs.writeShellScript "eks-fleet-late-producer" ''
    for arg in "$@"; do
      if [[ "$arg" = */b.nix && -f "$arg.delay" ]]; then
        exec ${producer} "$arg.late/b.nix"
      fi
    done
    exec ${producer} "$@"
  '';

  fakeKubectl = pkgs.writeShellScript "eks-fleet-fake-kubectl" ''
    exec ${pkgs.python3}/bin/python3 -IB ${./fake_kubectl.py} "$@"
  '';

  specialPassword = "p\\w'test!123";
  # The fixed EC2 roles still serve the old jobset. Exercise their actual
  # public service template, including target_session_attrs, and separate
  # private passfile on the same verified TLS endpoint as the grouped roles.
  fixedProfile = import (hydra + "/examples/managed-cloud") {
    writer = "127.0.0.1";
    executor = "10.42.0.20";
  };
  fixedService = pkgs.writeText "fixed-service.conf" fixedProfile.serviceFile;
  samplePgConf = pkgs.writeText "fleet-test-pg-service.conf" (
    fleet.pgServiceConf {
      writer = "127.0.0.1";
      port = pgPort;
      password = specialPassword;
      sslmode = if tls then "verify-full" else "disable";
      caPath = if tls then "@CA@" else null;
    }
  );

  # Helper that evaluates examples/eks-fleet/config.nix directly inside the sandbox
  # so every JSON config exercised by the test comes straight from config.nix!
  repeatLoss = builtins.elem reverse [
    "repeat"
    "headroom"
  ];
  renderer = import ../../../nix/eks-renderer.nix { inherit lib; };
  # Isolate pressure from roster length. Change only fresh B's CPU budget,
  # including the independent installation validator. Never relax a check
  # on a live four-unit installation, or modify a saved receipt to match.
  headroom = pkgs.runCommand "hydra-one-extra-evaluation-unit" { } ''
    cp -R ${builtins.dirOf renderer}/../.. "$out"
    chmod -R u+w "$out"
    cd "$out/modules/hydra"
    mv demo.nix original.nix
    cat >demo.nix <<'EOF'
    let original = import ./original.nix;
    in original // {
      lanes = original.lanes // {
        b = original.lanes.b // { evaluationLimits = [ { name = "cpu"; maximum = 5; } ]; };
      };
    }
    EOF
  '';
  # Controlled comparison only. The real four-slot renderer adds a new
  # resource per new claimant. Keep the eight-slot renderer unmodified.
  zeroLimits = migration == "zero" || migration == "revisit-zero";
  reserveNames = pkgs.runCommand "hydra-reserve-future-slot-names" { } ''
    cp -R ${builtins.dirOf renderer}/../.. "$out"
    chmod -R u+w "$out"
    cd "$out/modules/hydra"
    mv topology.nix normal.nix
    cat >topology.nix <<'EOF'
    args:
    let current = import ./normal.nix args;
    in current // {
      realizationLimits = builtins.sort (a: b: a.name < b.name) (current.realizationLimits ++ map
        (name: { inherit name; maximum = ${if zeroLimits then "0" else "1"}; })
        [ "worker-burst-3" "worker-burst-4" "worker-steady-3" "worker-steady-4" ]);
    }
    EOF
  '';
  # Only the old-release fixtures can construct an old stream. The
  # production validator never accepts either version interchangeably.
  oldRenderer = pkgs.runCommand "hydra-registration-v1-fixture" { } ''
    cp -R ${builtins.dirOf renderer}/../.. "$out"
    chmod -R u+w "$out"
    substituteInPlace "$out/modules/hydra/installation.nix" \
      --replace-fail 'stream = "registration-v2";' 'stream = "registration-v1";'
  '';
  budgetExperiment = budgetTrial != null;
  budget = import ../../upstream-recovery/budget-options.nix budgetProbe;
  hostMode = budgetTrial == "hosts";
  renderWith = render renderer;
  evalConfig = render (
    if budgetExperiment then
      import ../../upstream-recovery/budget-renderer.nix {
        inherit pkgs renderer hostMode;
        inherit (budget) pooled;
      }
    else if oldStream then
      "${oldRenderer}/examples/eks-fleet/manifests.nix"
    else
      renderer
  ) builderPools;
  render =
    base: pools:
    let
      config =
        if reverse == "headroom" then
          "${headroom}/examples/eks-fleet/config.nix"
        else if expansionProbe && migration != "native" && pools == builderPools then
          "${reserveNames}/examples/eks-fleet/config.nix"
        else
          "${builtins.dirOf base}/config.nix";
    in
    pkgs.writeShellScript "eval-fleet-config" ''
      exec ${pkgs.nix}/bin/nix-instantiate --eval --strict --json \
        --argstr method "$1" --argstr input "$2" --expr '
          { method, input }:
          let args = builtins.fromJSON (builtins.readFile input);
              cfg = import ${config} {
                lib = import ${pkgs.path}/lib;
                sharedEvaluation = ${lib.boolToString sharedEvaluation};
                builderPools = builtins.fromJSON (builtins.readFile ${pkgs.writeText "pools.json" (builtins.toJSON pools)});
                serviceFile = args.serviceFile or null;
                routes = args.routes or { };
              };
          in cfg.''${method} (removeAttrs args [ "routes" "serviceFile" ])'
    '';

  fixture = import ../fixture.nix { inherit pkgs; };
  # Keep the import path private to this driver. Never ship a source tree
  # (or the test modules) in one of the services under test.
  driver = pkgs.linkFarm "hydra-postgres-driver" (
    {
      postgres = pkgs.linkFarm "hydra-postgres-scenarios" (
        builtins.listToAttrs (
          map
            (name: {
              name = "${name}.py";
              value = ./. + "/${name}.py";
            })
            [
              "__init__"
              "__main__"
              "activation"
              "checkpoint"
              "driver"
              "entry"
              "evaluation"
              "evaluator_retirement"
              "exhaustion"
              "expansion"
              "fallback"
              "fleet"
              "historical"
              "history"
              "installation_checks"
              "late_evaluator"
              "migration"
              "outage"
              "parallel_journal"
              "placement"
              "provision"
              "queue_snapshot"
              "replanning"
              "reverse"
              "runtime"
              "scheduler_profile"
              "settlement_controls"
              "shared_evaluation"
              "synthetic_worker"
              "takeover"
              "transfer_audit"
              "transition"
              "upgrade"
              "v1_disposition"
            ]
        )
      );
    }
    # Do not pull experimental probes into fixed-pin checks.
    // lib.optionalAttrs budgetExperiment { "budget.py" = ../../upstream-recovery/budget.py; }
    // lib.optionalAttrs listenerDrain { "drain.py" = ../../upstream-recovery/drain.py; }
    // lib.optionalAttrs gatewayLookup { "gateways.py" = ../../upstream-recovery/gateways.py; }
    // lib.optionalAttrs (history != null || legacyDisposition || expansionProbe) {
      "static_operator.py" = ../../../modules/ec2/static_operator.py;
      "host_identity.py" = ../../../modules/ec2/host_identity.py;
    }
  );

  claimants =
    pools:
    lib.mapAttrsToList (_: slot: slot.claimant)
      (import ../../../examples/eks-fleet/pools.nix {
        inherit lib pools;
      }).slots;

  inputs = fixture.inputs "hydra-postgres" {
    flags = {
      inherit load outage;
      expansion = expansionProbe;
      historical_reads = historicalReads;
      handover = history != null;
      entry = entryProbe;
      fallback = fallbackProbe;
      shutdown = shutdownProbe;
      charged_stop = chargedStop;
      accounting = accountingProbe;
      upgrading = upgradeTo != null;
      old_stream = oldStream;
      shared = sharedEvaluation;
      listener_drain = listenerDrain;
      gateway_lookup = gatewayLookup;
    };
    data = {
      inherit migration reverse profile;
      parallel_journal = parallelJournal;
      checkpoint = checkpointBarrier;
      budget = if budgetExperiment then budget // { hosts = hostMode; } else null;
      additions =
        if expansionProbe then lib.subtractLists (claimants builderPools) (claimants loadPools) else [ ];
    };
    paths = {
      render = evalConfig;
      psql = "${postgres}/bin/psql";
      setup = lib.getExe packages.hydra-managed-warm-setup-postgres;
      reconciler = lib.getExe packages.hydra-evaluation-reconciler-postgres;
      scheduler = lib.getExe packages.hydra-scheduler-postgres;
      scaler = lib.getExe packages.hydra-managed-warm-scaler-postgres;
      highs = lib.getExe packages.hydra-scheduler-highs;
      evaluator = lib.getExe packages.hydra-evaluator-worker;
      gateway = lib.getExe packages.hydra-lean-runtime.components.hydra-web-gateway;
      worker_pod = lib.getExe packages.hydra-managed-warm-worker-postgres-pod;
      issuer = lib.getExe packages.hydra-managed-warm-issuer-postgres;
      producer =
        if parallelJournal != null then
          "${packages.hydra-iets}/bin/iets"
        else if reverse == "late" then
          lateProducer
        else
          producer;
      fake_kubectl = fakeKubectl;
      bash = "${pkgs.bash}/bin/bash";
      observe = ../../../modules/hydra/observe.sh;
      observer_sql = ../../../modules/ec2/grant-observer.sql;
      retirement_sql = ../../../modules/ec2/grant-retirement-audit.sql;
      delivery_sql = ../../../modules/ec2/grant-settlement-audit.sql;
      inspect = ../../../examples/eks-fleet/inspect-assignment.sh;
      replan = ../../../examples/eks-fleet/replan.py;
    }
    // lib.optionalAttrs (smoke != null) { smoke = "${smoke}/smoke.py"; }
    // lib.optionalAttrs (oldStream && accountingProbe) { render_current = renderWith null; }
    // lib.optionalAttrs (nextVisit != null) { next_visit = lib.getExe nextVisit; }
    // lib.optionalAttrs (upgradeTo != null) {
      upgrade_reconciler = lib.getExe upgradeTo.hydra-evaluation-reconciler-postgres;
      upgrade_scheduler = lib.getExe upgradeTo.hydra-scheduler-postgres;
      upgrade_lean = "${upgradeLean}/bin/hydra-lean";
      install_retirement = ../InstallRetirement.lean;
    }
    // lib.optionalAttrs (entryProbe || history != null || legacyDisposition) {
      release_sql = ../../../modules/ec2/grant-release-audit.sql;
    }
    // lib.optionalAttrs (history != null || legacyDisposition) {
      history_sql = ../../../modules/history/grant-history.sql;
      history_client =
        if history != null then
          lib.getExe history.client
        else
          lib.getExe (import ../../../modules/history { inherit pkgs; });
    }
    // lib.optionalAttrs (history != null && oldStream) { next_cluster = history.next; }
    // lib.optionalAttrs (syntheticResult || expansionProbe || entryProbe) {
      lean = "${lean}/bin/hydra-lean";
    }
    // lib.optionalAttrs syntheticResult { history_worker = ../History.lean; }
    // lib.optionalAttrs entryProbe { entry_probe = ../Entry.lean; }
    // lib.optionalAttrs expansionProbe {
      expansion_probe = ../Expansion.lean;
      render_load = renderWith loadPools;
    }
    // lib.optionalAttrs (shutdownProbe || chargedStop) { scheduler_stop = ../scheduler_stop.py; }
    // lib.optionalAttrs timed {
      timing_server = timing.server;
      timing_client = timing.client;
      timing_claim = timing.claim;
    };
  };
in
build
  (
    if budgetExperiment then
      "hydra-shared-budget-${budgetTrial}"
      + lib.optionalString (budgetProbe != { }) (
        "-${budget.case}-${budget.lane}${toString budget.size}"
        + lib.optionalString (!budget.pooled) "-unpooled"
        + lib.optionalString budget.strict "-strict"
      )
    else if listenerDrain then
      "hydra-listener-drain"
    else if gatewayLookup then
      "hydra-gateway-lookup"
    else if sharedEvaluation then
      "hydra-shared-evaluation"
    else if history != null then
      "hydra-history-upgrade"
    else if outage then
      "hydra-evaluator-outage"
    else if profile != null then
      "hydra-placements-${toString profile.slots}"
    else if reverse == "late" then
      "hydra-late-evaluator"
    else if entryProbe then
      "hydra-claim-fence"
    else if clientProbe then
      "hydra-postgres-client"
    else
      "hydra-eks-fleet-postgres"
  )
  {
    nativeBuildInputs = [
      pkgs.nix
      pkgs.jq
      postgres
    ];
  }
  ''
    # Postgres clients may crash during integration; don't retain core files.
    ulimit -c 0
    ${
      lib.optionalString (history != null && oldStream) ''
        export HANDOVER_ROOT="$PWD/cutover"
        mkdir -m 0700 "$HANDOVER_ROOT"
      ''
    }export TMPDIR="$PWD/pg-fleet-tmp"
    mkdir -p "$TMPDIR/pgsock" "$TMPDIR/staging-store" "$TMPDIR/staging-cache" "$TMPDIR/home"
    export HOME="$TMPDIR/home"

    # Regression test: signed .drv staging via nix copy --derivation
    nix --extra-experimental-features nix-command key generate-secret --key-name test-staging-1 > "$TMPDIR/staging.key"
    pub=$(nix --extra-experimental-features nix-command key convert-secret-to-public < "$TMPDIR/staging.key")
    drv=$(nix-instantiate --store "local?root=$TMPDIR/staging-store" --expr \
      'derivation { name = "staging-smoke"; system = "x86_64-linux"; builder = "/bin/sh"; args = ["-c" "true"]; }')
    nix --extra-experimental-features nix-command copy --derivation \
      --from "local?root=$TMPDIR/staging-store" \
      --to "file://$TMPDIR/staging-cache?secret-key=$TMPDIR/staging.key&compression=none" "$drv"
    nix --extra-experimental-features nix-command store verify \
      --store "file://$TMPDIR/staging-cache" \
      --option require-sigs true --option trusted-public-keys "$pub" \
      --option narinfo-cache-positive-ttl 0 --option narinfo-cache-negative-ttl 0 \
      --sigs-needed 1 "$drv"

    # Start PostgreSQL 18 with TCP SCRAM-SHA-256 and verify examples/eks-fleet/config.nix pgServiceConf!
    export PGDATA="$TMPDIR/data" PGHOST="$TMPDIR/pgsock" PGPORT=${toString pgPort} PGUSER=hydra_control PGDATABASE=postgres
    ${timeout} --kill-after=5s 30s ${postgres}/bin/initdb \
      --no-locale --encoding=UTF8 --auth-local=trust --auth-host=scram-sha-256 --username="$PGUSER"
    trap '${timeout} --kill-after=5s 15s ${postgres}/bin/pg_ctl -w -m immediate stop || true' EXIT
    printf "listen_addresses = '127.0.0.1'\nunix_socket_directories = '%s'\nport = %s\n" \
      "$PGHOST" "$PGPORT" >> "$PGDATA/postgresql.conf"
    ${lib.optionalString tls ''
      # Verify every Hydra TCP client, not just the bootstrap psql client.
      # Unix sockets remain available to the local administrative probes.
      ${pkgs.openssl}/bin/openssl req -x509 -newkey rsa:2048 -nodes \
        -keyout "$PGDATA/server.key" -out "$PGDATA/server.crt" \
        -subj /CN=localhost -addext 'subjectAltName=IP:127.0.0.1' -days 1 2>/dev/null
      chmod 0600 "$PGDATA/server.key"
      echo 'ssl = on' >> "$PGDATA/postgresql.conf"
      sed -i '1i hostnossl all all 127.0.0.1/32 reject' "$PGDATA/pg_hba.conf"
    ''}
    echo "log_line_prefix = 'db=%d sqlstate=%e '" >> "$PGDATA/postgresql.conf"
    ${timeout} --kill-after=5s 20s ${postgres}/bin/pg_ctl -w -l "$TMPDIR/pg.log" start
    for db in source_a ledger_a source_b ledger_b managed journal_a journal_b; do
      ${postgres}/bin/createdb "$db"
    done
    ${postgres}/bin/psql -v ON_ERROR_STOP=1 -v pw=${lib.escapeShellArg specialPassword} \
      <<< "ALTER ROLE hydra_control WITH PASSWORD :'pw';"
    install -m 0600 ${samplePgConf} "$TMPDIR/pg.conf"
    ${lib.optionalString tls ''
      sed -i "s|@CA@|$PGDATA/server.crt|g" "$TMPDIR/pg.conf"
      if PGSERVICEFILE="$TMPDIR/pg.conf" psql 'service=managed sslmode=disable' -w -c 'SELECT 1' 2>plaintext.log; then
        echo 'unexpected plaintext connection' >&2
        exit 1
      fi
      grep -q 'pg_hba.conf rejects connection.*no encryption' plaintext.log
    ''}
    PGSERVICEFILE="$TMPDIR/pg.conf" psql 'service=managed' -w -XAtc \
      'SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()' | grep -qx ${if tls then "t" else "f"}

    ${
      if clientProbe then
        ''
          # Exercise exactly one read before any Hydra tables exist. Compare the
          # subprocess control with the normal client in separate interpreters.
          for mode in subprocess default; do
            echo "PostgreSQL interpreter client: $mode"
            if [[ "$mode" = subprocess ]]; then
              export HYDRA_SQL_DISABLE_FFI=1
            else
              unset HYDRA_SQL_DISABLE_FFI
            fi
            ${timeout} --kill-after=5s 30s ${lean}/bin/hydra-lean --run ${../Client.lean} \
              ${postgres}/bin/psql "$TMPDIR/pg.conf" > flag
            grep -qx ${if tls then "t" else "f"} flag
          done
          ${lib.optionalString tls ''
            # No inherited administrative connection settings and no inline
            # password. Substitute only the sandbox port and file locations.
            psql -v ON_ERROR_STOP=1 -Xc "CREATE ROLE hydra LOGIN PASSWORD 'fixed-test';"
            createdb -O hydra hydra
            sed -e "s|^port=5432$|port=$PGPORT|" \
                -e "s|/run/hydra-cloud/pgpass|$TMPDIR/fixed.pgpass|" \
                -e "s|/etc/hydra-cloud/rds-ca.pem|$PGDATA/server.crt|" \
                ${fixedService} > fixed.conf
            chmod 0444 fixed.conf
            grep -Fxq "passfile=$TMPDIR/fixed.pgpass" fixed.conf
            grep -Fxq 'sslmode=verify-full' fixed.conf
            grep -Fxq 'target_session_attrs=read-write' fixed.conf
            if grep -i '^password=' fixed.conf; then exit 1; fi
            (umask 077; echo "127.0.0.1:$PGPORT:hydra:hydra:fixed-test" > "$TMPDIR/fixed.pgpass")
            (
              unset PGHOST PGPORT PGUSER PGDATABASE
              fixed_client() {
                ${timeout} --kill-after=5s 30s ${lean}/bin/hydra-lean --run ${../Client.lean} \
                  ${postgres}/bin/psql "$PWD/fixed.conf" hydra_writer
              }
              fixed_client > flag
              grep -qx t flag
              mv "$TMPDIR/fixed.pgpass" "$TMPDIR/removed"
              if fixed_client > flag 2>missing.log; then exit 1; fi
              test ! -s flag
              grep -qi 'connect' missing.log
              echo 'Fixed hydra_writer: public template and private passfile over TLS; missing passfile refused'
            )
          ''}
        ''
      else
        ''
          # Load submits ten evaluations and runs four scheduling passes rather
          # than two evaluations and one pass. Keep the 20s wake-up deadline.
          ${lib.optionalString (parallelJournal != null) "export IETS_NIX_FALLBACK=never"}
          PYTHONPATH=${fixture.python}:${driver} \
          ${timeout} --kill-after=5s ${
            if history != null || budgetExperiment then
              "360s"
            else if profile != null then
              "1540s"
            else if load || repeatLoss then
              "300s"
            else
              "120s"
          } ${pkgs.python3}/bin/python3 -BPs -m postgres ${inputs} "$TMPDIR/pg.conf" "$TMPDIR/work"
        ''
    }
    ${lib.optionalString (oldStream || history == null) ''touch "$out"''}
  ''
