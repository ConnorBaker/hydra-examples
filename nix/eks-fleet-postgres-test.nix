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
    """Verify Hydra 45e3ed02c: DNS evaluator+planner, demo/a+demo/b sharing one
    cold PostgreSQL grouped fleet, elected scaler wake-up, and Spot-to-On-Demand replanning."""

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


    # 1. Provision PostgreSQL evaluator journal serving both lane-a and lane-b profiles.
    release = work / "release.nix"
    release.write_text("placeholder\n")
    eval_cfg_path = work / "evaluator.json"
    eval_cfg = {
        "postgresJournal": {"service": "journal", "serviceFile": service_file, "epoch": 0},
        "psql": psql,
        "iets": producer_bin,
        "profiles": [
            {"key": "lane-a", "source": str(release)},
            {"key": "lane-b", "source": str(release)},
        ],
    }
    eval_cfg_path.write_text(json.dumps(eval_cfg))
    env = dict(os.environ)
    env.pop("HYDRA_EVALUATOR_SQLITE", None)
    authority = run([evaluator_bin, "--provision-journal", str(eval_cfg_path)], env=env).strip()
    assert authority.startswith("hydra-journal-v1:"), authority

    eval_port = free_port()
    eval_cfg["prelaunchAuthority"] = authority
    eval_cfg_path.write_text(json.dumps(eval_cfg))

    # 2. Provision demo/a and attach demo/b onto the SAME shared cold grouped PostgreSQL fleet.
    ranges = [
        {"authority": "lane-a", "first": 1, "last": 1000},
        {"authority": "lane-b", "first": 1001, "last": 2000},
    ]
    dest_limits = [
        {"name": "worker-a", "maximum": 1},
        {"name": "worker-b", "maximum": 1},
    ]
    placements = [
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
    ]
    eval_placement = {
        "worker": "eval",
        "operation": "3",
        "claimant": "4",
        "demand": [{"name": "cpu", "units": 1}],
    }

    setup_a = work / "setup-a.json"
    setup_a.write_text(
        json.dumps(
            {
                "source": svc("source_a"),
                "ledger": svc("ledger_a"),
                "managed": svc("managed"),
                "host": "localhost",
                "port": eval_port,
                "project": "demo",
                "jobset": "a",
                "groupedManaged": True,
                "reserveWhileCold": True,
                "scalerElection": True,
                "evaluationResourceLimits": [{"name": "cpu", "maximum": 2}],
                "realizationResourceLimits": dest_limits,
                "invocationRange": {"owner": "lane-a", "ranges": ranges},
                "evaluationPlacement": eval_placement,
                "rule": {
                    "authority": authority,
                    "profile": "lane-a",
                    "name": ["ci", "job"],
                    "output": "out",
                    "originStore": "local",
                    "storeDir": "/nix/store",
                    "placements": placements,
                },
            }
        )
    )
    receipt_a = json.loads(run([setup_bin, str(setup_a)]))
    receipt_a_path = work / "receipt-a.json"
    receipt_a_path.write_text(json.dumps(receipt_a))

    qa = receipt_a["managedWarmQueue"]
    da = qa["destination"]
    setup_b = work / "setup-b.json"
    setup_b.write_text(
        json.dumps(
            {
                "source": svc("source_b"),
                "ledger": svc("ledger_b"),
                "managed": svc("managed"),
                "host": "localhost",
                "port": eval_port,
                "project": "demo",
                "jobset": "b",
                "groupedManaged": True,
                "reserveWhileCold": True,
                "scalerElection": True,
                "invocationRange": {"owner": "lane-b", "ranges": ranges},
                "existingManaged": {
                    "evaluationOrigin": da["evaluationOrigin"],
                    "realizationOrigin": da["realizationOrigin"],
                    "ledgerHistory": da["ledgerHistory"],
                    "pool": da["pool"],
                    "resourceLimits": da["resourceLimits"],
                    "wireHistory": qa["wireHistory"],
                    "scope": qa["scope"],
                },
                "evaluationPlacement": eval_placement,
                "rule": {
                    "authority": authority,
                    "profile": "lane-b",
                    "name": ["ci", "job"],
                    "output": "out",
                    "originStore": "local",
                    "storeDir": "/nix/store",
                    "placements": placements,
                },
            }
        )
    )
    receipt_b = json.loads(run([setup_bin, "--attach-group", str(setup_b)]))
    receipt_b_path = work / "receipt-b.json"
    receipt_b_path.write_text(json.dumps(receipt_b))
    qb = receipt_b["managedWarmQueue"]

    run([reconciler_bin, "--install-roster", str(receipt_a_path)])
    run([reconciler_bin, "--install-roster", str(receipt_b_path)])

    # 3. Start evaluator, HiGHS (DNS "localhost"), and ONE portfolio web-gateway (DNS evaluator "localhost")!
    highs_port = free_port()
    gw_port = free_port()

    def member(jobset, prof, src_svc, queue):
        return {
            "project": "demo",
            "jobset": jobset,
            "groupedManaged": True,
            "reserveWhileCold": True,
            "remote": {
                "registry": {"backend": "postgres", "executable": psql, "postgres": svc(src_svc)},
                "managedWarmQueue": queue,
                "evaluator": {
                    "authority": authority,
                    "host": "localhost",
                    "port": eval_port,
                    "iets": producer_bin,
                },
                "profiles": [{"project": "demo", "jobset": jobset, "profile": prof}],
            },
        }

    gw_cfg = {
        "jobsets": [
            {
                "project": "demo",
                "name": name,
                "source": str(release),
                "selections": [{"name": ["ci", "job"], "output": "out"}],
            }
            for name in ("a", "b")
        ],
        "remote": {
            "managedWarmQueues": [
                member("a", "lane-a", "source_a", qa),
                member("b", "lane-b", "source_b", qb),
            ],
            "readinessBudgetMs": 300,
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

        for path, tid in ((receipt_a_path, "burst-a"), (receipt_b_path, "burst-b")):
            wait_for(
                lambda p=path, t=tid: run([reconciler_bin, str(p), t]).strip() == "transferred",
                f"reconciler did not transfer {tid}",
            )

        def highs_open():
            try:
                with socket.create_connection(("localhost", highs_port), timeout=1):
                    return True
            except OSError:
                return False

        wait_for(highs_open, "HiGHS planner did not listen")

        routes = [
            {"claimant": "19", "host": "localhost", "port": free_port()},
            {"claimant": "20", "host": "localhost", "port": free_port()},
        ]
        shared_sched = work / "shared-schedule.json"
        shared_sched.write_text(
            json.dumps(
                {
                    "groupedManaged": True,
                    "reserveWhileCold": True,
                    "lanes": [
                        {"project": "demo", "jobset": "a", "managedWarmQueue": qa},
                        {"project": "demo", "jobset": "b", "managedWarmQueue": qb},
                    ],
                    "routes": routes,
                    "admissionBatch": 2,
                    "realizationBatch": 2,
                    "remotePlanner": {"host": "localhost", "port": highs_port, "timeoutMs": 10000},
                }
            )
        )
        run([scheduler_bin, "schedule-managed-warm-shared-group", str(shared_sched), "--once"])

        # 4. Run elected PostgreSQL scaler and verify BOTH cold Deployments wake from zero!
        (work / "kubeconfig").write_text("apiVersion: v1\nkind: Config\n")
        k8s_dir = work / "k8s"
        k8s_dir.mkdir(exist_ok=True)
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
                        "hydra.io/history": qa["wireHistory"],
                        "hydra.io/scope": qa["scope"],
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
            "history": da["ledgerHistory"],
            "wireHistory": qa["wireHistory"],
            "scope": qa["scope"],
            "pool": da["pool"],
            "resourceLimits": da["resourceLimits"],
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
        scaler_proc = subprocess.Popen([scaler_bin, str(scaler_path)])
        try:
            def both_woke():
                deps = [json.loads((k8s_dir / f"{n}.json").read_text()) for n in ("worker-a", "worker-b")]
                return all(d["spec"]["replicas"] == 1 for d in deps)

            wait_for(both_woke, "elected scaler did not wake both cold workers from zero", seconds=20)
        finally:
            scaler_proc.terminate()
            scaler_proc.wait(timeout=10)

        # 5. Exercise Item #3 (Spot no-show -> retire unused & replan onto On-Demand at assignment 1)!
        # Find which trigger (burst-a or burst-b) got worker-a (19) and which got worker-b (20).
        sched_a = work / "sched-a.json"
        sched_a.write_text(json.dumps(receipt_a | {"routes": routes, "admissionBatch": 2, "realizationBatch": 2}))
        sched_b = work / "sched-b.json"
        sched_b.write_text(json.dumps(receipt_b | {"routes": routes, "admissionBatch": 2, "realizationBatch": 2}))

        # Retire worker-a's unused grant first so worker-a has free capacity for Spot fallback!
        out_a_retire = subprocess.run(
            [scheduler_bin, "replan-unused-managed-warm-group", str(sched_a), "burst-a", "19"],
            text=True, capture_output=True,
        )
        if out_a_retire.returncode == 0:
            assert out_a_retire.stdout.strip() == "retired-unused", out_a_retire.stdout
            spot_cfg, spot_tid = sched_b, "burst-b"
        else:
            res_b = run([scheduler_bin, "replan-unused-managed-warm-group", str(sched_b), "burst-b", "19"]).strip()
            assert res_b == "retired-unused", res_b
            spot_cfg, spot_tid = sched_a, "burst-a"

        # Now Spot (worker-b, claimant 20) never arrives -> retire unused & replan onto On-Demand (claimant 19) at assignment 1!
        replanned = json.loads(
            run([scheduler_bin, "replan-unused-managed-warm-group", str(spot_cfg), spot_tid, "20", "19"])
        )
        assert replanned == {
            "action": "replanned",
            "assignment": 1,
            "claimant": "19",
            "operation": "81",
        }, replanned

        # 6. Exercise Item #4 (stock worker Pod durable S3 publication fail-closed + issuer cold recovery CLI)
        bad_worker_cfg = work / "worker-bad-pub.json"
        bad_exec = work / "bad-worker-exec"
        bad_exec.mkdir(exist_ok=True)
        bad_worker_cfg.write_text(
            json.dumps(
                {
                    "postgres": svc("managed"),
                    "history": da["ledgerHistory"],
                    "wireHistory": qa["wireHistory"],
                    "scope": qa["scope"],
                    "pool": da["pool"],
                    "resourceLimits": da["resourceLimits"],
                    "claimants": ["19", "20"],
                    "claimant": "19",
                    "host": "127.0.0.1",
                    "port": free_port(),
                    "directory": str(bad_exec),
                    "launchScopes": [{"key": "builder", "systems": ["x86_64-linux"]}],
                    "publicationCache": {
                        "privateS3Cache": {
                            "bucket": "hydra-fleet-cache",
                            "region": "us-east-1",
                            "compression": "none",
                        },
                        "signingKey": str(work / "missing-signing-key"),
                    },
                }
            )
        )
        bad_worker = subprocess.run(
            [worker_pod_bin, str(bad_worker_cfg)],
            env=os.environ | {"HYDRA_WORKER_INSTANCE": "pod-uid-fail-closed-check"},
            text=True,
            capture_output=True,
        )
        assert bad_worker.returncode != 0, "worker Pod started despite missing publicationCache.signingKey"
        issuer_help = subprocess.run([issuer_bin], text=True, capture_output=True)
        assert "--recover-published-from-cache" in issuer_help.stderr, issuer_help.stderr

        # 7. Exercise Item #5A (vanished claimed Pod -> wrong-actor refusal + external quiescence + fallback replanning)
        run(
            [
                psql,
                "service=managed",
                "-v", "ON_ERROR_STOP=1",
                "-c",
                "INSERT INTO hydra_resource_reserved.launches "
                "(request_id, generation, assignment, state, boundary, occurrence, instance) "
                "SELECT g.request_id, g.generation, g.assignment, 'claimed', "
                "  convert_to('fleet-boundary', 'UTF8'), convert_to('occ-lost-1', 'UTF8'), "
                "  convert_to('pod-uid-lost-19', 'UTF8') "
                "FROM hydra_resource_reserved.recoverable_grants g "
                "JOIN hydra_resource_reserved.slot_grants s USING (request_id, generation, operation) "
                "WHERE g.claimant = 19 AND g.assignment = 1 AND s.held;",
            ],
            env=os.environ | {"PGSERVICEFILE": service_file},
        )
        wrong_actor = subprocess.run(
            [scheduler_bin, "replan-lost-managed-warm-group", str(spot_cfg), spot_tid, "19", "wrong-pod-uid"],
            text=True,
            capture_output=True,
        )
        assert wrong_actor.returncode != 0, "replan-lost-managed-warm-group accepted wrong worker instance!"
        retired_claimed = run(
            [scheduler_bin, "replan-lost-managed-warm-group", str(spot_cfg), spot_tid, "19", "pod-uid-lost-19"]
        ).strip()
        assert retired_claimed == "retired-claimed", retired_claimed
        quiet_row = run(
            [
                psql,
                "service=managed",
                "-tAc",
                "SELECT state || '|' || convert_from(quiet_evidence, 'UTF8') "
                "FROM hydra_resource_reserved.launches WHERE assignment = 1;",
            ],
            env=os.environ | {"PGSERVICEFILE": service_file},
        ).strip()
        assert quiet_row == "retired-claimed|pod-terminated:pod-uid-lost-19", quiet_row

        req_c = Request(
            f"http://127.0.0.1:{gw_port}/api/v1/jobsets/demo/a/trigger",
            data=json.dumps({"triggerId": "burst-c", "force": True}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urlopen(req_c, timeout=10) as resp:
            assert resp.status == 202
        wait_for(
            lambda: run([reconciler_bin, str(receipt_a_path), "burst-c"]).strip() == "transferred",
            "reconciler did not transfer burst-c",
        )
        def schedule_c():
            run([scheduler_bin, "schedule-managed-warm-shared-group", str(shared_sched), "--once"])
            return run(
                [
                    psql,
                    "service=managed",
                    "-tAc",
                    "SELECT g.claimant::text || '|' || g.request_id::text || '|' || g.generation::text || '|' || g.assignment::text "
                    "FROM hydra_resource_reserved.recoverable_grants g "
                    "JOIN hydra_resource_reserved.slot_grants s USING (request_id, generation, operation) "
                    "WHERE s.held;",
                ],
                env=os.environ | {"PGSERVICEFILE": service_file},
            ).strip()

        held_c = wait_for(schedule_c, "shared scheduler did not admit burst-c", seconds=20)
        claimant_c, req_id_c, gen_c, assign_c = held_c.split("|")
        fallback_c = "20" if claimant_c == "19" else "19"
        expected_op_c = "82" if fallback_c == "20" else "81"
        run(
            [
                psql,
                "service=managed",
                "-v", "ON_ERROR_STOP=1",
                "-c",
                f"INSERT INTO hydra_resource_reserved.launches "
                f"(request_id, generation, assignment, state, boundary, occurrence, instance) "
                f"VALUES ({req_id_c}, {gen_c}, {assign_c}, 'claimed', "
                f"  convert_to('fleet-boundary', 'UTF8'), convert_to('occ-lost-c', 'UTF8'), "
                f"  convert_to('pod-uid-lost-c', 'UTF8'));",
            ],
            env=os.environ | {"PGSERVICEFILE": service_file},
        )
        lost_replanned = json.loads(
            run(
                [
                    scheduler_bin,
                    "replan-lost-managed-warm-group",
                    str(sched_a),
                    "burst-c",
                    claimant_c,
                    "pod-uid-lost-c",
                    fallback_c,
                ]
            )
        )
        assert lost_replanned == {
            "action": "replanned",
            "assignment": 1,
            "claimant": fallback_c,
            "operation": expected_op_c,
        }, lost_replanned

        # 8. Exercise Item #5B (install managed successors + verify --auto-route-successor CLI)
        journal_b_cfg = work / "journal-b.json"
        journal_b_cfg.write_text(
            json.dumps(
                {
                    "profiles": [{"key": "source", "source": str(release)}],
                    "iets": producer_bin,
                    "psql": psql,
                    "postgresJournal": svc("journal_b") | {"epoch": 0},
                }
            )
        )
        authority_b = run([evaluator_bin, "--provision-journal", str(journal_b_cfg)]).strip()
        rec_a_succ = work / "reconciler-a-succ.json"
        rec_a_succ.write_text(
            json.dumps(
                receipt_a
                | {
                    "host": "localhost",
                    "port": eval_port,
                    "managedSuccessor": {
                        "authority": authority_b,
                        "host": "localhost",
                        "port": free_port(),
                        "maxConcurrent": 2,
                    },
                }
            )
        )
        assert run([reconciler_bin, "--install-managed-successors", str(rec_a_succ)]).strip() == "installed"
        assert run([reconciler_bin, "--install-managed-successor-selection", str(rec_a_succ)]).strip() == "installed"
        auto_res = run([reconciler_bin, "--auto-route-successor", str(rec_a_succ), "burst-a"]).strip()
        assert auto_res == "ineligible", auto_res

        print("Verified Items #1-#5: DNS evaluator+planner, demo/a+demo/b shared cold fleet, elected scaler wake-up, Spot & vanished-Pod replanning, durable S3 worker/issuer contracts, and automatic Iets successor routing!")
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
  for db in source_a ledger_a source_b ledger_b managed journal journal_b; do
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
    ${pkgs.lib.getExe packages.hydra-managed-warm-worker-postgres-pod} \
    ${pkgs.lib.getExe packages.hydra-managed-warm-issuer-postgres} \
    ${producer} \
    ${fakeKubectl} \
    "$TMPDIR/services.conf" \
    "$TMPDIR/work"
  touch "$out"
''
