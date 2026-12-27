args@{
  hydra,
  pkgs,
  load ? false,
  expansionProbe ? false,
  migration ? "installed",
  parallelJournal ? null,
  historicalReads ? false,
  outage ? false,
  checkpointBarrier ? null,
  entryProbe ? false,
  fallbackProbe ? false,
  shutdownProbe ? false,
  chargedStop ? false,
  accountingProbe ? false,
  reverse ? null,
  clientProbe ? false,
  smoke ? null,
  tls ? true,
  sharedEvaluation ? false,
  listenerDrain ? false,
  gatewayLookup ? false,
  # Explicitly isolated from deployments and ordinary recovery checks.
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
  );
assert !listenerDrain || sharedEvaluation;
assert !gatewayLookup || (sharedEvaluation && !listenerDrain);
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
      "tls"
    ] == { };
let
  inherit (pkgs) lib;
  system = pkgs.stdenv.hostPlatform.system;
  pgPort = 55441;
  reserveProbe = expansionProbe && migration == "installed";
  packages = hydra.packages.${system};
  inherit (import ../builder-pools.nix { inherit lib; }) loadPools freshPools;
  builderPools =
    if expansionProbe then
      freshPools
    else if load then
      loadPools
    else
      null;
  fleet = import ../../../examples/eks-fleet/config.nix {
    inherit
      lib
      builderPools
      sharedEvaluation
      ;
  };
  lean = packages.hydra-lean-runtime.interpreterFor [
    "services/managed-warm-worker-postgres/HydraManagedWarmWorkerPostgresMain.lean"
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
            if outage then ''"/nix/store/11111111111111111111111111111111-fleet-%s"'' else "null"
          }}}\n' "$(<"$arg")"${lib.optionalString outage " \"$(<\"$arg\")\""}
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
  inherit (import ../../../nix/eks-renderer.nix { inherit lib; }) source;
  # Vary fresh installation inputs, never the renderer, Hydra or a receipt.
  budgetExperiment = budgetTrial != null;
  budget = import ../../probes/budget-options.nix budgetProbe;
  cpu = maximum: [
    {
      name = "cpu";
      inherit maximum;
    }
  ];
  demo = import ../../../modules/hydra/demo.nix;
  base =
    demo
    // {
      lanes = lib.mapAttrs (
        lane: policy:
        policy
        // lib.optionalAttrs budgetExperiment { evaluationLimits = cpu 8; }
        // lib.optionalAttrs (reverse == "headroom" && lane == "b") { evaluationLimits = cpu 5; }
      ) demo.lanes;
    }
    // lib.optionalAttrs (budgetExperiment && budget.pooled) {
      evaluationGroupBudget = {
        pool = "evaluators";
        resourceLimits = cpu 8;
        maxPerLane = null;
      };
    };
  evalConfig = render builderPools;
  render =
    pools:
    let
      reserve = expansionProbe && migration != "native" && pools == builderPools;
      spec =
        base
        // lib.optionalAttrs reserve {
          reservedWorkerLimits =
            map
              (name: {
                inherit name;
                maximum =
                  if
                    builtins.elem migration [
                      "zero"
                      "revisit-zero"
                    ]
                  then
                    0
                  else
                    1;
              })
              [
                "worker-burst-3"
                "worker-burst-4"
                "worker-steady-3"
                "worker-steady-4"
              ];
        };
      # Serialize the fixed inputs together. Only service and routing addresses
      # come from a particular PostgreSQL run; never splice them into Nix code.
      settings = pkgs.writeText "fleet-settings.json" (
        builtins.toJSON {
          inherit sharedEvaluation;
          deploymentSpec = spec;
          builderPools = pools;
          electedHosts = budgetTrial == "hosts";
        }
      );
    in
    pkgs.writeShellScript "eval-fleet-config" ''
      exec ${pkgs.nix}/bin/nix-instantiate --eval --strict --json \
        --argstr method "$1" --argstr input "$2" --expr '
          { method, input }:
          let read = path: builtins.fromJSON (builtins.readFile path);
              args = read input;
              cfg = import ${source}/examples/eks-fleet/config.nix (read ${settings} // {
                lib = import ${pkgs.path}/lib;
                serviceFile = args.serviceFile or null;
                routes = args.routes or { };
              });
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
              "settlement_controls"
              "shared_evaluation"
              "synthetic_worker"
              "takeover"
              "transfer_audit"
            ]
        )
      );
    }
    # Include each optional probe only in its own driver.
    // lib.optionalAttrs budgetExperiment { "budget.py" = ../../probes/budget.py; }
    // lib.optionalAttrs listenerDrain { "drain.py" = ../../probes/drain.py; }
    // lib.optionalAttrs gatewayLookup { "gateways.py" = ../../probes/gateways.py; }
    // lib.optionalAttrs reserveProbe {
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
      entry = entryProbe;
      fallback = fallbackProbe;
      shutdown = shutdownProbe;
      charged_stop = chargedStop;
      accounting = accountingProbe;
      shared = sharedEvaluation;
      listener_drain = listenerDrain;
      gateway_lookup = gatewayLookup;
    };
    data = {
      inherit migration reverse;
      parallel_journal = parallelJournal;
      checkpoint = checkpointBarrier;
      budget = if budgetExperiment then budget // { hosts = budgetTrial == "hosts"; } else null;
      additions =
        if expansionProbe then lib.subtractLists (claimants builderPools) (claimants loadPools) else [ ];
    };
    paths = {
      render = evalConfig;
      psql = "${postgres}/bin/psql";
      setup = lib.getExe packages.hydra-managed-warm-setup-postgres;
      reconciler = lib.getExe packages.hydra-evaluation-reconciler-postgres;
      scheduler = lib.getExe packages.hydra-scheduler-postgres;
      highs = lib.getExe packages.hydra-scheduler-highs;
      evaluator = lib.getExe packages.hydra-evaluator-worker;
      gateway = lib.getExe packages.hydra-lean-runtime.components.hydra-web-gateway;
      issuer = lib.getExe packages.hydra-managed-warm-issuer-postgres;
      producer =
        if parallelJournal != null then
          "${packages.hydra-iets}/bin/iets"
        else if reverse == "late" then
          lateProducer
        else
          producer;
      bash = "${pkgs.bash}/bin/bash";
      observe = ../../../modules/hydra/observe.sh;
      observer_sql = ../../../modules/ec2/grant-observer.sql;
      retirement_sql = ../../../modules/ec2/grant-retirement-audit.sql;
      delivery_sql = ../../../modules/ec2/grant-settlement-audit.sql;
    }
    # Shared listener and budget cases return before the placement drills.
    // lib.optionalAttrs (!sharedEvaluation) {
      scaler = lib.getExe packages.hydra-managed-warm-scaler-postgres;
      worker_pod = lib.getExe packages.hydra-managed-warm-worker-postgres-pod;
      fake_kubectl = fakeKubectl;
      inspect = ../../../examples/eks-fleet/inspect-assignment.sh;
      replan = ../../../examples/eks-fleet/replan.py;
    }
    // lib.optionalAttrs (smoke != null) { smoke = "${smoke}/smoke.py"; }
    // lib.optionalAttrs (outage || reserveProbe || entryProbe) { lean = "${lean}/bin/hydra-lean"; }
    // lib.optionalAttrs outage { outage_worker = ../History.lean; }
    // lib.optionalAttrs entryProbe {
      release_sql = ../../../modules/ec2/grant-release-audit.sql;
      entry_probe = ../Entry.lean;
    }
    // lib.optionalAttrs reserveProbe { expansion_probe = ../Expansion.lean; }
    // lib.optionalAttrs expansionProbe { render_load = render loadPools; }
    // lib.optionalAttrs (shutdownProbe || chargedStop) { scheduler_stop = ../scheduler_stop.py; };
  };
