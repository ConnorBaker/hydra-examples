{ hydra, pkgs }:
let
  system = pkgs.stdenv.hostPlatform.system;
  packages = hydra.packages.${system};
  postgres = pkgs.postgresql_17;
  timeout = "${pkgs.coreutils}/bin/timeout";
  producer = pkgs.writeShellScript "eks-fleet-pg-producer" ''
    for arg in "$@"; do
      case "$arg" in
        */release.nix)
          printf '%s\n' '{"attrPath":["ci","job"],"drvPath":"/nix/store/11111111111111111111111111111111-fleet-smoke.drv","outputs":{"out":null}}'
          for ((i=0; i<600; i++)); do
            if [ -f "$arg.done" ]; then exit 0; fi
            ${pkgs.coreutils}/bin/sleep 0.1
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
  driver = pkgs.writeScript "eks-fleet-pg-driver.py" ''
    #!${pkgs.python3}/bin/python3
    """Verify the pinned Hydra cold-grouped PostgreSQL fleet with HiGHS over DNS and elected scaler."""

    import json
    import os
    from pathlib import Path
    import socket
    import subprocess
    import sys
    import time
    from urllib.request import Request, urlopen

    (
        psql,
        setup_bin,
        reconciler_bin,
        scheduler_bin,
        scaler_bin,
        highs_bin,
        evaluator_bin,
        gateway_bin,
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


    def svc(name):
        return {"service": name, "serviceFile": service_file}


    def run(cmd, *, env=None):
        return subprocess.run(cmd, check=True, text=True, capture_output=True, env=env).stdout


    def wait_for(pred, msg, seconds=30):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            val = pred()
            if val:
                return val
            time.sleep(0.1)
        raise RuntimeError(msg)


    # 1. Provision PostgreSQL evaluator journal and start evaluator listener.
    release = work / "release.nix"
    release.write_text("placeholder\n")
    eval_cfg_path = work / "evaluator.json"
    eval_cfg = {
        "postgresJournal": {"service": "journal", "serviceFile": service_file, "epoch": 0},
        "psql": psql,
        "iets": producer_bin,
        "profiles": [{"key": "fleet", "source": str(release)}],
    }
    eval_cfg_path.write_text(json.dumps(eval_cfg))
    env = dict(os.environ)
    env.pop("HYDRA_EVALUATOR_SQLITE", None)
    authority = run([evaluator_bin, "--provision-journal", str(eval_cfg_path)], env=env).strip()
    assert authority.startswith("hydra-journal-v1:"), authority

    eval_port = free_port()
    eval_cfg["prelaunchAuthority"] = authority
    eval_cfg_path.write_text(json.dumps(eval_cfg))

    # 2. Provision cold grouped PostgreSQL fleet with per-worker limits (worker-a, worker-b) and elected scaler.
    setup_path = work / "setup.json"
    setup_cfg = {
        "source": svc("source"),
        "ledger": svc("ledger"),
        "managed": svc("managed"),
        "host": "127.0.0.1",
        "port": eval_port,
        "project": "demo",
        "jobset": "fleet",
        "groupedManaged": True,
        "reserveWhileCold": True,
        "scalerElection": True,
        "evaluationResourceLimits": [{"name": "cpu", "maximum": 2}],
        "realizationResourceLimits": [
            {"name": "worker-a", "maximum": 1},
            {"name": "worker-b", "maximum": 1},
        ],
        "evaluationPlacement": {
            "worker": "eval",
            "operation": "3",
            "claimant": "4",
            "demand": [{"name": "cpu", "units": 1}],
        },
        "rule": {
            "authority": authority,
            "profile": "fleet",
            "name": ["ci", "job"],
            "output": "out",
            "originStore": "local",
            "storeDir": "/nix/store",
            "placements": [
                {
                    "id": "worker-a",
                    "worker": "worker-a",
                    "operation": "81",
                    "claimant": "19",
                    "profile": "builder",
                    "targetStore": "local",
                    "demand": [{"name": "worker-a", "units": 1}],
                },
                {
                    "id": "worker-b",
                    "worker": "worker-b",
                    "operation": "82",
                    "claimant": "20",
                    "profile": "builder",
                    "targetStore": "local",
                    "demand": [{"name": "worker-b", "units": 1}],
                },
            ],
        },
    }
    setup_path.write_text(json.dumps(setup_cfg))
    receipt = json.loads(run([setup_bin, str(setup_path)]))
    assert receipt["groupedManaged"] and receipt["reserveWhileCold"] and receipt["scalerElection"]
    receipt_path = work / "receipt.json"
    receipt_path.write_text(json.dumps(receipt))

    run([reconciler_bin, "--install-roster", str(receipt_path)])

    # 3. Start evaluator, HiGHS planner (resolved via DNS "localhost"), and web-gateway.
    highs_port = free_port()
    gw_port = free_port()
    gw_cfg = {
        "groupedManaged": True,
        "reserveWhileCold": True,
        "jobsets": [
            {
                "project": "demo",
                "name": "fleet",
                "source": str(release),
                "selections": [{"name": ["ci", "job"], "output": "out"}],
            }
        ],
        "remote": {
            "registry": {"backend": "postgres", "executable": psql, "postgres": svc("source")},
            "managedWarmQueue": receipt["managedWarmQueue"],
            "evaluator": {
                "authority": authority,
                "host": "127.0.0.1",
                "port": eval_port,
                "iets": producer_bin,
            },
            "profiles": [{"project": "demo", "jobset": "fleet", "profile": "fleet"}],
        },
    }
    gw_cfg_path = work / "gateway.json"
    gw_cfg_path.write_text(json.dumps(gw_cfg))

    procs = [
        subprocess.Popen([evaluator_bin, str(eval_cfg_path), f"127.0.0.1:{eval_port}"], env=env),
        subprocess.Popen([highs_bin, f"127.0.0.1:{highs_port}"]),
        subprocess.Popen([gateway_bin, str(gw_cfg_path), str(gw_port)]),
    ]
    try:
        # Verify /api/v1/ready and submit two concurrent triggers over HTTP.
        def gw_ready():
            try:
                with urlopen(f"http://127.0.0.1:{gw_port}/api/v1/ready", timeout=2) as r:
                    return r.status == 200 and json.load(r).get("ready") is True
            except Exception:
                return False

        wait_for(gw_ready, "web-gateway /api/v1/ready did not return 200")

        for tid in ("burst-1", "burst-2"):
            req = Request(
                f"http://127.0.0.1:{gw_port}/api/v1/jobsets/demo/fleet/trigger",
                data=json.dumps({"triggerId": tid, "force": True}).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urlopen(req, timeout=5) as resp:
                body = json.load(resp)
                assert resp.status == 202 and not body["replayed"], body

        # Reconcile both triggers so both evaluations transfer their realization placements.
        for tid in ("burst-1", "burst-2"):
            wait_for(
                lambda t=tid: run([reconciler_bin, str(receipt_path), t]).strip() == "transferred",
                f"reconciler did not transfer {tid}",
            )

        # Wait until HiGHS accepts TCP connections on localhost (DNS resolution!).
        def highs_open():
            try:
                with socket.create_connection(("localhost", highs_port), timeout=1):
                    return True
            except OSError:
                return False

        wait_for(highs_open, "HiGHS planner did not listen")

        # Run schedule-managed-warm-group --once with BOTH workers cold and HiGHS addressed by DNS "localhost"!
        sched_cfg = dict(receipt)
        sched_cfg.update(
            {
                "routes": [
                    {"claimant": "19", "host": "127.0.0.1", "port": free_port()},
                    {"claimant": "20", "host": "127.0.0.1", "port": free_port()},
                ],
                "admissionBatch": 2,
                "realizationBatch": 2,
                "remotePlanner": {"host": "localhost", "port": highs_port, "timeoutMs": 10000},
            }
        )
        sched_path = work / "schedule.json"
        sched_path.write_text(json.dumps(sched_cfg))
        run([scheduler_bin, "schedule-managed-warm-group", str(sched_path), "--once"])

        # Prepare two zero-replica Kubernetes Deployments (worker-a, worker-b) and run the elected PostgreSQL scaler!
        (work / "kubeconfig").write_text("apiVersion: v1\nkind: Config\n")
        k8s_dir = work / "k8s"
        k8s_dir.mkdir(exist_ok=True)
        q = receipt["managedWarmQueue"]
        dest = q["destination"]
        for name, claimant, uid in (("worker-a", "19", "uid-a"), ("worker-b", "20", "uid-b")):
            labels = {
                "hydra.io/worker": name,
                "hydra.io/claimant": claimant,
                "hydra.io/autoscale": "true",
            }
            dep = {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {
                    "name": name,
                    "namespace": "hydra-fleet",
                    "uid": uid,
                    "resourceVersion": "1",
                    "generation": 1,
                    "labels": dict(labels),
                    "annotations": {
                        "hydra.io/history": q["wireHistory"],
                        "hydra.io/scope": q["scope"],
                    },
                },
                "spec": {
                    "strategy": {"type": "Recreate"},
                    "replicas": 0,
                    "template": {"metadata": {"labels": dict(labels)}},
                },
                "status": {"observedGeneration": 1},
            }
            (k8s_dir / f"{name}.json").write_text(json.dumps(dep))

        scaler_cfg = {
            "postgres": svc("managed"),
            "history": dest["ledgerHistory"],
            "wireHistory": q["wireHistory"],
            "scope": q["scope"],
            "pool": dest["pool"],
            "resourceLimits": dest["resourceLimits"],
            "parallelism": 2,
            "intervalMs": 50,
            "graceMs": 500,
            "electionQuietMs": 200,
            "kubernetes": {
                "kubectl": str(fake_kubectl),
                "kubeconfig": str(work / "kubeconfig"),
                "namespace": "hydra-fleet",
            },
            "workers": [
                {"name": "worker-a", "uid": "uid-a", "claimant": "19", "baseline": False},
                {"name": "worker-b", "uid": "uid-b", "claimant": "20", "baseline": False},
            ],
        }
        scaler_path = work / "scaler.json"
        scaler_path.write_text(json.dumps(scaler_cfg))
        # Run elected scaler continuously until both zero-replica Deployments are scaled to 1!
        scaler_proc = subprocess.Popen([scaler_bin, str(scaler_path)])
        try:
            def both_woke():
                deps = [json.loads((k8s_dir / f"{n}.json").read_text()) for n in ("worker-a", "worker-b")]
                return all(d["spec"]["replicas"] == 1 for d in deps)

            wait_for(both_woke, "elected scaler did not wake both cold workers from zero", seconds=20)
        finally:
            scaler_proc.terminate()
            scaler_proc.wait(timeout=10)

        print("PostgreSQL cold-grouped fleet burst woke both worker-a and worker-b via HiGHS (DNS) and elected scaler!")
    finally:
        (work / "release.nix.done").write_text("done\n")
        for proc in procs:
            proc.terminate()
        for proc in procs:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
  '';
in
pkgs.runCommand "hydra-eks-fleet-postgres" { } ''
  export TMPDIR="$PWD/pg-fleet-tmp"
  mkdir -p "$TMPDIR/pgsock"
  export PGDATA="$TMPDIR/data" PGHOST="$TMPDIR/pgsock" PGPORT=55441 PGUSER=hydra_fleet PGDATABASE=postgres
  ${timeout} --kill-after=5s 30s ${postgres}/bin/initdb \
    --no-locale --encoding=UTF8 --auth=trust --username="$PGUSER"
  trap '${timeout} --kill-after=5s 15s ${postgres}/bin/pg_ctl -w -m immediate stop || true' EXIT
  printf "listen_addresses = '%s'\nunix_socket_directories = '%s'\nport = %s\n" \
    "" "$PGHOST" "$PGPORT" >> "$PGDATA/postgresql.conf"
  ${timeout} --kill-after=5s 20s ${postgres}/bin/pg_ctl -w -l "$TMPDIR/pg.log" start
  for db in source ledger managed journal; do
    ${postgres}/bin/createdb "$db"
    printf '[%s]\nhost=%s\nport=%s\nuser=%s\ndbname=%s\n' \
      "$db" "$PGHOST" "$PGPORT" "$PGUSER" "$db" >> "$TMPDIR/services.conf"
  done
  ${timeout} --kill-after=5s 120s ${driver} \
    ${postgres}/bin/psql \
    ${pkgs.lib.getExe packages.hydra-managed-warm-setup-postgres} \
    ${pkgs.lib.getExe packages.hydra-evaluation-reconciler-postgres} \
    ${pkgs.lib.getExe packages.hydra-scheduler-postgres} \
    ${pkgs.lib.getExe packages.hydra-managed-warm-scaler-postgres} \
    ${pkgs.lib.getExe packages.hydra-scheduler-highs} \
    ${pkgs.lib.getExe packages.hydra-evaluator-worker} \
    ${pkgs.lib.getExe packages.hydra-lean-runtime.components.hydra-web-gateway} \
    ${producer} \
    ${fakeKubectl} \
    "$TMPDIR/services.conf" \
    "$TMPDIR/work"
  touch "$out"
''
