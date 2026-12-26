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
  recoveryProbe = smoke != null;
  legacyDisposition = oldStream && parallelJournal != null;
  syntheticResult = history != null || outage;
  fixtureWorker = "['${lean}/bin/hydra-lean', '--run', '${../../tests/fleet/History.lean}']";
  pgPort = if history != null && !oldStream then 55442 else 55441;
  build =
    if history != null && !oldStream then
      name: _: text:
      pkgs.writeShellScript name ("set -eo pipefail\n" + text)
    else
      pkgs.runCommand;
  packages = hydra.packages.${system};
  loadPools = (lib.importJSON ./load.tfvars.json).builder_pools;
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
  timing = import ../../tests/fleet/scheduler-timing.nix { inherit pkgs hydra; };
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
  fleet = import ./config.nix { inherit lib builderPools sharedEvaluation; };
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
          # The driver owns both barriers and releases them in finally.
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

  fakeKubectl = pkgs.writeScript "eks-fleet-fake-kubectl" ''
    #!${pkgs.python3}/bin/python3
    import json
    from pathlib import Path
    import sys

    state = Path(sys.argv[2]).parent / "k8s"
    op, target = sys.argv[6:8]
    if op == "get" and target in ("pods", "replicasets"):
        kind = "PodList" if target == "pods" else "ReplicaSetList"
        print(json.dumps({"apiVersion": "v1", "kind": kind, "items": []}))
        raise SystemExit(0)
    assert target.startswith("deployment/"), sys.argv
    name = target.split("/", 1)[1]
    path = state / f"{name}.json"
    dep = json.loads(path.read_text())
    if op == "patch":
        patch = json.loads(sys.argv[10])
        actual, update = dep["metadata"], patch["metadata"]
        for key in ("uid", "resourceVersion"):
            assert update[key] == actual[key], (update, actual)
        if "spec" in patch:
            if "replicas" in patch["spec"]:
                dep["spec"]["replicas"] = patch["spec"]["replicas"]
            if "template" in patch["spec"]:
                dep["spec"]["template"]["metadata"]["labels"].update(
                    patch["spec"]["template"]["metadata"].get("labels", {})
                )
            actual["generation"] += 1
        actual["resourceVersion"] += "x"
        actual["labels"].update(update.get("labels", {}))
        # The activation observer may read mid-patch. Publish a complete
        # object in one rename rather than truncating the object it reads.
        from tempfile import NamedTemporaryFile
        with NamedTemporaryFile(mode="w", dir=state, delete=False) as tmp:
            json.dump(dep, tmp)
        Path(tmp.name).replace(path)
    print(json.dumps(dep))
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
  renderer = import ../../nix/eks-renderer.nix { inherit lib; };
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
  budget = import ../../tests/upstream-recovery/budget-options.nix budgetProbe;
  budgetModule = pkgs.writeTextDir "budget.py" (
    builtins.readFile ../../tests/upstream-recovery/budget.py
  );
  hostMode = budgetTrial == "hosts";
  renderWith = render renderer;
  evalConfig = render (
    if budgetExperiment then
      import ../../tests/upstream-recovery/budget-renderer.nix {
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
    pkgs.writeShellScript "eval-fleet-config" ''
      exec ${pkgs.nix}/bin/nix-instantiate --eval --strict --json \
        --arg lib 'import ${pkgs.path}/lib' \
        --expr "let cfg = import ${
          if reverse == "headroom" then
            "${headroom}/examples/eks-fleet/manifests.nix"
          else if expansionProbe && migration != "native" && pools == builderPools then
            "${reserveNames}/examples/eks-fleet/manifests.nix"
          else
            base
        } { lib = import ${pkgs.path}/lib; ${lib.optionalString sharedEvaluation "sharedEvaluation = true; "}builderPools = builtins.fromJSON (builtins.readFile ${pkgs.writeText "pools.json" (builtins.toJSON pools)}); }; args = builtins.fromJSON (builtins.readFile $2); in (cfg // { fingerprint = boot: cfg.safetyFingerprint boot.receipt_a boot.receipt_b; }).$1 args"
    '';

  driver = pkgs.writeScript "eks-fleet-pg-driver.py" ''
    #!${pkgs.python3}/bin/python3
    """End-to-end check driving the locked Hydra input + PostgreSQL 18 with JSONs rendered
    directly from examples/eks-fleet/config.nix (zero duplicated schemas)."""

    import json
    import os
    from pathlib import Path
    import socket
    import subprocess
    import sys
    import time
    from urllib.request import Request, urlopen
    sys.path.insert(0, '${(import ../../tests/fleet/fixture.nix { inherit pkgs; }).python}')
    from hashlib import sha256 as _sha256
    from runner import DemoRun, SELECTION, require, unique_fields
    from settlement import (_BUILDS, _CHILDREN, _REGISTRATIONS, assignments, exact_authorization,
                            exact_citation, exact_evaluations, exact_producer, read_evidence, unique_by)
    from release import verify_evaluator_release
    from rescue import rescue_source
    from late_report import exact_late_seal
    ${lib.optionalString (sharedEvaluation || accountingProbe || reverse == "late") (
      builtins.readFile ../../tests/fleet/transfer_audit.py
    )}
    ${lib.optionalString oldStream (builtins.readFile ../../tests/fleet/transition.py)}
    ${lib.optionalString (upgradeTo != null) ''
      install_retirement = ['${upgradeLean}/bin/hydra-lean', '--run', '${../../tests/fleet/InstallRetirement.lean}']
      retirement_sql = '${../../modules/ec2/grant-retirement-audit.sql}'
      delivery_sql = '${../../modules/ec2/grant-settlement-audit.sql}'
      ${builtins.readFile ../../tests/fleet/upgrade.py}
    ''}
    ${builtins.readFile ../../tests/fleet/evaluator_retirement.py}
    ${builtins.readFile ../../tests/fleet/evaluation.py}
    ${lib.optionalString sharedEvaluation (
      builtins.readFile ../../tests/fleet/shared_evaluation.py
      + lib.optionalString budgetExperiment ''
        sys.path.insert(0, '${budgetModule}')
        from budget import BudgetTrial
      ''
      + lib.optionalString listenerDrain (builtins.readFile ../../tests/upstream-recovery/drain.py)
      + lib.optionalString gatewayLookup (builtins.readFile ../../tests/upstream-recovery/gateways.py)
    )}
    ${lib.optionalString (reverse != null) (builtins.readFile ../../tests/fleet/reverse.py)}
    ${
      lib.optionalString (checkpointBarrier != null) (builtins.readFile ../../tests/fleet/checkpoint.py)
    }${lib.optionalString historicalReads (builtins.readFile ../../tests/fleet/historical.py)}${lib.optionalString chargedStop ''
      def charged_lock_test():
          # Both children have real pending placements. Seal the parents,
          # then exclude unrelated client pools from backend attribution.
          for r in burst.values():
              (work / f"{r.lane}.nix.done").touch()
              require_fresh_evaluation(r)
              r.replay()
          for proc in [eval_a_proc, eval_b_proc, gw_proc]:
              proc.terminate()
              proc.wait(timeout=10)
          before = read_evidence(read_rows)
          expected = {r.run_id: (lane, r.trigger_id) for lane, r in burst.items()}
          _, held = exact_evaluations(before, expected, None, prefixes='ab', prefix='prefix')
          grants = before['builds']
          assert not held and len(grants) == 2 and {g[7] for g in grants} == {19, 20}
          assert all(g[1:4] == [0, 'pending', g[4]] and g[5:7] == [0, True] and g[8:12] == [None] * 4
                     for g in grants)
          subprocess.run([sys.executable, "${../../tests/fleet/scheduler_stop.py}", psql, scheduler_bin,
                          str(cfg_files["shared-schedule.json"]), reconciler_bin,
                          str(cfg_files["reconcile-b.json"]), service_file, 'charged'], check=True, timeout=85)
          assert read_evidence(read_rows) == before
          print('H5: both registrations, exact evaluations, citations and unclaimed charges unchanged', flush=True)
    ''}
    ${lib.optionalString (parallelJournal != null) (
      builtins.readFile ../../tests/fleet/parallel_journal.py
    )}
    ${lib.optionalString repeatLoss (builtins.readFile ../../tests/fleet/exhaustion.py)}${
      lib.optionalString (reverse == "late") (builtins.readFile ../../tests/fleet/late_evaluator.py)
    }
    ${
      builtins.readFile ../../tests/fleet/activation.py
      + lib.optionalString load (builtins.readFile ../../tests/fleet/queue_snapshot.py)
      + lib.optionalString fallbackProbe (builtins.readFile ../../tests/fleet/fallback.py)
    }
    ${lib.optionalString (profile != null) (builtins.readFile ../../tests/fleet/scheduler_profile.py)}

    (
        eval_cfg_bin,
        psql,
        setup_bin,
        reconciler_bin,
        scheduler_bin,
        scaler_bin,
        highs_bin,
        evaluator_bin,
        gateway_bin,
        worker_pod_bin,
        issuer_bin,
        producer_bin,
        fake_kubectl,
        service_file,
        work_dir,
    ) = sys.argv[1:]

    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)


    def free_port():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]


    def run(cmd, *, env=None):
        res = subprocess.run(cmd, text=True, capture_output=True, env=env)
        if res.returncode != 0:
            raise RuntimeError(f"Command {cmd} failed ({res.returncode}):\nstdout={res.stdout}\nstderr={res.stderr}")
        return res.stdout


    def nix_cfg(fn_name, args):
        arg_file = work / f"args-{fn_name}.json"
        arg_file.write_text(json.dumps(args))
        return json.loads(run([eval_cfg_bin, fn_name, str(arg_file)]))


    def wait_for(pred, msg, seconds=30):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            val = pred()
            if val:
                return val
            time.sleep(0.1)
        raise RuntimeError(msg)


    def observe(*args, ok=True, services=service_file):
        proc = subprocess.run(["${pkgs.bash}/bin/bash", "${../../modules/hydra/observe.sh}", *args],
                              capture_output=True, text=True, env=os.environ | {"PGSERVICEFILE": services})
        assert (proc.returncode == 0) == ok, proc.stderr
        return json.loads(proc.stdout) if proc.stdout else None

    observe("fresh")
    # 1. Provision BOTH PostgreSQL evaluator journals (journal_a, journal_b) via config.nix!
    sources = {}
    for lane in ("a", "b"):
        src = work / f"{lane}.nix"
        src.write_text(f"${
          if history == null then
            "placeholder"
          else if oldStream then
            "old"
          else
            "new"
        }-{lane}\n")
        (work / f"{lane}.nix.release").write_text("go\n")
        sources[lane] = {"source": str(src)}

    ${lib.optionalString (parallelJournal != null) ''
      for src in sources.values():
          src['evaluationArgs'] = ['--impure', '--workers', '2', '--force-recurse', '--no-instantiate', '--deterministic-reports']
      os.environ['IETS_NIX_FALLBACK'] = 'never'
    ''}
    env = dict(os.environ)
    env.pop("HYDRA_EVALUATOR_SQLITE", None)

    eval_ports = [free_port(), free_port()]
    eval_cfg_paths = []
    authorities = []
    for svc_name in ("journal_a", "journal_b"):
        cfg = nix_cfg("evaluatorConfig", {
            "journalService": svc_name, "sources": sources,
            "serviceFile": service_file, "psql": psql, "iets": producer_bin,
        })
        cfg_path = work / f"{svc_name}.json"
        cfg_path.write_text(json.dumps(cfg))
        auth = run([evaluator_bin, "--provision-journal", str(cfg_path)], env=env).strip()
        assert auth.startswith("hydra-journal-v1:"), auth
        cfg = nix_cfg("evaluatorConfig", {
            "journalService": svc_name, "sources": sources,
            "serviceFile": service_file, "psql": psql, "iets": producer_bin, "authority": auth,
        })
        cfg_path.write_text(json.dumps(cfg))
        authorities.append(auth)
        eval_cfg_paths.append(cfg_path)
        early = observe("journal-" + svc_name[-1])
        assert early["lanes"][svc_name[-1]]["journal"] == {
            "authority": auth, "epoch": 0, "target": [svc_name, service_file]}
    observe("journal-a", ok=False)
    assert authorities[0] != authorities[1]

    # 2. Provision demo/a and --attach-group demo/b using config.nix's setupAConfig + setupBConfig!
    setup_a = work / "setup-a.json"
    setup_a.write_text(json.dumps(nix_cfg("setupAConfig", {
        "authorityA": authorities[0], "evalHostA": "localhost",
        "serviceFile": service_file, "port": eval_ports[0],
    })))
    receipt_a = json.loads(run([setup_bin, str(setup_a)]))
    first_live = observe("setup-a")
    observe("journal-b", ok=False)
    receipt_a_path = work / "receipt-a.json"
    receipt_a_path.write_text(json.dumps(receipt_a | {"trustDirectSuccess": True}))

    setup_b = work / "setup-b.json"
    setup_b.write_text(json.dumps(nix_cfg("setupBConfig", {
        "authorityB": authorities[1], "receiptA": receipt_a, "evalHostB": "localhost",
        "serviceFile": service_file, "port": eval_ports[${if sharedEvaluation then "0" else "1"}],
    })))
    reverse = ${builtins.toJSON (if reverse == null then "" else reverse)}
    expected_cpu = {'legacy': 1, 'headroom': 5}.get(reverse, ${if budgetExperiment then "8" else "4"})
    if reverse in ('headroom', 'repeat'):
        assert json.loads(setup_b.read_text())['evaluationResourceLimits'] == [{'name': 'cpu', 'maximum': expected_cpu}]
        print('Fresh attached B evaluation limit:', expected_cpu, flush=True)
    if reverse == 'legacy':
        old_attach = json.loads(setup_b.read_text())
        assert old_attach.pop('evaluationResourceLimits') == [{'name': 'cpu', 'maximum': 4}]
        setup_b.write_text(json.dumps(old_attach))
    receipt_b = json.loads(run([setup_bin, "--attach-group", str(setup_b)]))
    receipt_b_path = work / "receipt-b.json"
    receipt_b_path.write_text(json.dumps(receipt_b | {"trustDirectSuccess": True}))

    observe("fresh", ok=False)
    boot = {"receipt_a": receipt_a, "receipt_b": receipt_b, "authorities": authorities}
    desired = dict(serviceFile=service_file, sources=sources, bindings={"bucket": "fixture"})
    ${lib.optionalString sharedEvaluation ''desired.update(evalHosts=["localhost", "localhost"], evalPorts=eval_ports)''}
    initial_state = observe()
    assert initial_state == observe("setup-b")
    assert first_live["managed"] == initial_state["managed"]
    assert first_live["lanes"]["a"] == initial_state["lanes"]["a"]
    assert first_live["lanes"]["b"] == {"journal": initial_state["lanes"]["b"]["journal"]}
    observe("setup-a", ok=False)
    if reverse == 'legacy':
        try:
            nix_cfg('installation', dict(desired, live=initial_state, boot=boot))
        except RuntimeError as e:
            assert 'Desired configuration' in str(e), e
        else:
            raise AssertionError('unexpectedly accepted fresh one-unit B ledger')
        old_saved = boot | {'sources': sources, 'safety_fingerprint': nix_cfg('fingerprint', boot)}
        record = nix_cfg('installation', dict(desired, live=initial_state, saved=old_saved, adoptLegacy=True))
        assert record == nix_cfg('installation', dict(desired, live=initial_state, saved=record))
    else:
        record = nix_cfg("installation", dict(desired, live=initial_state, boot=boot))
    assert record["version"] == 1${lib.optionalString recoveryProbe ''

      # Use both actual setup receipts with the packaged operator reader. This
      # is a structural preflight, not proof of a successful realization.
      def preflight(current):
          return subprocess.run([sys.executable, '-B', '${smoke}/smoke.py', 'recovery-inputs'],
                                input=json.dumps(current), text=True, capture_output=True, timeout=10)

      preflight_result = preflight(record)
      assert preflight_result.returncode == 0, preflight_result.stderr
      assert json.loads(preflight_result.stdout) == {'a': receipt_a, 'b': receipt_b}
      for key in ('scope', 'wireHistory', 'rule', 'destination', 'evaluator', 'evaluationPlacement'):
          partial = json.loads(json.dumps(record))
          del partial['receipt_b']['managedWarmQueue'][key]
          preflight_result = preflight(partial)
          assert preflight_result.returncode and not preflight_result.stdout
          assert 'AssertionError' in preflight_result.stderr, preflight_result.stderr
      print('Recovery preflight: both genuine setup receipts, six partial second-lane controls', flush=True)

      # Exercise the actual setup pair and the Nix safety fingerprint. Only
      # the local EKS file envelope, deployment and worker UIDs are fixtures.
      import hashlib
      state = work / 'smoke-state'
      state.mkdir()
      settings = dict(cluster='fixture', endpoint='https://example.invalid', region='us-east-2',
                      writer='127.0.0.1', cache_bucket='test')
      saved = nix_cfg('installation', dict(desired, live=initial_state, boot=boot,
                                           bindings=settings | dict(cacheKey='fixture-public')))
      body = json.dumps(saved | dict(version=2)).encode() + b'\n'
      intent = 'd' * 64
      done = hashlib.sha256(body).hexdigest() + ':' + intent + ':' + 'e' * 64
      pins = {'worker-a': 'uid-a', 'worker-b': 'uid-b'}
      (state / 'fleet-receipts.json').write_bytes(body)
      (state / 'fleet-roster.started').write_text(intent + '\n')
      (state / 'fleet-roster.complete').write_text(done + '\n')
      (state / 'worker-deployments.json').write_text(json.dumps(pins))

      def submission():
          return subprocess.run([sys.executable, '-B', '${smoke}/smoke.py', 'submission-inputs',
                                 str(state), 'fixture-public'], input=json.dumps(settings),
                                text=True, capture_output=True, timeout=10)

      result = submission()
      assert result.returncode == 0, result.stderr
      assert json.loads(result.stdout) == dict(a=receipt_a, b=receipt_b, pins=pins,
                                               fingerprint=nix_cfg('fingerprint', boot))
      (state / 'fleet-receipts.json').write_bytes(body[:-1])
      result = submission()
      assert result.returncode and 'mismatched roster witnesses' in result.stderr and not result.stdout
      print('Submission preflight: both genuine receipts, refused changed file with identical JSON', flush=True)''}
    assert [r["managedWarmQueue"]["evaluator"]["resourceLimits"][0]["maximum"]
            for r in (receipt_a, receipt_b)] == [${if budgetExperiment then "8" else "4"}, expected_cpu]

    def refuse(expected, **overrides):
        try:
            nix_cfg("installation", dict(desired, saved=record, live=initial_state) | overrides)
        except RuntimeError as e:
            assert expected in str(e), e
        else:
            raise AssertionError(f"accepted invalid installation: expected {expected}")

    legacy = boot | {"sources": sources, "safety_fingerprint": record["safety_fingerprint"]}
    ${
      if sharedEvaluation then
        "check_shared_installation()"
      else
        ''
          assert nix_cfg("installation", dict(desired, saved=legacy, adoptLegacy=True, live=initial_state)) == record
          # Upgrading the demo image may not rewrite the old report profile. Only
          # this exact transition is supported; the reverse, a mixed pair and a
          # simultaneous source change must still fail closed.
          def profile(extra):
              args = ["--impure", "--workers", "1", "--force-recurse", "--eval-store", "daemon", *extra]
              return {lane: src | {"evaluationArgs": args} for lane, src in sources.items()}

          prior = profile([])
          current = profile(["--max-memory-size", "0"])
          def install_profiles(profiles, **options):
              return nix_cfg("installation", dict(desired, live=initial_state) | {"sources": profiles} | options)

          bootstrap = {'saved': old_saved | {'sources': prior}, 'adoptLegacy': True} if reverse == 'legacy' else {'boot': boot}
          old_record = install_profiles(prior, **bootstrap)
          assert old_record["sources"] == prior
          assert install_profiles(current, saved=old_record) == old_record
          assert install_profiles(current, saved=legacy | {"sources": prior}, adoptLegacy=True) == old_record
          fresh = install_profiles(current, **({'saved': old_saved | {'sources': current}, 'adoptLegacy': True}
                                               if reverse == 'legacy' else {'boot': boot}))
          assert fresh["sources"] == current
          refuse("Unsupported or changed installation", saved=fresh, sources=prior)
          for changed in [dict(current, b=prior["b"]), dict(current, a=current["b"]), profile(["--max-memory-size", "8"])]:
              refuse("Unsupported or changed installation", saved=old_record, sources=changed)
        ''
    }
    for incompatible in [legacy, record | {"version": 2}, record | {"safety_fingerprint": "modified"}]:
        refuse("Unsupported or changed installation", saved=incompatible)
    refuse("Unsupported or changed installation", sources=dict(a=sources["b"], b=sources["a"]))
    refuse("Unsupported or changed installation", bindings={"bucket": "another"})
    refuse("Live fleet", saved=record | {"authorities": authorities[::-1]})
    # Same saved receipts and matching fingerprint, but another live database
    # or admission policy. Each observation must be independently necessary.
    import copy
    assert initial_state["managed"]["scalerElection"] is True
    # Bind both registrations on each lane; even matching saved receipts
    # cannot turn a different stream into a supported installation.
    for name in 'ab':
        for side in ('source', 'managed'):
            altered = copy.deepcopy(initial_state)
            policy = altered['lanes'][name]['ledger']['policy'][1]
            registration = policy[0] if side == 'source' else policy[1][0][0]
            registration['stream'] = 'registration-v1' if registration['stream'] == 'registration-v2' else 'registration-v2'
            refuse('Desired configuration', live=altered)
    # Neither a receipt nor a live ledger alone may select a different limit.
    other = 4 if expected_cpu != 4 else 1
    altered = copy.deepcopy(initial_state)
    altered['lanes']['b']['ledger']['binding'][1][0]['maximum'] = other
    refuse('Desired configuration', live=altered)
    altered = copy.deepcopy(record)
    altered['receipt_b']['managedWarmQueue']['evaluator']['resourceLimits'][0]['maximum'] = other
    refuse('Desired configuration', saved=altered)
    altered = copy.deepcopy(initial_state)
    altered["managed"]["scalerElection"] = False
    refuse("Live fleet", live=altered)
    # Omitting false fields is normal for a fixed fleet; removing a true
    # field in an elastic installation is not a compatibility shortcut.
    for flag in [${lib.optionalString (!hostMode) ''"reserveWhileCold", ''}"scalerElection"]:
        altered = copy.deepcopy(record)
        del altered["receipt_b"][flag]
        refuse("Desired configuration", saved=altered)
    for path, reason in [
        ("managed.scope", "Live fleet"), ("managed.workers", "Live fleet"),
        ("lanes.a.journal.authority", "Live fleet"),
        ("lanes.b.ledger.policy", "Desired configuration"),
        ("lanes.a.source.ledgerHistory", "Desired configuration"),
        ("lanes.b.ledger.lineage", "Desired configuration"),
        ("lanes.b.source.allocation", "Desired configuration"),
    ]:
        altered = copy.deepcopy(initial_state)
        target = altered
        *prefix, key = path.split(".")
        for name in prefix:
            target = target[name]
        target[key] = "foreign"
        refuse(reason, live=altered)
    # The legacy fingerprint covers only lane A's shared destination.
    altered = copy.deepcopy(record)
    altered["receipt_b"]["managedWarmQueue"]["destination"]["ledgerHistory"] = "0" * 32
    refuse("Desired configuration", saved=altered)
    qa = receipt_a["managedWarmQueue"]
    highs_port = free_port()
    gw_port = free_port()
    configs = nix_cfg("fleetConfigs", {
        "receiptA": receipt_a, "receiptB": receipt_b, "sources": sources,
        ${lib.optionalString sharedEvaluation ''"authorities": authorities,''}
        "evalHosts": ["localhost", "localhost"], "evalPorts": eval_ports,
        ${lib.optionalString (
          !load && !expansionProbe && profile == null
        ) ''"workerHosts": ["localhost", "localhost"], "workerPorts": [free_port(), free_port()],''}
        "plannerHost": "localhost", "plannerPort": highs_port,
        "serviceFile": service_file, "psql": psql, "iets": producer_bin, "readinessBudgetMs": 500,
    })
    old_stream = ${if oldStream then "True" else "False"}
    polling_field = 'managedSuccessorPolling' if old_stream else 'managedSuccessorPolicy'
    for lane in 'ab':
        full = configs[f'reconcile-{lane}.json']
        assert full['managedSuccessorPolicy'] == dict(repair=True, autoSelect=True, autoSettle=False)
        if old_stream:
            del full['managedSuccessorPolicy']
            full['managedSuccessorPolling'] = 'auto-select-group'
    cfg_files = {}
    for name, val in configs.items():
        p = work / name
        p.write_text(json.dumps(val))
        cfg_files[name] = p

    # Separate an untouched fleet from both a partial and a complete roster.
    # Missing tables on B do not make it safe to reapply A's non-idempotent DDL.
    assert observe("unrostered") == {"unrostered": True}
    for lane in ("a", "b"):
        full = configs[f"reconcile-{lane}.json"]
        sp = work / f"succ-{lane}.json"
        sp.write_text(json.dumps({k: v for k, v in full.items() if k != polling_field}))
        run([reconciler_bin, "--install-managed-successors", str(sp)])
        observe("unrostered", ok=False)
        observe("roster", ok=False)
        run([reconciler_bin, "--install-managed-successor-selection", str(sp)])
        if not ${if migration == "before-install" then "True" else "False"}:
            run([reconciler_bin, "--install-roster", str(cfg_files[f"reconcile-{lane}.json"])])

    upgrading = ${if upgradeTo == null then "False" else "True"}
    def install_observer():
        observe("unrostered", ok=False)
        assert [row["lane"] for row in observe("roster")] == ["a", "b"]
        observe("setup-b", ok=False)

        # Use a separate local login over the Unix socket (no application credentials).
        # It must read the same immutable bindings, not change them or read reports.
        run([psql, "-X", "-c", "CREATE ROLE hydra_observer LOGIN", "-f", "${../../modules/ec2/grant-observer.sql}"])
        ${lib.optionalString (
          upgradeTo == null
        ) "run([psql, '-X', '-f', '${../../modules/ec2/grant-retirement-audit.sql}'])"}
        ${lib.optionalString (
          upgradeTo == null
          && (
            sharedEvaluation || accountingProbe || reverse == "late" || history != null || legacyDisposition
          )
        ) "run([psql, '-X', '-f', '${../../modules/ec2/grant-settlement-audit.sql}'])"}
        restricted = work / "restricted.conf"
        restricted.write_text("".join(f"[{db}]\ndbname={db}\nuser=hydra_observer\n"
                                      for db in "managed source_a source_b ledger_a ledger_b journal_a journal_b".split()))
        for args in [(), ("roster",)]:
            assert observe(*args, services=str(restricted)) == observe(*args)
        if upgrading:
            observe('progress', ok=False, services=str(restricted))
        else:
            assert observe("progress", services=str(restricted)) == observe("progress") == {
                db: [] for db in "managed source_a source_b ledger_a ledger_b journal_a journal_b".split()} | {"directory": {}}
        for sql in ("DELETE FROM hydra_resource_reserved.trigger_cursor WHERE false",
                    "SELECT * FROM hydra_resource_reserved.report_rows LIMIT 0",
                    "SELECT * FROM hydra_resource_reserved.report_successors LIMIT 0"):
            denied = subprocess.run([psql, "-X", "-U", "hydra_observer", "-d", "ledger_a", "-c", sql],
                                    text=True, capture_output=True)
            assert denied.returncode and "permission denied" in denied.stderr, denied

        return restricted

    restricted = ${if migration == "before-install" then "None" else "install_observer()"}

    ${
      lib.optionalString entryProbe (
        ''run([psql, "-X", "-f", "${../../modules/ec2/grant-release-audit.sql}"])''
        + "\n"
        + ''
          # Upgrade both prior delivery views and install fresh on the other
          # databases. A DBA repeat must not reset the ledger.
          run([psql, '-X', '-v', 'ON_ERROR_STOP=1', '-d', 'journal_a', '-c',
               "CREATE VIEW fleet_evidence.delivery AS SELECT 0::bigint AS invalid, '[]'::jsonb AS tokens"])
          run([psql, '-X', '-v', 'ON_ERROR_STOP=1', '-d', 'managed', '-c',
               "CREATE VIEW fleet_evidence.delivery AS SELECT 0::bigint AS invalid, '[]'::jsonb AS tokens, 2 AS format"])
          for _ in range(2):
              run([psql, "-X", "-f", "${../../modules/ec2/grant-settlement-audit.sql}"])
        ''
        + "\n"
        + builtins.readFile ../../tests/fleet/entry.py
      )
    }${
      lib.optionalString (history != null || legacyDisposition) ''
        run([psql, '-X', '-f', '${../../modules/ec2/grant-release-audit.sql}'])
        run([psql, '-X', '-f', '${../../modules/history/grant-history.sql}'])
        op_path = '${../../modules/ec2}'
        ${builtins.readFile ../../tests/fleet/history.py}
      ''
    }${lib.optionalString syntheticResult (builtins.readFile ../../tests/fleet/synthetic_worker.py)}
    ${lib.optionalString outage (builtins.readFile ../../tests/fleet/outage.py)}
    ${lib.optionalString legacyDisposition ''
      history_client = '${lib.getExe (import ../../modules/history { inherit pkgs; })}'
      ${builtins.readFile ../../tests/fleet/v1_disposition.py}
    ''}${lib.optionalString expansionProbe ''
      sys.path.insert(0, '${../../modules/ec2}')
      probe = ['${lean}/bin/hydra-lean', '--run', '${../../tests/fleet/Expansion.lean}']
      ${builtins.readFile ../../tests/fleet/expansion.py}
      ${builtins.readFile ../../tests/fleet/migration.py}
      ${
        let
          claimants =
            pools:
            lib.mapAttrsToList (_: slot: slot.claimant) (import ./pools.nix { inherit lib pools; }).slots;
          extra = lib.subtractLists (claimants builderPools) (claimants loadPools);
        in
        "def expand(): return migrate(${builtins.toJSON extra}, '${renderWith loadPools}')"
      }
      migration = '${migration}'
      if migration == 'installed':
          reserve_without_grant()
    ''}
    ${lib.optionalString shutdownProbe ''
      subprocess.run([sys.executable, "${../../tests/fleet/scheduler_stop.py}", psql, scheduler_bin,
                      str(cfg_files["shared-schedule.json"]), reconciler_bin,
                      str(cfg_files["reconcile-b.json"]), service_file], check=True, timeout=160)
      sys.exit(0)
    ''}

    # 3. Start BOTH PostgreSQL evaluators (--serve-postgres), HiGHS, and portfolio web-gateway!
    eval_a_proc = subprocess.Popen([evaluator_bin, "--serve-postgres", str(eval_cfg_paths[0]), f"127.0.0.1:{eval_ports[0]}"], env=env, process_group=0)
    eval_b_proc = subprocess.Popen([evaluator_bin, "--serve-postgres", str(eval_cfg_paths[1]), f"127.0.0.1:{eval_ports[1]}"], env=env, process_group=0)
    highs_proc = subprocess.Popen([highs_bin, f"127.0.0.1:{highs_port}"])
    gw_proc = subprocess.Popen([gateway_bin, str(cfg_files["gateway.json"]), str(gw_port)])
    procs = [eval_a_proc, eval_b_proc, highs_proc, gw_proc]
    try:
        def gw_ready():
            try:
                with urlopen(f"http://127.0.0.1:{gw_port}/api/v1/ready", timeout=2) as r:
                    return r.status == 200 and json.load(r).get("ready") is True
            except Exception:
                return False

        wait_for(gw_ready, "portfolio web-gateway /api/v1/ready did not return 200")

        def gateway(path, payload):
            data = None if payload is None else json.dumps(payload).encode()
            req = Request(f"http://127.0.0.1:{gw_port}{path}", data=data,
                          headers={"Content-Type": "application/json"})
            with urlopen(req, timeout=10) as resp:
                assert resp.status == (202 if data else 200)
                return json.load(resp)

        def wait_transferred(lane, tid):
            def step():
                run([reconciler_bin, "--visit-roster", str(cfg_files[f"reconcile-{lane}.json"])])
                return run([reconciler_bin, str(work / f"receipt-{lane}.json"), tid]).strip() == "transferred"
            wait_for(step, f"reconciler did not transfer {tid}")

        ${
          if budgetExperiment then
            ''
              sys.exit(BudgetTrial(
                  work=work, receipts={'a': receipt_a, 'b': receipt_b}, authority=authorities[0],
                  record=record, refuse=refuse, cfg_files=cfg_files, reconciler_bin=reconciler_bin,
                  issuer_bin=issuer_bin, nix_cfg=nix_cfg, read_rows=read_rows, wait_for=wait_for,
                  evidence=lambda: read_evidence(read_rows), exact_evaluations=exact_evaluations,
                  submit_run=lambda lane, trigger: DemoRun(gateway, lane, trigger, force=True),
                  **json.loads('${builtins.toJSON (budget // { hosts = hostMode; })}'),
              ).run())
            ''
            + "    "
          else if gatewayLookup then
            "sys.exit(gateway_lookup())\n    "
          else
            lib.optionalString (sharedEvaluation && history == null)
              "sys.exit(${if listenerDrain then "drain_listener" else "shared_delivery"}(gateway))\n    "
        }${
          lib.optionalString (
            checkpointBarrier != null
          ) "sys.exit(checkpoint_race(gateway, wait_transferred, '${checkpointBarrier}'))\n    "
        }${
          lib.optionalString (history != null)
            "sys.exit(handover_test(gateway, '${lib.getExe history.client}', ${fixtureWorker}, '${lib.optionalString oldStream history.next}', shared=${
              if sharedEvaluation then "True" else "False"
            }))\n    "
          + lib.optionalString outage "sys.exit(evaluator_outage(gateway, ${fixtureWorker}))\n    "
        }${lib.optionalString historicalReads "sys.exit(historical_reads(gateway, wait_transferred))\n    "}${
          lib.optionalString (profile != null)
            "sys.exit(profile_pass(${builtins.toJSON profile}, gateway, wait_transferred, '${lib.optionalString timed timing.server}', '${lib.optionalString timed timing.client}', '${lib.optionalString timed timing.claim}'))"
        }
        ${
          lib.optionalString (
            parallelJournal != null
          ) "sys.exit(parallel_transfer(gateway, '${parallelJournal}'))\n    "
        }${lib.optionalString (reverse == "late") "sys.exit(late_evaluator(gateway))\n    "}if reverse:
            returning = reverse_succession(reverse == 'legacy', gateway)
            ${lib.optionalString repeatLoss "repeat_takeover(returning, gateway, reverse == 'headroom')"}
            sys.exit(0)
        load = ${if load then "True" else "False"}
        ${lib.optionalString fallbackProbe "sys.exit(fallback_race('${./inspect-assignment.sh}', '${./replan.py}'))\n    "}if load or ${
          if expansionProbe then "True" else "False"
        }:
            for lane in sources:
                (work / f"{lane}.nix.done").touch()
        ${
          lib.optionalString (builtins.elem migration [
            "cold"
            "before-install"
          ]) "burst = {}\n    sys.exit(expand())\n    "
        }burst_start = time.monotonic()
        burst = {lane: DemoRun(gateway, lane, f"burst-{lane}", force=True) for lane in ("a", "b")}
        assert [burst[lane].run_id for lane in ("a", "b")] == [1, 1001]

        ${lib.optionalString entryProbe "before_reconciliation()\n    "}wait_transferred("a", "burst-a")
        wait_transferred("b", "burst-b")

        if load:
            for i in range(2, 10):
                lane = "ab"[i % 2]
                tid = f"load-{i}"
                (work / f"{lane}.nix").write_text(tid)
                DemoRun(gateway, lane, tid, force=True)
                wait_transferred(lane, tid)

        ${lib.optionalString load "    queue_samples = [submitted()]\n    "}def highs_open():
            try:
                with socket.create_connection(("localhost", highs_port), timeout=1):
                    return True
            except OSError:
                return False

        wait_for(highs_open, "HiGHS planner did not listen")
        for batch in range(4 if load else 1):
            start = time.monotonic()
            print(f"Starting placement pass {batch + 1}", flush=True)
            result = run([scheduler_bin, "schedule-managed-warm-shared-group", str(cfg_files["shared-schedule.json"]), "--once"])
            print(f"Placement pass {batch + 1}: {time.monotonic() - start:.1f}s", result, flush=True)${lib.optionalString load "\n        queue_samples.append(submitted())"}

        ${lib.optionalString chargedStop "sys.exit(charged_lock_test())\n    "}${lib.optionalString expansionProbe "sys.exit(expand())\n    "}${lib.optionalString entryProbe "sys.exit(pre_entry(['${lean}/bin/hydra-lean', '--run', '${../../tests/fleet/Entry.lean}'], '${./inspect-assignment.sh}', '${./replan.py}'))\n    "}# 4. Elected PostgreSQL scaler (from config.nix's scalerConfig) wakes BOTH cold Deployments!
        wake_workers()

        # Observe with outstanding placements. No second provisioning,
        # roster writes, new history IDs or lost reservations on reinstall.
        def held():
            return run([psql, "service=managed", "-tAc",
                        "SELECT request_id, generation, operation FROM hydra_resource_reserved.slot_grants WHERE held ORDER BY 1,2,3"],
                       env=os.environ | {"PGSERVICEFILE": service_file}).strip().splitlines()

        before = held()
        assert len(before) == len(qa["rule"]["placements"]) == (8 if load else 2), before
        live = observe()
        assert initial_state == live
        assert nix_cfg("installation", dict(desired, live=live, saved=record)) == record
        assert held() == before

        if load:
            print("Eight cold workers woken with ten submissions:", before)
            ${lib.optionalString load "save_placements(queue_samples)\n        "}sys.exit(0)

        # 5. Spot no-show -> retire unused & replan onto On-Demand at assignment 1!
        sched_b = cfg_files["lane-b-schedule.json"]
        def assignment(lane):
            inspect = run(['bash', '${./inspect-assignment.sh}', lane, burst[lane].trigger_id],
                          env=os.environ | {'PGSERVICEFILE': service_file})
            record = json.loads(inspect)
            assert record['invocation'] == str(burst[lane].run_id) and record['state'] == 'pending'
            return record

        def preflight(snapshot, fallback, denial=None):
            grant = next(g for g in snapshot['assignments'] if g['held'])
            command = [sys.executable, '${./replan.py}', 'inspect', 'unused', snapshot['lane'], snapshot['trigger'],
                       grant['claimant'], grant['operation'], "", fallback]
            result = subprocess.run(command, input=json.dumps(snapshot), capture_output=True, text=True, timeout=10)
            if denial:
                assert result.returncode and denial in result.stderr and not result.stdout, result
            else:
                assert not result.returncode and int(result.stdout) == grant['assignment'] + 1, result

        fresh = {lane: assignment(lane) for lane in burst}
        by_slot = {r['assignments'][0]['claimant']: lane for lane, r in fresh.items()}
        assert by_slot.keys() == {'19', '20'}
        steady, spot = by_slot['19'], by_slot['20']
        for snapshot in fresh.values():
            [g] = snapshot['assignments']
            assert g['assignment'] == 0 and g['held'] and not g['launch'] and not g['actor'] and not g['quiet']
        spot_cfg = cfg_files[f'lane-{spot}-schedule.json']
        spot_tid = burst[spot].trigger_id
        preflight(fresh[steady], '20', denial='already occupied')
        preflight(fresh[spot], '19', denial='already occupied')
        assert held() == before
        # First request a fallback which definitely has its own held
        # assignment. Bypass the example operator only in this fixture.
        busy = run([scheduler_bin, 'replan-unused-managed-warm-group', str(cfg_files[f'lane-{steady}-schedule.json']),
                    burst[steady].trigger_id, '19', '20']).strip()
        dropped = assignment(steady)
        print('H11: requested busy fallback 20:', busy, dropped, flush=True)
        assert busy == 'retired-unused'
        fresh[steady]['assignments'][0].update(held=False, launch='retired-unused')
        for item in fresh.values():
            item['occupied'] = ['20']
        assert assignment(spot) == fresh[spot] and dropped == fresh[steady] and len(held()) == 1
        burst[steady].replay()
        assert burst[steady].read()['status'] == 'pending'

        preflight(fresh[spot], '19')
        replanned = json.loads(run([scheduler_bin, "replan-unused-managed-warm-group", str(spot_cfg), spot_tid, "20", "19"]))
        assert replanned == {"action": "replanned", "assignment": 1, "claimant": "19", "operation": "81"}, replanned

        preflight(assignment(spot), '20', denial='already tried')
        print('H11: preflight matched busy, free and previously tried fallback on the same jobsets', flush=True)

        # 6. Validate config.nix's workerConfig (S3 custody + staging cache) & recoveryConfig!
        bad_exec = work / "bad-worker-exec"
        bad_exec.mkdir(exist_ok=True)
        bad_worker_cfg = work / "worker-bad-pub.json"
        bad_worker_cfg.write_text(json.dumps(nix_cfg("workerConfig", {
            "receiptA": receipt_a, "claimant": "19", "cacheBucket": "hydra-fleet-cache", "region": "us-east-2",
            "signingKeyPath": str(work / "missing-signing-key"), "serviceFile": service_file,
            "host": "127.0.0.1", "port": free_port(), "directory": str(bad_exec),
            "advertisedDerivationCaches": {"builder": "http://staging-cache.hydra-fleet.svc.cluster.local:8081"},
            "compression": "none",
        })))
        bad_worker = subprocess.run(
            [worker_pod_bin, str(bad_worker_cfg)],
            env=os.environ | {"HYDRA_WORKER_INSTANCE": "pod-uid-fail-closed-check"},
            text=True, capture_output=True,
        )
        assert bad_worker.returncode != 0 and "unexpected" not in bad_worker.stderr, bad_worker.stderr

        rec_dir = work / "recovery-dir"
        rec_dir.mkdir(exist_ok=True)
        rec_profile = work / "recovery-profile.json"
        rec_profile.write_text(json.dumps(nix_cfg("recoveryConfig", {
            "receipt": receipt_a, "cacheBucket": "hydra-fleet-cache", "region": "us-east-2",
            "trustedPublicKey": "hydra-test-1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
            "directory": str(rec_dir.resolve()),
        })))
        rec_check = subprocess.run([issuer_bin, "--recover-published-from-cache", str(rec_profile), "burst-a"], text=True, capture_output=True)
        assert rec_check.returncode != 0 and "missing successful grouped realization receipt" in rec_check.stderr, rec_check.stderr

        # 7. Vanished claimed Pod -> wrong-actor refusal + retired-claimed quiescence + fallback replanning!
        run([
            psql, "service=managed", "-v", "ON_ERROR_STOP=1", "-c",
            "INSERT INTO hydra_resource_reserved.launches (request_id, generation, assignment, state, boundary, occurrence, instance) "
            "SELECT g.request_id, g.generation, g.assignment, 'claimed', convert_to('fleet-boundary', 'UTF8'), "
            "convert_to('occ-lost-1', 'UTF8'), convert_to('pod-uid-lost-19', 'UTF8') "
            "FROM hydra_resource_reserved.recoverable_grants g "
            "JOIN hydra_resource_reserved.slot_grants s USING (request_id, generation, operation) "
            "WHERE g.claimant = 19 AND g.assignment = 1 AND s.held;",
        ], env=os.environ | {"PGSERVICEFILE": service_file})
        # Synthetic claim on a disposable fixture, not a worker expected to
        # finish normally. The CLI's `claimed` reply is *not* a status read.
        def claimed_grant():
            rows = [json.loads(line) for line in read_rows('managed', _BUILDS).splitlines()]
            [held] = [r for r in rows if r[6]]
            assert held[2] == 'pending' and held[4:8] == [81, 1, True, 19]
            assert held[9:12] == [b'pod-uid-lost-19'.hex(), None, None]
            return held

        live_claim = claimed_grant()
        assert live_claim[8] == 'claimed'
        assert subprocess.run([scheduler_bin, "replan-lost-managed-warm-group", str(spot_cfg), spot_tid, "19", "wrong-pod-uid"], text=True, capture_output=True).returncode != 0
        assert claimed_grant() == live_claim
        assert run([scheduler_bin, 'replan-unused-managed-warm-group', str(spot_cfg), spot_tid, '19']).strip() == 'claimed'
        after_unused = claimed_grant()
        if old_stream:
            assert after_unused == [*live_claim[:8], 'retired-claimed', *live_claim[9:]], after_unused[:11]
            print('H11 legacy control: same unflagged command fenced the earlier claim', flush=True)
        else:
            assert after_unused == live_claim, after_unused[:11]
            print('H11: replan-unused returned claimed, kept exact launch, charge and identity, no quiet evidence.', flush=True)
        assert run([scheduler_bin, "replan-lost-managed-warm-group", str(spot_cfg), spot_tid, "19", "pod-uid-lost-19"]).strip() == "retired-claimed"

        (work / "b.nix.done").write_text("done\n")
        wait_for(
            lambda: (
                run([reconciler_bin, str(receipt_b_path), "burst-b"]),
                run([psql, "service=ledger_b", "-tAc", "SELECT count(*) FROM hydra_resource_reserved.slot_grants WHERE held;"], env=os.environ | {"PGSERVICEFILE": service_file}).strip() == "0",
            )[1],
            "burst-b did not settle before burst-c",
            seconds=20,
        )
        req_c = Request(
            f"http://127.0.0.1:{gw_port}/api/v1/jobsets/demo/b/trigger",
            data=json.dumps({"triggerId": "burst-c", "force": True}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urlopen(req_c, timeout=10) as resp:
            assert resp.status == 202
        wait_transferred("b", "burst-c")
        assert gateway("/api/v1/jobsets/demo/b", None)["jobset"]["latest"]["id"] == 1002
        burst["b"].replay()
        assert burst["b"].read()["id"] == 1001

        def schedule_c():
            run([scheduler_bin, "schedule-managed-warm-shared-group", str(cfg_files["shared-schedule.json"]), "--once"])
            return run(
                [
                    psql, "service=managed", "-tAc",
                    "SELECT g.claimant::text || '|' || g.request_id::text || '|' || g.generation::text || '|' || g.assignment::text "
                    "FROM hydra_resource_reserved.recoverable_grants g "
                    "JOIN hydra_resource_reserved.slot_grants s USING (request_id, generation, operation) "
                    "WHERE s.held;",
                ],
                env=os.environ | {"PGSERVICEFILE": service_file},
            ).strip()

        held_r = wait_for(schedule_c, "shared scheduler did not admit burst-c", seconds=20)
        claimant_r, req_id_r, gen_r, assign_r = held_r.split("|")
        fallback_r = "20" if claimant_r == "19" else "19"
        expected_op_r = "82" if fallback_r == "20" else "81"
        run([
            psql, "service=managed", "-v", "ON_ERROR_STOP=1", "-c",
            f"INSERT INTO hydra_resource_reserved.launches (request_id, generation, assignment, state, boundary, occurrence, instance) "
            f"VALUES ({req_id_r}, {gen_r}, {assign_r}, 'claimed', convert_to('fleet-boundary', 'UTF8'), "
            f"convert_to('occ-lost-r', 'UTF8'), convert_to('pod-uid-lost-r', 'UTF8'));",
        ], env=os.environ | {"PGSERVICEFILE": service_file})
        lost_replanned = json.loads(
            run([scheduler_bin, "replan-lost-managed-warm-group", str(sched_b), "burst-c", claimant_r, "pod-uid-lost-r", fallback_r])
        )
        assert lost_replanned == {"action": "replanned", "assignment": 1, "claimant": fallback_r, "operation": expected_op_r}, lost_replanned

        # 8. REAL killed-eval-a -> eval-b automatic in-flight takeover.
        print(f"Releasing burst-a after {time.monotonic() - burst_start:.1f}s of fixture activity", flush=True)
        (work / "a.nix.done").write_text("done\n")
        wait_for(
            lambda: (
                run([reconciler_bin, str(receipt_a_path), "burst-a"]),
                run([psql, "service=ledger_a", "-tAc", "SELECT count(*) FROM hydra_resource_reserved.slot_grants WHERE request_id = 1 AND held;"], env=os.environ | {"PGSERVICEFILE": service_file}).strip() == "0",
            )[1],
            "burst-a did not seal cleanly before evaluator loss test",
            seconds=20,
        )
        (work / "a.nix.done").unlink()
        (work / "a.nix.release").unlink()

        req_failover = Request(
            f"http://127.0.0.1:{gw_port}/api/v1/jobsets/demo/a/trigger",
            data=json.dumps({"triggerId": "eval-loss-1", "force": True}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urlopen(req_failover, timeout=10) as resp:
            body_f = json.load(resp)
            assert resp.status == 202 and body_f["runId"] == 2, body_f

        def prefix_ingested():
            run([reconciler_bin, "--visit-roster", str(cfg_files["reconcile-a.json"])])
            row = run(
                [psql, "service=ledger_a", "-tAc", "SELECT count(*) FROM hydra_resource_reserved.report_cursor WHERE request_id = 2 AND frontier >= 1 AND total IS NULL;"],
                env=os.environ | {"PGSERVICEFILE": service_file},
            ).strip()
            return int(row) >= 1

        wait_for(prefix_ingested, "reconciler-a did not ingest unsealed prefix report from eval-a", seconds=20)
        death = terminate_evaluator(eval_a_proc, 'a', 2)

        (work / "a.nix.release").write_text("go\n")
        (work / "a.nix.done").write_text("done\n")

        def auto_takeover_transferred():
            res = subprocess.run([reconciler_bin, "--visit-roster", str(cfg_files["reconcile-a.json"])], text=True, capture_output=True)
            succ = run([psql, "service=ledger_a", "-tAc", "SELECT count(*) FROM hydra_resource_reserved.report_successors;"], env=os.environ | {"PGSERVICEFILE": service_file}).strip()
            return int(succ) >= 1 and "transferred" in res.stdout

        wait_for(auto_takeover_transferred, "automatic selection did not take over killed eval-a onto eval-b", seconds=30)
        rescued_rows = int(run([psql, "service=managed", "-tAc", "SELECT count(*) FROM hydra_resource_reserved.recoverable_requests;"], env=os.environ | {"PGSERVICEFILE": service_file}).strip())
        assert rescued_rows >= 3, rescued_rows

        def schedule_eval_loss():
            res = subprocess.run(
                [scheduler_bin, "schedule-managed-warm-shared-group", str(cfg_files["shared-schedule.json"]), "--once"],
                text=True,
                capture_output=True,
            )
            assert "unconfirmed grouped evaluator grant" not in res.stderr, res.stderr
            if res.returncode != 0:
                raise RuntimeError(f"schedule-managed-warm-shared-group failed ({res.returncode}):\nstdout={res.stdout}\nstderr={res.stderr}")
            return run(
                [
                    psql,
                    "service=managed",
                    "-tAc",
                    f"SELECT g.claimant::text || '|' || g.request_id::text || '|' || g.generation::text || '|' || g.assignment::text "
                    f"FROM hydra_resource_reserved.recoverable_grants g "
                    f"JOIN hydra_resource_reserved.slot_grants s USING (request_id, generation, operation) "
                    f"WHERE s.held AND g.request_id <> {req_id_r};",
                ],
                env=os.environ | {"PGSERVICEFILE": service_file},
            ).strip()

        rescued_grant = wait_for(
            schedule_eval_loss,
            "shared scheduler did not grant rescued eval-loss-1 assignment-1 transfer",
            seconds=20,
        )
        assert rescued_grant, rescued_grant

        rec_eval_loss = subprocess.run(
            [issuer_bin, "--recover-published-from-cache", str(rec_profile), "eval-loss-1"],
            text=True,
            capture_output=True,
        )
        assert "unconfirmed grouped evaluator grant" not in rec_eval_loss.stderr, rec_eval_loss.stderr
        assert rec_eval_loss.returncode != 0 and "missing successful grouped realization receipt" in rec_eval_loss.stderr, rec_eval_loss.stderr

        # Distinguish a delivered child from terminal *evaluation* accounting.
        # Restore the first authority, admit a fresh request on the very same
        # lane, then re-visit the entire roster. No edits to completion tables.
        primary = subprocess.Popen([evaluator_bin, "--serve-postgres", str(eval_cfg_paths[0]),
                                    f"127.0.0.1:{eval_ports[0]}"], env=env)
        procs.append(primary)
        (work / 'a.nix').write_text('after-loss')
        following = DemoRun(gateway, 'a', 'after-loss', force=True)
        assert following.run_id == 3
        # Only the installed group roster understands held assignment 1.
        following.replay()

        require_fresh_evaluation(following)
        expected = {1: ('a', 'burst-a'), 1001: ('b', 'burst-b'), 1002: ('b', 'burst-c'),
                    2: ('a', 'eval-loss-1'), 3: ('a', 'after-loss')}
        for _ in range(len(expected)):
            run([reconciler_bin, '--visit-roster', str(cfg_files['reconcile-a.json'])])
        snapshot = read_evidence(read_rows)
        selected, held_evaluations = exact_evaluations(snapshot, expected, 2, prefixes='ab', prefix='prefix')
        assert selected[3].endswith('-fleet-after-loss.drv')
        # Negative controls, on the readback only. Keep counts, run ids and
        # JSON semantics intact when testing the byte comparison.
        import copy
        citation_cases = ('selected line', 'assignment', 'authority', 'input', 'evaluator', 'managed policy', 'outputs')
        cases = ('prefix', 'suffix', 'marker', 'child', 'hold', 'ordinary', 'extra',
                 'scope', 'submission', 'binding', 'trigger', 'transfer', 'policy', 'grants',
                 'ordinary submission', 'citation digest', 'journal binding', 'changed authority') + citation_cases
        for case in cases:
            edited = copy.deepcopy(snapshot)
            lane = edited['lanes']['a']
            ticket, = lane['successors']
            if case in ('scope', 'submission', 'binding'):
                registered, = [row for row in lane['runs'] if row[0] == 2]
                registered[{'scope': 2, 'submission': 3, 'binding': 4}[case]] = '0' * 64
            elif case == 'trigger':
                ticket[14]['trigger'][1][0] = ticket[14]['transfer'][1][1][0][1][0] = b'another'.hex()
            elif case == 'transfer':
                ticket[14]['transfer'][1][1][1][1][0][1] += ' '
            elif case == 'policy':
                ticket[14]['installed'] += '20'
            elif case == 'grants':
                ticket[14]['authorized'].reverse()
            elif case in ('prefix', 'suffix'):
                ticket[11 if case == 'prefix' else 12]['rows'][0][1] += ' '
            elif case == 'marker':
                ticket[11]['marker'] = [2, b'"completed"'.hex()]
                ticket[12]['marker'] = None
            elif case == 'child':
                ticket[5] = edited['children'][0][0]
            elif case == 'hold':
                lane['ledger'][0][6] = True
            elif case == 'ordinary':
                lane['ledger'][0][-1][0][2] += '20'
            elif case == 'extra':
                edited['children'].append(edited['children'][0])
            elif case == 'ordinary submission':
                lane['runs'][0][3] = '0' * 64
            elif case == 'journal binding':
                lane['attempts'][0][6] += '00'
            elif case == 'changed authority':
                lane['attempts'][0][7] += '-other'
            else:
                # An ordinary citation has no successor ticket. Change its
                # contents AND its digest; retain the same selected job.
                item, = [row for row in edited['children'] if row[1] == 1]
                data = json.loads(item[7])
                if case == 'citation digest':
                    item[6] = '0' * 64
                else:
                    if case == 'selected line':
                        data['firstEvaluation'][1][1] += ' '
                    elif case == 'evaluator':
                        data['firstEvaluation'][1][0] += ' '
                    elif case == 'managed policy':
                        data['managedEvaluation'][0] += '20'
                    elif case == 'input':
                        data['headlessReport']['binding'] += '00'
                    elif case == 'outputs':
                        data['headlessReport']['outputs'].append(['out', None])
                    elif case == 'authority':
                        data['headlessReport']['authority'] += '-other'
                    else:
                        assert case == 'assignment'
                        data['headlessReport']['assignment'] = '1'
                    item[7] = json.dumps(data)
                    item[6] = _sha256(item[7].encode()).hexdigest()
            try:
                exact_evaluations(edited, expected, 2, prefixes='ab', prefix='prefix')
            except AssertionError:
                continue
            raise AssertionError('undetected settlement mismatch: ' + case)
        print(f'Verified five one-child registrations, ordinary and successor authorization, fresh evaluation and {len(cases)} controls.', flush=True)
        if ${if accountingProbe then "True" else "False"}:
          ${lib.optionalString oldStream "visits = compare_registration('${renderWith null}', '${
            lib.optionalString (nextVisit != null) (lib.getExe nextVisit)
          }')"}
          ${
            lib.optionalString (upgradeTo != null)
              "reconciler_bin, scheduler_bin = switch_controller('${lib.getExe upgradeTo.hydra-evaluation-reconciler-postgres}', '${lib.getExe upgradeTo.hydra-scheduler-postgres}')\n      "
          }retire_evaluation('a', 2, 'eval-loss-1', death)
          for _ in range(3):
              run([reconciler_bin, '--visit-roster', str(cfg_files['reconcile-a.json'])])
          following.replay()
          actual, held_evaluations = exact_evaluations(read_evidence(read_rows), expected, 2, prefixes='ab', prefix='prefix')
          assert actual == selected
          assert not held_evaluations, 'H8: released neither evaluator after selection and authority return'
          if upgrading:
              verify_transition()
          check_transfer_audit('a', 2, 'external-termination')

        progress = observe("progress", services=str(restricted))
        assert progress.pop("directory") == {}
        assert all(rows and len(set(rows)) == len(rows) and all(len(d) == 64 for d in rows)
                   for rows in progress.values()), {db: len(rows) for db, rows in progress.items()}
        if ${if nextVisit != null then "True" else "False"}:
            require_registration_refusal(visits)
        print("Verified examples/eks-fleet/config.nix outputs end-to-end against Hydra and PostgreSQL 18!")
    finally:
        ${lib.optionalString outage "(work / 'b.nix.before-first').unlink(missing_ok=True)\n    "}for lane in ("a", "b"):
            (work / f"{lane}.nix.release").write_text("go\n")
            (work / f"{lane}.nix.done").write_text("done\n")
        for proc in procs:
            if proc.poll() is None:
                proc.terminate()
        for proc in procs:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
  '';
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
            ${timeout} --kill-after=5s 30s ${lean}/bin/hydra-lean --run ${../../tests/fleet/Client.lean} \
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
                ${timeout} --kill-after=5s 30s ${lean}/bin/hydra-lean --run ${../../tests/fleet/Client.lean} \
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
          ${timeout} --kill-after=5s ${
            if history != null || budgetExperiment then
              "360s"
            else if profile != null then
              "1540s"
            else if load || repeatLoss then
              "300s"
            else
              "120s"
          } ${driver} \
            ${evalConfig} \
            ${postgres}/bin/psql \
            ${pkgs.lib.getExe packages.hydra-managed-warm-setup-postgres} \
            ${pkgs.lib.getExe packages.hydra-evaluation-reconciler-postgres} \
            ${pkgs.lib.getExe packages.hydra-scheduler-postgres} \
            ${pkgs.lib.getExe packages.hydra-managed-warm-scaler-postgres} \
            ${pkgs.lib.getExe packages.hydra-scheduler-highs} \
            ${pkgs.lib.getExe packages.hydra-evaluator-worker} \
            ${pkgs.lib.getExe packages.hydra-lean-runtime.components.hydra-web-gateway} \
            ${pkgs.lib.getExe packages.hydra-managed-warm-worker-postgres-pod} \
            ${pkgs.lib.getExe packages.hydra-managed-warm-issuer-postgres} \
            ${
              if parallelJournal != null then
                "${packages.hydra-iets}/bin/iets"
              else if reverse == "late" then
                lateProducer
              else
                producer
            } \
            ${fakeKubectl} \
            "$TMPDIR/pg.conf" \
            "$TMPDIR/work"
        ''
    }
    ${lib.optionalString (oldStream || history == null) ''touch "$out"''}
  ''