in
pkgs.runCommand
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
    else if outage then
      "hydra-evaluator-outage"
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
    export TMPDIR="$PWD/pg-fleet-tmp"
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
          # The grouped client must not fall back to a local administrative
          # connection when its service lacks the required SCRAM password.
          sed '/^password=/d' "$TMPDIR/pg.conf" > "$TMPDIR/without-password.conf"
          chmod 0600 "$TMPDIR/without-password.conf"
          if ${timeout} --kill-after=5s 30s ${lean}/bin/hydra-lean --run ${../Client.lean} \
              ${postgres}/bin/psql "$TMPDIR/without-password.conf" > flag 2>missing.log; then
            exit 1
          fi
          test ! -s flag
          grep -qi 'connect' missing.log
        ''
      else
        ''
          # Load submits ten evaluations and runs four scheduling passes rather
          # than two evaluations and one pass. Keep the 20s wake-up deadline.
          ${lib.optionalString (parallelJournal != null) "export IETS_NIX_FALLBACK=never"}
          PYTHONPATH=${fixture.python}:${driver} \
          ${timeout} --kill-after=5s ${
            if budgetExperiment then
              "360s"
            else if load || repeatLoss then
              "300s"
            else
              "120s"
          } ${pkgs.python3}/bin/python3 -BPs -m postgres ${inputs} "$TMPDIR/pg.conf" "$TMPDIR/work"
        ''
    }
    touch "$out"
  ''
