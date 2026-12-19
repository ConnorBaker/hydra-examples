{ hydra, pkgs }:
let
  inherit (pkgs) lib;
  system = pkgs.stdenv.hostPlatform.system;
  packages = hydra.packages.${system};
  fleet = import ./config.nix { inherit lib; };
  postgres = pkgs.postgresql;
  timeout = "${pkgs.coreutils}/bin/timeout";

  producer = pkgs.writeShellScript "eks-fleet-pg-producer" ''
    for arg in "$@"; do
      case "$arg" in
        */a.nix|*/b.nix)
          printf '%s\n' '{"attrPath":["ci","prefix"],"drvPath":"/nix/store/00000000000000000000000000000000-fleet-prefix.drv","outputs":{"out":null}}'
          for ((i=0; i<600; i++)); do
            if [ -f "$arg.release" ]; then
              printf '%s\n' '{"attrPath":["ci","job"],"drvPath":"/nix/store/11111111111111111111111111111111-fleet-smoke.drv","outputs":{"out":null}}'
              break
            fi
            ${pkgs.coreutils}/bin/sleep 0.05
          done
          for ((i=0; i<600; i++)); do
            if [ -f "$arg.done" ]; then exit 0; fi
            ${pkgs.coreutils}/bin/sleep 0.05
          done
          ;;
      esac
    done
    exit 1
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
        path.write_text(json.dumps(dep))
    print(json.dumps(dep))
  '';

  specialPassword = "p\\w'test!123";
  samplePgConf = pkgs.writeText "fleet-test-pg-service.conf" (
    fleet.pgServiceConf {
      writer = "127.0.0.1";
      port = 55441;
      password = specialPassword;
      sslmode = "disable";
      caPath = null;
    }
  );

  # Helper that evaluates examples/eks-fleet/config.nix directly inside the sandbox
  # so every JSON config exercised by the test comes straight from config.nix!
  evalConfig = pkgs.writeShellScript "eval-fleet-config" ''
    exec ${pkgs.nix}/bin/nix-instantiate --eval --strict --json \
      --arg lib 'import ${pkgs.path}/lib' \
      --expr "let cfg = import ${./config.nix} { lib = import ${pkgs.path}/lib; }; args = builtins.fromJSON (builtins.readFile $2); in cfg.$1 args"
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


    # 1. Provision BOTH PostgreSQL evaluator journals (journal_a, journal_b) via config.nix!
    sources = {}
    for lane in ("a", "b"):
        src = work / f"{lane}.nix"
        src.write_text(f"placeholder-{lane}\n")
        (work / f"{lane}.nix.release").write_text("go\n")
        sources[lane] = {"source": str(src)}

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
    assert authorities[0] != authorities[1]

    # 2. Provision demo/a and --attach-group demo/b using config.nix's setupAConfig + setupBConfig!
    setup_a = work / "setup-a.json"
    setup_a.write_text(json.dumps(nix_cfg("setupAConfig", {
        "authorityA": authorities[0], "evalHostA": "localhost",
        "serviceFile": service_file, "port": eval_ports[0],
    })))
    receipt_a = json.loads(run([setup_bin, str(setup_a)]))
    receipt_a_path = work / "receipt-a.json"
    receipt_a_path.write_text(json.dumps(receipt_a | {"trustDirectSuccess": True}))

    setup_b = work / "setup-b.json"
    setup_b.write_text(json.dumps(nix_cfg("setupBConfig", {
        "authorityB": authorities[1], "receiptA": receipt_a, "evalHostB": "localhost",
        "serviceFile": service_file, "port": eval_ports[1],
    })))
    receipt_b = json.loads(run([setup_bin, "--attach-group", str(setup_b)]))
    receipt_b_path = work / "receipt-b.json"
    receipt_b_path.write_text(json.dumps(receipt_b | {"trustDirectSuccess": True}))

    qa = receipt_a["managedWarmQueue"]
    highs_port = free_port()
    gw_port = free_port()
    configs = nix_cfg("fleetConfigs", {
        "receiptA": receipt_a, "receiptB": receipt_b, "sources": sources,
        "evalHosts": ["localhost", "localhost"], "evalPorts": eval_ports,
        "workerHosts": ["localhost", "localhost"], "workerPorts": [free_port(), free_port()],
        "plannerHost": "localhost", "plannerPort": highs_port,
        "serviceFile": service_file, "psql": psql, "iets": producer_bin, "readinessBudgetMs": 500,
    })
    cfg_files = {}
    for name, val in configs.items():
        p = work / name
        p.write_text(json.dumps(val))
        cfg_files[name] = p

    for lane in ("a", "b"):
        full = configs[f"reconcile-{lane}.json"]
        sp = work / f"succ-{lane}.json"
        sp.write_text(json.dumps({k: v for k, v in full.items() if k != "managedSuccessorPolling"}))
        run([reconciler_bin, "--install-managed-successors", str(sp)])
        run([reconciler_bin, "--install-managed-successor-selection", str(sp)])
        run([reconciler_bin, "--install-roster", str(cfg_files[f"reconcile-{lane}.json"])])

    # 3. Start BOTH PostgreSQL evaluators (--serve-postgres), HiGHS, and portfolio web-gateway!
    eval_a_proc = subprocess.Popen([evaluator_bin, "--serve-postgres", str(eval_cfg_paths[0]), f"127.0.0.1:{eval_ports[0]}"], env=env)
    eval_b_proc = subprocess.Popen([evaluator_bin, "--serve-postgres", str(eval_cfg_paths[1]), f"127.0.0.1:{eval_ports[1]}"], env=env)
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

        for lane, tid, expected_id in (("a", "burst-a", 1), ("b", "burst-b", 1001)):
            req = Request(
                f"http://127.0.0.1:{gw_port}/api/v1/jobsets/demo/{lane}/trigger",
                data=json.dumps({"triggerId": tid, "force": True}).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urlopen(req, timeout=5) as resp:
                body = json.load(resp)
                assert resp.status == 202 and body["runId"] == expected_id, body

        def wait_transferred(lane, tid):
            def step():
                run([reconciler_bin, "--visit-roster", str(cfg_files[f"reconcile-{lane}.json"])])
                return run([reconciler_bin, str(work / f"receipt-{lane}.json"), tid]).strip() == "transferred"
            wait_for(step, f"reconciler did not transfer {tid}")

        wait_transferred("a", "burst-a")
        wait_transferred("b", "burst-b")

        def highs_open():
            try:
                with socket.create_connection(("localhost", highs_port), timeout=1):
                    return True
            except OSError:
                return False

        wait_for(highs_open, "HiGHS planner did not listen")
        run([scheduler_bin, "schedule-managed-warm-shared-group", str(cfg_files["shared-schedule.json"]), "--once"])

        # 4. Elected PostgreSQL scaler (from config.nix's scalerConfig) wakes BOTH cold Deployments!
        (work / "kubeconfig").write_text("apiVersion: v1\nkind: Config\n")
        k8s_dir = work / "k8s"
        k8s_dir.mkdir(exist_ok=True)
        for name, claimant, uid in (("worker-a", "19", "uid-a"), ("worker-b", "20", "uid-b")):
            labels = {"hydra.io/worker": name, "hydra.io/claimant": claimant, "hydra.io/autoscale": "true"}
            (k8s_dir / f"{name}.json").write_text(json.dumps({
                "apiVersion": "apps/v1", "kind": "Deployment",
                "metadata": {
                    "name": name, "namespace": "hydra-fleet", "uid": uid, "resourceVersion": "1",
                    "generation": 1, "labels": dict(labels),
                    "annotations": {"hydra.io/history": qa["wireHistory"], "hydra.io/scope": qa["scope"]},
                },
                "spec": {"strategy": {"type": "Recreate"}, "replicas": 0, "template": {"metadata": {"labels": dict(labels)}}},
                "status": {"observedGeneration": 1},
            }))

        scaler_path = work / "scaler.json"
        scaler_path.write_text(json.dumps(nix_cfg("scalerConfig", {
            "receiptA": receipt_a, "deploymentUids": ["uid-a", "uid-b"], "warmWorkers": [],
            "serviceFile": service_file, "kubectl": str(fake_kubectl), "kubeconfig": str(work / "kubeconfig"),
            "intervalMs": 50, "graceMs": 500, "electionQuietMs": 200,
        })))
        scaler_proc = subprocess.Popen([scaler_bin, str(scaler_path)])
        try:
            wait_for(
                lambda: all(json.loads((k8s_dir / f"{n}.json").read_text())["spec"]["replicas"] == 1 for n in ("worker-a", "worker-b")),
                "elected scaler did not wake both cold workers from zero",
                seconds=20,
            )
        finally:
            scaler_proc.terminate()
            scaler_proc.wait(timeout=10)

        # 5. Spot no-show -> retire unused & replan onto On-Demand at assignment 1!
        sched_a, sched_b = cfg_files["lane-a-schedule.json"], cfg_files["lane-b-schedule.json"]
        out_a_retire = subprocess.run([scheduler_bin, "replan-unused-managed-warm-group", str(sched_a), "burst-a", "19"], text=True, capture_output=True)
        if out_a_retire.returncode == 0:
            assert out_a_retire.stdout.strip() == "retired-unused", out_a_retire.stdout
            spot_cfg, spot_tid = sched_b, "burst-b"
        else:
            assert run([scheduler_bin, "replan-unused-managed-warm-group", str(sched_b), "burst-b", "19"]).strip() == "retired-unused"
            spot_cfg, spot_tid = sched_a, "burst-a"

        replanned = json.loads(run([scheduler_bin, "replan-unused-managed-warm-group", str(spot_cfg), spot_tid, "20", "19"]))
        assert replanned == {"action": "replanned", "assignment": 1, "claimant": "19", "operation": "81"}, replanned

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
        assert subprocess.run([scheduler_bin, "replan-lost-managed-warm-group", str(spot_cfg), spot_tid, "19", "wrong-pod-uid"], text=True, capture_output=True).returncode != 0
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

        # 8. REAL killed-eval-a -> eval-b automatic in-flight takeover via auto-select-group!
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
        eval_a_proc.kill()
        eval_a_proc.wait(timeout=5)

        (work / "a.nix.release").write_text("go\n")
        (work / "a.nix.done").write_text("done\n")

        def auto_takeover_transferred():
            res = subprocess.run([reconciler_bin, "--visit-roster", str(cfg_files["reconcile-a.json"])], text=True, capture_output=True)
            succ = run([psql, "service=ledger_a", "-tAc", "SELECT count(*) FROM hydra_resource_reserved.report_successors;"], env=os.environ | {"PGSERVICEFILE": service_file}).strip()
            return int(succ) >= 1 and "transferred" in res.stdout

        wait_for(auto_takeover_transferred, "auto-select-group did not take over killed eval-a onto eval-b", seconds=30)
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

        print("Verified examples/eks-fleet/config.nix outputs end-to-end against Hydra and PostgreSQL 18!")
    finally:
        for lane in ("a", "b"):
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
pkgs.runCommand "hydra-eks-fleet-postgres"
  {
    nativeBuildInputs = [ pkgs.nix ];
  }
  ''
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
    export PGDATA="$TMPDIR/data" PGHOST="$TMPDIR/pgsock" PGPORT=55441 PGUSER=hydra_control PGDATABASE=postgres
    ${timeout} --kill-after=5s 30s ${postgres}/bin/initdb \
      --no-locale --encoding=UTF8 --auth-local=trust --auth-host=scram-sha-256 --username="$PGUSER"
    trap '${timeout} --kill-after=5s 15s ${postgres}/bin/pg_ctl -w -m immediate stop || true' EXIT
    printf "listen_addresses = '127.0.0.1'\nunix_socket_directories = '%s'\nport = %s\n" \
      "$PGHOST" "$PGPORT" >> "$PGDATA/postgresql.conf"
    ${timeout} --kill-after=5s 20s ${postgres}/bin/pg_ctl -w -l "$TMPDIR/pg.log" start
    for db in source_a ledger_a source_b ledger_b managed journal_a journal_b; do
      ${postgres}/bin/createdb "$db"
    done
    ${postgres}/bin/psql -v ON_ERROR_STOP=1 -v pw=${lib.escapeShellArg specialPassword} \
      <<< "ALTER ROLE hydra_control WITH PASSWORD :'pw';"
    PGSERVICEFILE=${samplePgConf} ${postgres}/bin/psql "service=managed" -tAc "SELECT 'scram-ok';" | grep -qx scram-ok

    ${timeout} --kill-after=5s 120s ${driver} \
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
      ${producer} \
      ${fakeKubectl} \
      ${samplePgConf} \
      "$TMPDIR/work"
    touch "$out"
  ''
