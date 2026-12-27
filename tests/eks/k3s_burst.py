"""Two-worker claim race and loss; the paired drill also covers evaluator rescue and join."""

from datetime import timedelta
import json
import re
import shlex

from rescue import compare_reports, initial_reports, rescue_count_sql, settled_fleet
from runner import DemoRun

import claim_race
from k3s_cluster import Cluster, PINNED_UIDS, RECEIPTS
from k3s_services import FixedFleet
from retirement import evaluator_victim, retire_evaluator
from service_budget import check_clients


def worker_state(cluster: Cluster):
    deps = json.loads(cluster.kube1.succeed(f"{cluster.k} get deployments -l hydra.io/autoscale=true -o json"))
    return {d["metadata"]["name"]: (d["metadata"]["uid"], d["spec"]["replicas"]) for d in deps["items"]}


def observe(cluster: Cluster, run):
    try:
        return run.wait(300)
    except Exception:
        print(cluster.kube1.execute(
            f"{cluster.k} get pods -o wide; "
            f"{cluster.k} logs -l hydra.io/autoscale=true --tail=60; "
            f"{cluster.k} logs -l app.kubernetes.io/name=coordinator --all-containers --tail=40"
        )[1])
        raise


def evaluator_id(cluster: Cluster, lane):
    cid = cluster.kube1.succeed(
        f"{cluster.k} get pods -l app.kubernetes.io/name=eval-{lane} -o json | "
        "jq -er '[.items[] | select(.metadata.deletionTimestamp == null) | "
        ".status.containerStatuses[] | select(.name == \"evaluator\" and .ready) | .containerID] | "
        "select(length == 1) | .[0] | ltrimstr(\"containerd://\")'"
    ).strip()
    assert re.fullmatch(r"[0-9a-f]{64}", cid), cid
    return cid


def evaluator_deployment(cluster: Cluster, replicas: int):
    dep = json.loads(cluster.kube1.succeed(f"{cluster.k} get deployment eval-a -o json"))
    assert not dep["metadata"].get("deletionTimestamp") and dep["spec"]["replicas"] == replicas
    uid = dep["metadata"]["uid"]
    generation = dep["metadata"]["generation"]
    assert uid and type(generation) is int and generation > 0
    return uid, generation


def run(fleet: FixedFleet):
    cluster = fleet.cluster
    infra, kube1, k = cluster.infra, cluster.kube1, cluster.k
    uids, recoveries = fleet.uids, fleet.recoveries
    uid_a, uid_b = uids["worker-a"], uids["worker-b"]
    with cluster.subtest("Trigger concurrent demo/a + demo/b burst from 0 replicas across both workers"):
        kube1.succeed("k3s kubectl cordon kube4")
        burst = [DemoRun(cluster.gateway, lane, f"k3s-burst-{lane}") for lane in ("a", "b")]

        # Wait for scaler (real RBAC) to wake BOTH worker-a (kube3) and worker-b (kube4) from 0 -> 1.
        try:
            claim_race.wait_for_activation(cluster, uids)
            with cluster.subtest("Make a no-show decision, observe the late Pod build before retirement"):
                kube1.wait_until_succeeds(f"{k} get pod -l hydra.io/worker=worker-b -o name | grep -q .", timeout=timedelta(seconds=60))
                kube1.wait_until_succeeds(f"{k} get pod -l hydra.io/worker=worker-a -o wide | grep kube3", timeout=timedelta(seconds=60))
                witnessed, late, fenced, live, original_job = claim_race.stale_unused_decision(cluster, burst)
            kube1.wait_until_succeeds(
                f"test \"$({k} get pod -l hydra.io/worker=worker-a -o jsonpath='{{.items[0].spec.nodeName}}')\" = kube3 && "
                f"test \"$({k} get pod -l hydra.io/worker=worker-b -o jsonpath='{{.items[0].spec.nodeName}}')\" = kube4",
                timeout=timedelta(seconds=120),
            )
        except Exception:
            diag = kube1.execute(
                f"{k} get deploy,pods -o wide; "
                f"echo '=== SCALER ==='; {k} logs -l app.kubernetes.io/name=scaler --tail=50; "
                f"echo '=== WORKERS ==='; {k} logs -l hydra.io/autoscale=true --tail=20; "
                f"echo '=== COORD ==='; {k} logs -l app.kubernetes.io/name=coordinator --all-containers --tail=50; "
                f"echo '=== EVAL ==='; {k} logs -l app.kubernetes.io/name=eval-a --tail=30; {k} logs -l app.kubernetes.io/name=eval-b --tail=30"
            )[1]
            raise AssertionError(f"Activation or late-claim check failed:\n{diag}")

        # Reinstall preflight must not reset replicas, rewrite rosters or
        # replace workers while reservations are outstanding.
        active = {"worker-a": (uid_a, 1), "worker-b": (uid_b, 1)}
        assert worker_state(cluster) == active
        kube1.succeed(
            f"{k} create secret generic hydra-postgres-bootstrap "
            f"--from-file=pg_service.conf=/tmp/hydra-postgres-bootstrap.conf --from-file=ca.pem={cluster.tls_ca}"
        )
        status, msg = kube1.execute("install-probe stage 2>&1")
        assert status and "Roster-only staging requires" in msg, (status, msg)
        kube1.succeed("install-probe repeat")
        assert json.loads(kube1.succeed(f"cat {PINNED_UIDS}")) == {"worker-a": uid_a, "worker-b": uid_b}
        refusal = kube1.fail("install-probe change-worker 2>&1")
        assert "before changing its template" in refusal, refusal
        kube1.succeed(f"{k} delete secret hydra-postgres-bootstrap")
        kube1.succeed(f"cmp /tmp/boot.json {RECEIPTS}")
        assert worker_state(cluster) == active

        with cluster.subtest("Terminate the exact fenced Pod while its original build is still running"):
            claim_race.interrupt_before_join(cluster, fenced, live, original_job)

        # Both requests must publish, but only the peer may use its first grant.
        [peer] = [r for r in burst if r is not late]
        observe(cluster, peer)
        with cluster.subtest("Recover the original request only after the late Pod demonstrably terminates"):
            claim_race.recover_fenced_worker(cluster, witnessed, late, fenced, live, peer)
        observe(cluster, late)
        out_a, out_b = (r.output for r in burst)
        assert out_a and out_b
        assert out_a != out_b
        for run in burst:
            run.replay()

    with cluster.subtest("Verify Garage S3 access controls and cold recover-cache with read-only receiver credentials"):
        narinfo_a = out_a[len("/nix/store/"):len("/nix/store/") + 32] + ".narinfo"
        infra.succeed(f"hydra-k3s-garage check-anonymous {shlex.quote(narinfo_a)}")
        infra.succeed("hydra-k3s-garage check-receiver-write")

        for run in burst:
            run.recover(fleet.recover)

        def snapshot():
            shared_record = None
            if cluster.shared_evaluation:
                shared_record = json.loads(kube1.succeed(f"cmp /tmp/boot.json {RECEIPTS} && cat {RECEIPTS}"))
                assert isinstance(shared_record, dict)
            return settled_fleet(infra, burst, None, recoveries=recoveries, reassigned=late.run_id,
                                 physical=witnessed, prefixes=None if cluster.shared_evaluation else 'a',
                                 shared_record=shared_record)

        settled = snapshot()

    with cluster.subtest("Verify scaler scales both workers back down to 0 replicas after idle grace period"):
        kube1.wait_until_succeeds(
            f"test \"$({k} get deployment worker-a -o jsonpath='{{.spec.replicas}}')\" = 0 && "
            f"test \"$({k} get deployment worker-b -o jsonpath='{{.spec.replicas}}')\" = 0",
            timeout=timedelta(seconds=120),
        )
        check_clients(cluster, fleet.initial_clients)

    with cluster.subtest("Update the drained templates without losing the scaler's activation fence"):
        # Desired replicas reach zero before the 60-second termination grace
        # period ends. Require an actual empty list, not a failed API call.
        kube1.wait_until_succeeds(
            f"{k} get pods -l hydra.io/autoscale=true -o json | jq -e '.items == []'",
            timeout=timedelta(seconds=120),
        )
        kube1.succeed(
            f"{k} create secret generic hydra-postgres-bootstrap "
            f"--from-file=pg_service.conf=/tmp/hydra-postgres-bootstrap.conf --from-file=ca.pem={cluster.tls_ca}"
        )
        kube1.succeed("install-probe update-cold")
        after = json.loads(kube1.succeed(f"{k} get deployments -l hydra.io/autoscale=true -o json"))
        for worker in after["items"]:
            template = worker["spec"]["template"]["metadata"]
            assert template["annotations"]["test/update"] == "done"
            assert template["labels"]["hydra.io/activation"] == worker["metadata"]["labels"]["hydra.io/activation"]
        assert worker_state(cluster) == {"worker-a": (uid_a, 0), "worker-b": (uid_b, 0)}
        kube1.succeed(f"{k} delete secret hydra-postgres-bootstrap")

    if cluster.shared_evaluation:
        # Neither a warm worker nor a fresh evaluation may explain these results.
        # The paired drill below deliberately submits B with its peer A absent.
        for request, expected in zip(burst, (out_a, out_b), strict=True):
            request.replay()
            assert request.wait(30) == expected
        assert settled == snapshot()
        check_clients(cluster, fleet.initial_clients)
        print('Shared K3s: claimed worker lost and replaced; both lanes on journal_a, exact replay and cold signed recovery',
              flush=True)
        return

    with cluster.subtest("Reschedule all Hydra services and roll coordinators on one service node"):
        survivors = fleet.lose_service_node(fleet.initial_clients)

    with cluster.subtest("Verify killed eval-a -> eval-b automatic assignment-1 rescue, cold worker realization, and S3 recover-cache"):
        # eval-a and its successor may now share a node and its hostPath. Delay
        # only the first evaluator; its emptyDir disappears with the Pod.
        kube1.succeed(f"{k} exec deployment/eval-a -c evaluator -- /bin/touch /tmp/slow-eval-a")
        # A recorded successor alone is not proof that the other evaluator
        # emitted a matching prefix. Compare the raw reports from the new
        # attempts; the earlier burst already populated both journals.
        before = {lane: initial_reports(infra, lane) for lane in ("a", "b")}
        loss = DemoRun(cluster.gateway, "a", "k3s-eval-loss-a", force=True)
        run_loss = loss.run_id
        assert run_loss != burst[0].run_id
        # A newer run is now present. A latest-only client must fail this check.
        assert burst[0].read()["builds"][0]["reportedPath"] == out_a

        def recorded(last, *, successor):
            sql = rescue_count_sql(run_loss, successor=successor)
            cmd = f"psql -XqAtw -v ON_ERROR_STOP=1 -d ledger_a -c {shlex.quote(sql)}"
            status, out = infra.execute('su - postgres -c ' + shlex.quote(cmd))
            ok = status == 0 and out.strip().isdigit() and int(out.strip()) >= 1
            if last and not ok:
                slot = 'b' if successor else 'a'
                diag = kube1.execute(
                    f"{k} logs -l app.kubernetes.io/name=eval-{slot} --tail=40; "
                    f"{k} logs -l app.kubernetes.io/name=coordinator -c reconciler-a --tail=40"
                )[1]
                stage = 'report_successors did not record rescue' if successor else 'report_cursor prefix not ingested'
                raise AssertionError(f"{stage} for run_loss={run_loss}: status={status} out={out!r}\n{diag}")
            return ok

        cluster.retry(lambda last: recorded(last, successor=False), timeout=timedelta(seconds=60))

        # Both evaluators now share a host. Target only the exact running
        # container, then keep its Deployment down until after recovery.
        original, successor = evaluator_id(cluster, "a"), evaluator_id(cluster, "b")
        assert original != successor
        deployment, generation = evaluator_deployment(cluster, 1)
        victim = evaluator_victim(cluster, original, loss)

        def still_absent():
            # Reject even a transient 0 -> 1 -> 0 scale between observations.
            assert evaluator_deployment(cluster, 0) == (deployment, generation + 1)
            kube1.succeed(f"{k} get pods -l app.kubernetes.io/name=eval-a -o json | jq -e '.items == []'")
            assert evaluator_id(cluster, "b") == successor

        kube1.succeed(
            f"k3s ctr --namespace k8s.io tasks kill --signal SIGKILL {original} && "
            f"{k} scale deployment/eval-a --replicas=0"
        )
        kube1.wait_until_succeeds(
            f"{k} get pods -l app.kubernetes.io/name=eval-a -o json | jq -e '.items == []'",
            timeout=timedelta(seconds=120),
        )
        assert evaluator_id(cluster, "b") == successor

        cluster.retry(lambda last: recorded(last, successor=True), timeout=timedelta(seconds=60))

        cluster.retry(lambda last: compare_reports(infra, before, last), timeout=timedelta(seconds=60))
        # Require a terminal evaluation before restoring the primary.
        claim_race.observe_rescued_build(cluster, loss, witnessed)
        assert observe(cluster, loss) == out_a
        loss.replay()
        loss.recover(fleet.recover)
        settled = settled_fleet(infra, [*burst, loss], loss.run_id, recoveries=recoveries, reassigned=late.run_id, prefixes='a', physical=witnessed)
        assert evaluator_id(cluster, "b") == successor

        settled = retire_evaluator(cluster, victim, loss)
        assert settled == settled_fleet(infra, [*burst, loss], loss.run_id, recoveries=recoveries, reassigned=late.run_id, prefixes='a', physical=witnessed)
        still_absent()

        kube1.wait_until_succeeds(
            f"test \"$({k} get deployment worker-a -o jsonpath='{{.spec.replicas}}')\" = 0 && "
            f"test \"$({k} get deployment worker-b -o jsonpath='{{.spec.replicas}}')\" = 0",
            timeout=timedelta(seconds=120),
        )
        # Exercise the old handle again with no primary, then submit a fresh
        # B request. This is not evidence of general same-lane progress.
        still_absent()
        loss.replay()
        assert loss.wait(30) == out_a
        assert settled == settled_fleet(infra, [*burst, loss], loss.run_id, recoveries=recoveries, reassigned=late.run_id, prefixes='a', physical=witnessed)
        check_clients(cluster, survivors)

    with cluster.subtest("Recover a fenced build after whole-action join without claiming worker loss"):
        still_absent()
        joined, before_join_replan = claim_race.recover_joined_worker(cluster, witnessed, settled)
        assert observe(cluster, joined) == out_b
        all_runs = [*burst, loss, joined]
        for history_run in all_runs:
            history_run.replay()
            expected_output = history_run.output
            assert history_run.wait(30) == expected_output
        still_absent()
        joined.recover(fleet.recover)
        kube1.wait_until_succeeds(
            f"{k} get pods -l hydra.io/autoscale=true -o json | jq -e '.items == []'",
            timeout=timedelta(seconds=150),
        )
        assert worker_state(cluster) == {"worker-a": (uid_a, 0), "worker-b": (uid_b, 0)}
        final = settled_fleet(infra, all_runs, loss.run_id, recoveries=recoveries, reassigned=late.run_id, joined=joined.run_id,
                              prefixes='a', physical=witnessed)
        assert final["lanes"] == before_join_replan["lanes"] and final["children"] == before_join_replan["children"]
        assert [row for row in final["builds"] if row[0] != witnessed[joined.run_id, 0].request] == settled["builds"]
        check_clients(cluster, survivors)
        still_absent()

    with cluster.subtest("Return the primary only after fresh B and signed recovery with A down"):
        kube1.succeed(f"{k} scale deployment/eval-a --replicas=1")
        cluster.rollout("eval-a", 120)
        assert evaluator_deployment(cluster, 1) == (deployment, generation + 2)
        assert evaluator_id(cluster, "a") != original and evaluator_id(cluster, "b") == successor
        # No re-selection, redelivery or rewrite when the original route returns.
        for run in all_runs:
            run.replay()
            assert run.wait(30) == (out_a if run.lane == "a" else out_b)
        assert final == settled_fleet(infra, all_runs, loss.run_id, recoveries=recoveries, reassigned=late.run_id,
                                      joined=joined.run_id, prefixes='a', physical=witnessed)
        check_clients(cluster, survivors)
