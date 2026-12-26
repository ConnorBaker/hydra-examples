"""Run the systemd fleet drills on the VMs supplied by runNixOSTest."""

import json
import re
import shlex
import time
from contextlib import ExitStack
from datetime import timedelta
from functools import partial

from artifacts import RecoveryBook
from fixture import Inputs, Machines
from rescue import compare_reports, initial_reports, rescue_source, settled_fleet
from runner import DemoRun
from settlement import ObservedGrant

from . import capacity
from .boot import connect_operator, interrupted_preparation, restore_inputs, start
from .evidence import Admissions, InitialBuilds, Installed, Prepared, Settlement
from .promotion import (
    before_claim,
    before_reconciliation,
    check_proxy,
    confirm_alternate_imports,
    crash_during_evaluation,
    crash_writer,
    evaluation_prefix,
    lose_cache_acknowledgements,
    pause_original,
    rejoin,
    rejoin_writer,
    stop_staging,
    strand_election_lock,
    writer_tunnel,
)
from .receiver import reject_wrong_key
from .recovery import audit_balances, recover
from .replacement import prepare_worker
from .restore import (
    clone_database,
    contrast_winning_work,
    empty_applications,
    restore_all,
)
from .retirement import evaluator_identity, retire_original
from .roster_stop import check_reconcilers
from .setup import (
    BUSY,
    DIRECTORY,
    OPERATOR_CMD,
    RECONCILER,
    SCHEDULER,
    SOURCES,
    STATE_DIR,
    Fleet,
    held,
    install,
    record,
    request_from,
    secret,
    serving,
    staged,
    write,
)
from .unused import delayed_dispatch


def scenario(inputs: Inputs, cleanup: ExitStack, machines: Machines):
    # NixOS owns the guest lifetimes (including failures). All other state
    # belongs to this invocation; no host subprocess escapes it.
    fleet = Fleet(inputs, machines)
    start(fleet)
    if fleet.capacity:
        return capacity.run(fleet)

    prepared = provision(fleet)
    compare_iets(fleet)
    installed = install_fleet(fleet, prepared)
    expected_args = reboot_services(fleet, prepared, installed)
    if not fleet.db_nodes:
        stop_scheduler(fleet)
    admissions = admit_workers(fleet, prepared, installed)
    builds = overlap(fleet, prepared, installed, admissions)
    settlement = recover_losses(fleet, prepared, admissions, builds, expected_args)
    if not fleet.db_nodes and not fleet.lose_peer:
        with fleet.machines.subtest("Restore all six application roles and the operator from independent backups"):
            restore_all(fleet, prepared, installed, builds.reconstructed, settlement)
            assert (
                settled_fleet(
                    fleet.infra,
                    settlement.finished,
                    settlement.loss.run_id,
                    recoveries=fleet.recoveries,
                    reassigned=settlement.lost.run_id,
                    physical=settlement.physical,
                )
                == settlement.snapshot
            )
        check_reconcilers(fleet, settlement)
    if fleet.lose_peer:
        reject_wrong_key(fleet, prepared, settlement)


def provision(fleet: Fleet) -> Prepared:
    with fleet.machines.subtest("Pin SSH hosts, provision the fleet over SSH and back up the pending registration"):
        host_keys = {}
        pins = connect_operator(fleet, fleet.applications, host_keys)
        secret(fleet.admin, "known_hosts", pins, STATE_DIR)
        operator_inputs = {
            "ca.pem": fleet.ca_pem,
            "password-control": fleet.storage.ctrl_pw,
            "password-worker": fleet.storage.work_pw,
            "password-eval-a": fleet.storage.eval_a_pw,
            "password-eval-b": fleet.storage.eval_b_pw,
        }
        for name, value in operator_inputs.items():
            secret(fleet.admin, name, value, f"{STATE_DIR}/inputs")
        with fleet.machines.subtest("Fresh-only TLS database bootstrap from the operator"):
            if fleet.db_nodes:
                writer_tunnel(fleet, fleet.control)
                fleet.dba_sql(f"ALTER ROLE hydra_admin LOGIN PASSWORD '{fleet.storage.admin_pw}';")
                check_proxy(
                    fleet,
                    fleet.admin,
                    f"PGHOST={fleet.storage.rds_host} PGSSLMODE=verify-full PGSSLROOTCERT={fleet.storage.tls_ca} "
                    f"PGPASSWORD={fleet.storage.admin_pw} psql -XqAtw -U hydra_admin -d postgres",
                    fleet.writer_node,
                )
            secret(fleet.admin, "admin-password", fleet.storage.admin_pw, STATE_DIR)
            secret(fleet.admin, "password-worker", fleet.storage.work_pw + "\n", f"{STATE_DIR}/inputs")
            assert "invalid password format" in fleet.admin.fail(OPERATOR_CMD + "bootstrap 2>&1")
            secret(fleet.admin, "password-worker", fleet.storage.work_pw, f"{STATE_DIR}/inputs")
            fleet.admin.succeed(OPERATOR_CMD + "bootstrap")
            assert "database or role already present" in fleet.admin.fail(OPERATOR_CMD + "bootstrap 2>&1")
            fleet.admin.succeed(f"rm {STATE_DIR}/admin-password")
            if fleet.db_nodes:
                fleet.dba_sql('ALTER ROLE hydra_admin NOLOGIN PASSWORD NULL;')
                pub_creds, recv_creds = fleet.storage.provision_garage()
            else:
                pub_creds, recv_creds = fleet.storage.check_storage()
        signing_key = fleet.admin.succeed("nix key generate-secret --key-name artifacts-1")
        operator_inputs.update(garage=pub_creds, artifacts=signing_key)
        staging_keys = {}
        for host in fleet.controls:
            key = fleet.admin.succeed(f"nix key generate-secret --key-name inputs-{host.name}")
            creds = {"ca.pem": fleet.ca_pem, "password": fleet.storage.ctrl_pw, "input-key": key}
            install(host, "credentials", creds | {"password": fleet.storage.ctrl_pw + "\n"}, reject=True)
            install(host, "credentials", creds | {"password": fleet.storage.eval_a_pw}, reject=True)
            host.succeed("test ! -e /var/lib/hydra-fleet-install/credentials")
            operator_inputs["staging-" + host.name] = key
        # Use a second, independent set of test inputs at recovery time. The
        # driver retains the originals, not a snapshot of any VM disk.
        for name, value in operator_inputs.items():
            if name == "garage" or name == "artifacts" or name.startswith("staging-"):
                secret(fleet.admin, name, value, f"{STATE_DIR}/inputs")
        for host in fleet.controls:
            staging_keys[host.name] = fleet.admin.succeed(
                f"nix key convert-secret-to-public < {STATE_DIR}/inputs/staging-{host.name}"
            ).strip()
        fleet.cache_pub = fleet.admin.succeed(f"nix key convert-secret-to-public < {STATE_DIR}/inputs/artifacts").strip()
        keys = {"staging": staging_keys, "artifact": fleet.cache_pub}
        secret(fleet.admin, "public.json", json.dumps(keys), STATE_DIR)
        fleet.staging_pub = " ".join(staging_keys[k] for k in sorted(staging_keys))
        for vm, _ in fleet.workers:
            prepare_worker(fleet, operator_inputs, vm, fresh=True)
        fleet.dba("observe-fleet fresh")
        # Valid pair, different signer name, but the same key material. Neither
        # an immutable host credential nor a database history may be created.
        reused = operator_inputs["staging-control"].replace("inputs-control:", "artifacts-1:")
        secret(fleet.admin, "artifacts", reused, f"{STATE_DIR}/inputs")
        reused_pub = fleet.admin.succeed(f"nix key convert-secret-to-public < {STATE_DIR}/inputs/artifacts").strip()
        assert reused_pub == "artifacts-1:" + staging_keys["control"].split(":")[1]
        secret(fleet.admin, "public.json", json.dumps(keys | {"artifact": reused_pub}), STATE_DIR)
        assert "independent staging" in fleet.admin.fail(OPERATOR_CMD + "prepare 2>&1")
        for machine in fleet.applications:
            machine.succeed("test ! -e /var/lib/hydra-fleet-install/credentials")
        fleet.dba("observe-fleet fresh")
        secret(fleet.admin, "artifacts", signing_key, f"{STATE_DIR}/inputs")
        secret(fleet.admin, "public.json", json.dumps(keys), STATE_DIR)
        if not fleet.db_nodes and fleet.primary is fleet.control:
            with fleet.machines.subtest(
                'A stale worker password stops preparation before any durable intent or credential transfer'
            ):
                secret(fleet.admin, 'password-worker', fleet.storage.ctrl_pw, f'{STATE_DIR}/inputs')
                assert 'worker1: hydra-fleet-install check-inputs failed' in fleet.admin.fail(OPERATOR_CMD + 'prepare 2>&1')
                fleet.admin.succeed(f'test ! -e {STATE_DIR}/preparing.json')
                empty_applications(fleet)
                fleet.dba('observe-fleet fresh')
                secret(fleet.admin, 'password-worker', fleet.storage.work_pw, f'{STATE_DIR}/inputs')
            with fleet.machines.subtest('A leftover evaluator intent prevents fresh preparation on all hosts'):
                marker = '/var/lib/hydra-fleet-install/journal-started'
                fleet.evaluator2.succeed(f'install -d -m 0700 {marker}', 'chmod 0700 /var/lib/hydra-fleet-install')
                assert 'evaluator2: hydra-fleet-install check-inputs failed' in fleet.admin.fail(OPERATOR_CMD + 'prepare 2>&1')
                fleet.admin.succeed(f'test ! -e {STATE_DIR}/preparing.json')
                empty_applications(fleet)
                fleet.dba('observe-fleet fresh')
                fleet.evaluator2.succeed(f'rmdir {marker}')  # remove the empty test marker only
            with fleet.machines.subtest("Resume from lost journal and setup replies, never guess a receiptless commit"):
                interrupted_preparation(fleet, fleet.evaluator1, "hydra-fleet-install journal", "journal-a", "prepare")
                interrupted_preparation(fleet, fleet.control, "hydra-fleet-install setup a", "setup-a", "resume-prepare")
                # PostgreSQL has committed A but the original host checkpoint is
                # unavailable. A receiptless resume must not issue A or attach B.
                path = '/var/lib/hydra-fleet-install/setup-a'
                fleet.control.succeed(f'mv {path} {path}.retained')
                assert 'uncertain commit without receipt' in fleet.admin.fail(OPERATOR_CMD + 'resume-prepare 2>&1')
                fleet.control.succeed(
                    f'test ! -e {path}', 'test ! -e /var/lib/hydra-fleet-install/setup-b-started', f'mv {path}.retained {path}'
                )
                # The last value is the real one. A last-key-wins decoder would
                # resume the interrupted commit and issue B on conflicting proof.
                with fleet.machines.subtest('Reject an ambiguous receipt before issuing setup B'):
                    receipt = fleet.control.succeed(f'cat {path}/receipt')
                    field = next(iter(json.loads(receipt)))
                    conflict = '{' + json.dumps(field) + ':null,' + receipt.lstrip()[1:]
                    assert json.loads(conflict) == json.loads(receipt)
                    secret(fleet.control, 'receipt', conflict, path)
                    assert 'setup-receipt a failed' in fleet.admin.fail(OPERATOR_CMD + 'resume-prepare 2>&1')
                    fleet.control.succeed('test ! -e /var/lib/hydra-fleet-install/setup-b-started')
                    fleet.admin.succeed(f'test ! -e {STATE_DIR}/setup-b-started.json')
                    secret(fleet.control, 'receipt', receipt, path)
                fleet.dba('observe-fleet setup-a >/dev/null')
                fleet.admin.succeed(OPERATOR_CMD + "resume-prepare")
        else:
            fleet.admin.succeed(OPERATOR_CMD + "prepare")
        saved = json.loads(fleet.admin.succeed(f"cat {STATE_DIR}/pending.json"))
        fleet.admin.fail(OPERATOR_CMD + "prepare")
        fleet.admin.fail(OPERATOR_CMD + "restore-controllers")
        for host in fleet.controls:
            install(
                host,
                "credentials",
                {
                    "ca.pem": fleet.ca_pem,
                    "password": fleet.storage.eval_a_pw,
                    "input-key": operator_inputs["staging-" + host.name],
                },
                reject=True,
            )
            host.succeed(
                f"test $(stat -c %U:%G:%a {DIRECTORY}/pg.conf) = root:root:600",
                "test $(stat -c %a /var/lib/hydra-fleet-install) = 700",
                f"test ! -e {DIRECTORY}/input-key",
                f"test ! -e {DIRECTORY}/aws",
                f"test ! -e {DIRECTORY}/signing",
            )
            assert (
                host.succeed("nix key convert-secret-to-public < /var/lib/hydra-fleet-install/credentials/input-key").strip()
                == staging_keys[host.name]
            )
            host.wait_until_succeeds(
                f"curl -fsS http://localhost:{fleet.staging_port}/nix-cache-info", timeout=timedelta(seconds=30)
            )
        for lane, vm in fleet.evaluators.items():
            vm.succeed(f"test $(grep -c '^\\[' {DIRECTORY}/pg.conf) = 1", f"grep -Fx '[journal_{lane}]' {DIRECTORY}/pg.conf")
        fleet.jobs = {"probe-a": "a", "probe-b": "b", "systemd-eval-loss": "resumed", "systemd-host-loss": "interrupted"}
        if fleet.lose_peer:
            fleet.jobs["systemd-no-show"] = "delayed"
        fleet.drvs = {lane: fleet.primary.succeed(f"readlink -f {SOURCES}/{lane}.drv").strip() for lane in fleet.jobs.values()}
        fleet.outputs = {lane: fleet.primary.succeed(f"nix-store -q --outputs {drv}").strip() for lane, drv in fleet.drvs.items()}
        assert len(set(staging_keys.values())) == 2
        for vm, _ in fleet.workers:
            for host in fleet.controls:
                vm.succeed(f"curl -4fsS --max-time 5 http://{host.name}:{fleet.staging_port}/nix-cache-info")
            for path in list(fleet.drvs.values()) + list(fleet.outputs.values()):
                vm.succeed(f"test ! -e {path}")
            assert vm.succeed(f"nix key convert-secret-to-public < {DIRECTORY}/signing").strip() == fleet.cache_pub
        fleet.infra.succeed("hydra-k3s-garage check-receiver-write")

    return Prepared(
        host_keys=host_keys,
        pins=pins,
        operator_inputs=operator_inputs,
        recv_creds=recv_creds,
        keys=keys,
        reused_pub=reused_pub,
        saved=saved,
    )


def compare_iets(fleet: Fleet):
    with fleet.machines.subtest("Compare Iets reports before and after removing volatile process-pool timing"):
        # A tiny job sometimes reports wallMs=0 every time. Do not rely on the
        # clock ticking to detect the regression. Compare every non-stats field.
        def evaluate(args):
            command = shlex.join([fleet.iets, "eval-jobs", *args, f"{SOURCES}/a.nix"])
            return fleet.evaluator1.succeed(
                f"IETS_NIX_FALLBACK=never {command} 2>/tmp/iets.log || {{ cat /tmp/iets.log; exit 1; }}"
            )

        old = json.loads(evaluate(fleet.legacy_args))
        assert "wallMs" in old.pop("stats")
        current = evaluate(fleet.evaluation_args)
        assert json.loads(current) == old
        assert old["attrPath"] == ["ci", "job"]
        assert old["drvPath"] == fleet.primary.succeed(f"readlink -f {SOURCES}/a.drv").strip()
        assert all(evaluate(fleet.evaluation_args) == current for _ in range(3))

    with fleet.machines.subtest("Compare ordered parallel report bytes across both evaluator machines"):
        # Independent of the installed service. The peer-loss installation
        # below also exercises parallel journal takeover on the fresh profile.
        def parallel(vm, change=False):
            expression = f"let a = (import {SOURCES}/a.nix).ci.job; b = (import {SOURCES}/b.nix).ci.job; in "
            expression += "{ z = b; nested = { b = a; a = " + ("b" if change else "a") + "; }; }"
            command = shlex.join(
                [
                    fleet.parallel_iets,
                    "eval-jobs",
                    "--impure",
                    "--force-recurse",
                    "--workers",
                    "2",
                    "--eval-store",
                    "daemon",
                    "--deterministic-reports",
                    "--stats-file",
                    "/tmp/stats",
                    "-E",
                    expression,
                ]
            )
            raw = vm.succeed(
                f"rm -f /tmp/stats; IETS_NIX_FALLBACK=never {command} 2>/tmp/iets.log || {{ cat /tmp/iets.log; exit 1; }}"
            )
            rows = [json.loads(line) for line in raw.splitlines()]
            telemetry = [json.loads(line) for line in vm.succeed("cat /tmp/stats").splitlines()]
            paths = [["nested", "a"], ["nested", "b"], ["z"]]
            assert [r["attrPath"] for r in rows] == paths and all("stats" not in r for r in rows), rows
            assert [r["drvPath"] for r in rows] == [fleet.drvs["b" if change else "a"], fleet.drvs["a"], fleet.drvs["b"]]
            assert sorted(r["attrPath"] for r in telemetry if "wallMs" in r["stats"]) == paths, telemetry
            return raw

        reference = parallel(fleet.evaluator1)
        for vm in (fleet.evaluator2, fleet.evaluator1, fleet.evaluator2):
            assert parallel(vm) == reference
        changed = parallel(fleet.evaluator2, change=True)
        assert changed.splitlines()[0] != reference.splitlines()[0]
        assert changed.splitlines()[1:] == reference.splitlines()[1:]


def install_fleet(fleet: Fleet, prepared: Prepared) -> Installed:
    staging_keys = prepared.keys['staging']
    pinned = ''
    with fleet.machines.subtest("Provision a fixed, elected two-claimant fleet without a Kubernetes scaler"):
        journals = {lane: vm.succeed("hydra-fleet-install journal-receipt").strip() for lane, vm in fleet.evaluators.items()}
        provision = "hydra-fleet-install setup-receipt b < /tmp/authorities.json"
        write(fleet.primary, "authorities", journals | {"b": journals["a"]})
        fleet.primary.fail(provision)
        write(fleet.primary, "authorities", journals)
        authorities = [journals[lane] for lane in fleet.lanes]
        fleet.receipts = {
            lane: json.loads(fleet.primary.succeed(f"hydra-fleet-install setup-receipt {lane} < /tmp/authorities.json"))
            for lane in fleet.lanes
        }
        fleet.recoveries = RecoveryBook(fleet.receipts["a"]["managedWarmQueue"]["wireHistory"], "probe-receiver")
        boot = dict(receipt_a=fleet.receipts['a'], receipt_b=fleet.receipts['b'], authorities=authorities)

        live = fleet.observe()
        assert prepared.saved == fleet.plan("installation", boot=boot, live=live, keys=prepared.keys)
        bundle = {"record.json": prepared.saved, "live.json": live}
        files = fleet.plan("files", saved=prepared.saved, live=live)
        assert not files["shared-schedule.json"]["reserveWhileCold"]
        assert not files["host-group.json"]["allowReopen"]
        # Interruption between credentials and config. A boot must not arm a
        # partial setup. Reinstalling credentials must restore the missing /run.
        fleet.primary.shutdown()
        fleet.primary.start()
        fleet.primary.wait_for_unit("multi-user.target")
        fleet.primary.fail("systemctl is-active hydra-gateway")
        fleet.primary.succeed(f"test ! -e {DIRECTORY}/pg.conf")
        fleet.primary.succeed("systemctl start hydra-fleet-credentials")
        fleet.primary.succeed(f"test -s {DIRECTORY}/pg.conf")
        # Resume from the durable setup receipts after a full power cycle. A
        # different journal binding is not an interrupted version of this plan.
        write(fleet.primary, "authorities", dict(a=journals["b"], b=journals["a"]))
        fleet.primary.fail(provision)
        write(fleet.primary, "authorities", journals)
        assert json.loads(fleet.primary.succeed(provision)) == fleet.receipts["b"]
        writer_tunnel(fleet, fleet.control)
        assert fleet.observe() == live
        # An internally consistent installation and observation from another
        # history pass the offline check. The controller must compare its own DB.
        foreign_live = json.loads(json.dumps(live))
        foreign_boot = json.loads(json.dumps(boot))
        foreign = "f" * 32
        lane_a = foreign_live["lanes"]["a"]
        assert lane_a["source"]["ledgerHistory"] != foreign
        lane_a["source"]["ledgerHistory"] = foreign
        lane_a["ledger"]["lineage"] = foreign
        lane_a["ledger"]["policy"][1][0]["ledger"] = foreign
        foreign_boot["receipt_a"]["managedWarmQueue"]["evaluator"]["ledgerHistory"] = foreign
        other = fleet.plan("installation", boot=foreign_boot, live=foreign_live, keys=prepared.keys)
        install(
            fleet.primary,
            "config",
            {"record.json": other, "live.json": foreign_live},
            reject=True,
            reason="live database pin mismatch: source_a",
        )
        # A record with the wrong public key may still agree with a real DB.
        # Require the *local* signed replica to match before committing it.
        swapped = {fleet.primary.name: staging_keys[fleet.backup.name], fleet.backup.name: staging_keys[fleet.primary.name]}
        wrong_keys = prepared.keys | {"staging": swapped}
        wrong_record = fleet.plan("installation", boot=boot, live=live, keys=wrong_keys)
        install(fleet.primary, "config", bundle | {"record.json": wrong_record}, reject=True, reason="staging signer")
        install(
            fleet.primary,
            "config",
            bundle | {"live.json": live | {"managed": live["managed"] | {"scalerElection": False}}},
            reject=True,
        )
        fleet.primary.succeed("test ! -e /var/lib/hydra-fleet-install/config")
        for host in fleet.controls:
            install(host, "config", {"record.json": prepared.saved}, reject=True)
        if not fleet.db_nodes and not fleet.lose_peer:
            with fleet.machines.subtest('Reject an earlier journal receipt before any configuration checkpoint'):
                old = '/var/lib/hydra-fleet-install/journal/receipt'
                assert journals['a'] != journals['b']
                fleet.evaluator2.succeed(f'cp -p {old} /run/retained-receipt')
                secret(fleet.evaluator2, 'receipt', json.dumps(journals['a']), '/var/lib/hydra-fleet-install/journal')
                assert 'evaluator2: hydra-fleet-install check-inputs failed' in fleet.admin.fail(OPERATOR_CMD + 'configure 2>&1')
                for vm in fleet.applications:
                    vm.succeed('test ! -e /var/lib/hydra-fleet-install/config')
                assert fleet.evaluator2.succeed('hydra-fleet-install journal-receipt').strip() == journals['a']
                fleet.evaluator2.succeed(f'cp -p /run/retained-receipt {old}')
                assert fleet.observe() == live
        fleet.admin.succeed(OPERATOR_CMD + "configure")
        for vm in fleet.applications:
            vm.fail("systemctl is-active hydra-fleet.target")
            vm.succeed("test -s /var/lib/hydra-fleet-install/config/record.json")
        # Even a validated checkpoint must not start until explicitly enabled.
        fleet.backup.shutdown()
        fleet.backup.start()
        fleet.backup.wait_for_unit("multi-user.target")
        fleet.backup.fail("systemctl is-active hydra-gateway")
        fleet.backup.succeed(f"test ! -e {DIRECTORY}/gateway.json")
        fleet.admin.succeed(OPERATOR_CMD + "configure")
        assert fleet.plan("installation", saved=prepared.saved, live=fleet.observe(), keys=prepared.keys) == prepared.saved
        roster = "hydra-fleet-install roster < /tmp/observed.json"
        write(fleet.primary, "observed", live | {"managed": live["managed"] | {"scalerElection": False}})
        fleet.primary.fail(roster)
        fleet.primary.succeed("test ! -e /var/lib/hydra-fleet-install/roster")
        fleet.admin.succeed(OPERATOR_CMD + "finalize")
        completed = json.loads(fleet.admin.succeed(f"cat {STATE_DIR}/completed.json"))
        assert completed["record"] == prepared.saved and len(completed["roster"]) == 2
        # Restore pre-DDL state with no intent: do not retry even on a fully
        # installed fleet. Restore just the intent to simulate a lost SSH reply;
        # read the controller receipt and both committed scopes without new DDL.
        fleet.admin.succeed(
            f"mv {STATE_DIR}/completed.json /root/completed-backup", f"mv {STATE_DIR}/roster-started.json /root/intent-backup"
        )
        assert "Roster already present" in fleet.admin.fail(OPERATOR_CMD + "finalize 2>&1")
        fleet.admin.succeed(
            f"test ! -e {STATE_DIR}/roster-started.json",
            f"test ! -e {STATE_DIR}/completed.json",
            f"mv /root/intent-backup {STATE_DIR}/roster-started.json",
            OPERATOR_CMD + "finalize",
            f"cmp /root/completed-backup {STATE_DIR}/completed.json",
        )
        write(fleet.primary, "observed", fleet.observe())
        assert json.loads(fleet.primary.succeed(roster)) == prepared.saved
        # Even with real committed DDL and a controller receipt, a missing
        # independent progress floor must not start a gateway or a poller.
        assert "progress requires the independent observer" in fleet.admin.fail(OPERATOR_CMD + "activate 2>&1")
        for vm in fleet.applications:
            vm.fail("systemctl is-active hydra-fleet.target")
        # Independent recovery access: the operator loses the privileged
        # evaluator logins with its first disk. A DBA supplies only SELECTs.
        observer_password = "recovery-observer-fixture"
        fleet.dba_sql(f"CREATE ROLE hydra_observer LOGIN PASSWORD '{observer_password}';\n" + fleet.observer_grants)
        denied = fleet.admin.fail(
            f"PGHOST={fleet.storage.rds_host} PGSSLMODE=verify-full PGSSLROOTCERT={fleet.storage.tls_ca} "
            f"PGPASSWORD={observer_password} psql -Xw -U hydra_observer -d journal_b "
            "-c 'DELETE FROM hydra_evaluation_journal.authority WHERE false' 2>&1"
        )
        assert "permission denied" in denied, denied
        secret(fleet.admin, "observer-password", observer_password, f"{STATE_DIR}/inputs")
        for db, table in (
            ("source_a", "hydra_jobset_run_registry.runs"),
            ("journal_b", "hydra_evaluation_journal.reports"),
            ("ledger_a", "hydra_resource_reserved.slot_grants"),
            ("ledger_b", "hydra_resource_reserved.predecessor_retirements"),
            ("managed", "hydra_resource_reserved.recoverable_requests"),
        ):
            denied = fleet.admin.fail(
                f"PGHOST={fleet.storage.rds_host} PGSSLMODE=verify-full PGSSLROOTCERT={fleet.storage.tls_ca} "
                f"PGPASSWORD={observer_password} psql -Xw -U hydra_observer -d {db} "
                f"-c 'SELECT * FROM {table} LIMIT 0' 2>&1"
            )
            assert "permission denied" in denied, denied
        fleet.admin.fail(OPERATOR_CMD + "activate")
        fleet.admin.fail(OPERATOR_CMD + 'checkpoint')
        fleet.dba_sql(fleet.retirement_grants)
        assert "missing progress witness" in fleet.admin.fail(OPERATOR_CMD + "activate 2>&1")
        fleet.admin.succeed(OPERATOR_CMD + "checkpoint", OPERATOR_CMD + "verify")
        # Even with no work and all original intent files, losing the verified
        # floor cannot be treated as authorization to initialize another.
        if not fleet.db_nodes and not fleet.lose_peer:
            with fleet.machines.subtest("Refuse to recreate a lost witness even with every database empty"):
                fleet.admin.succeed(f"mv {STATE_DIR}/progress.json /root/first-floor")
                assert "missing progress witness" in fleet.admin.fail(OPERATOR_CMD + "checkpoint 2>&1")
                fleet.admin.succeed(
                    f"test ! -e {STATE_DIR}/progress.json",
                    f"mv /root/first-floor {STATE_DIR}/progress.json",
                    OPERATOR_CMD + "verify",
                )
        # A missing DBA view must not look like an empty obligation set.
        fleet.admin.fail(OPERATOR_CMD + "verify-released")
        fleet.dba_sql(fleet.audit_grants)
        fleet.admin.succeed(OPERATOR_CMD + "verify-released")
        fleet.admin.fail(OPERATOR_CMD + "verify-settled")
        fleet.dba_sql(fleet.delivery_grants)
        audit_balances(fleet)
        fleet.admin.succeed(OPERATOR_CMD + "activate")
        if fleet.lose_peer:
            with fleet.machines.subtest("Preflight via the EC2 SSH transport and local SSM stand-in; refuse a misrouted tunnel"):
                assert set(fleet.ssm_ids) == set(prepared.host_keys)
                check = f"ssm-operator {STATE_DIR} preflight"
                pinned = "".join(f"{fleet.ssm_ids[name]} {key}\n" for name, key in sorted(prepared.host_keys.items()))
                secret(fleet.admin, "known_hosts", pinned, STATE_DIR)
                fleet.admin.succeed("touch /run/misroute")
                assert "Host key verification failed" in fleet.admin.fail(check + " 2>&1")
                assert fleet.admin.succeed("cat /run/session-targets").splitlines() == [fleet.ssm_ids["control"] + " peer"]
                fleet.admin.succeed("rm /run/misroute /run/session-targets", check)
                assert set(fleet.admin.succeed("cat /run/session-targets").splitlines()) == {
                    f"{instance} {name}" for name, instance in fleet.ssm_ids.items()
                }
                assert fleet.admin.succeed(f"cat {STATE_DIR}/known_hosts").splitlines() == pinned.splitlines()
                secret(fleet.admin, "known_hosts", prepared.pins, STATE_DIR)
        if not fleet.db_nodes and not fleet.lose_peer:
            clone_database(fleet, "source_a", "earlier_a")

    return Installed(
        authorities=authorities,
        bundle=bundle,
        completed=completed,
        observer_password=observer_password,
        foreign_installation=other,
        ssm_pins=pinned,
    )


def reboot_services(fleet: Fleet, prepared: Prepared, installed: Installed):
    with fleet.machines.subtest("Reboot every control and evaluation host from persistent checkpoints alone"):
        for lane, vm in fleet.evaluators.items():
            vm.wait_for_open_port(fleet.endpoints["evaluators"][lane]["port"], timeout=timedelta(seconds=30))
        for host in fleet.controls:
            host.wait_until_succeeds("curl -fsS http://localhost:8080/api/v1/ready | jq -e .ready", timeout=timedelta(seconds=45))
        pollers = ['hydra-scheduler', 'hydra-reconcile-a', 'hydra-reconcile-b']
        stopping = {}
        for host in fleet.controls:
            for unit in pollers:
                host.succeed(f'systemctl show -p After --value {unit} | tr " " "\\n" | grep -Fx network-addresses-eth1.service')
                old_id = host.succeed(f'systemctl show -p InvocationID --value {unit}').strip()
                assert re.fullmatch('[0-9a-f]{32}', old_id)
                stopping[host.name, unit] = old_id
        reboot_group = (*fleet.controls, *fleet.evaluators.values())
        boot_ids = {vm.name: vm.succeed("cat /proc/sys/kernel/random/boot_id") for vm in reboot_group}
        for vm in reboot_group:
            vm.succeed(f"touch {DIRECTORY}/volatile-marker")
            vm.shutdown()
        for vm in reboot_group:
            vm.start()
        for vm in reboot_group:
            vm.wait_for_unit("multi-user.target", timeout=timedelta(seconds=90))
            assert vm.succeed("cat /proc/sys/kernel/random/boot_id") != boot_ids[vm.name]
            vm.succeed(f"test ! -e {DIRECTORY}/volatile-marker")
            vm.wait_for_unit("hydra-fleet.target", timeout=timedelta(seconds=60))
            vm.succeed(f"test -s {DIRECTORY}/pg.conf", f"test -s {SOURCES}/a.nix")
            unit = "hydra-gateway" if vm in fleet.controls else "hydra-evaluator"
            vm.wait_for_unit(unit, timeout=timedelta(seconds=30))
            pid = vm.succeed(f"systemctl show -p MainPID --value {unit}").strip()
            assert pid.isdecimal() and int(pid) > 0
            vm.succeed(
                f"test $(stat -c %U:%a {DIRECTORY}/pg.conf) = root:600",
                f"test $(stat -c %U:%a {DIRECTORY}/private) = root:700",
                f"test $(stat -c %U:%a /proc/{pid}/root{DIRECTORY}/pg.conf) = hydra-fleet:400",
                f"awk '$5 == \"{DIRECTORY}/pg.conf\" && $6 ~ /^ro,/ {{ok=1}} END {{exit !ok}}' /proc/{pid}/mountinfo",
            )
        expected_args = (
            ["--impure", "--workers", "2", "--force-recurse", "--eval-store", "daemon", "--deterministic-reports"]
            if fleet.lose_peer
            else fleet.evaluation_args
        )
        for lane, vm in fleet.evaluators.items():
            vm.wait_for_open_port(fleet.endpoints["evaluators"][lane]["port"], timeout=timedelta(seconds=45))
            actual = json.loads(vm.succeed(f"cat {DIRECTORY}/evaluator.json"))
            assert actual["prelaunchAuthority"] == installed.authorities[fleet.lanes.index(lane)]
            assert actual["iets"] == (fleet.parallel_iets if fleet.lose_peer else fleet.iets)
            assert {p["key"]: p["evaluationArgs"] for p in actual["profiles"]} == {
                "lane-" + key: expected_args for key in fleet.lanes
            }
        for host in fleet.controls:
            host.wait_until_succeeds("curl -fsS http://localhost:8080/api/v1/ready | jq -e .ready", timeout=timedelta(seconds=45))
            host.succeed(f"curl -fsS http://localhost:{fleet.staging_port}/nix-cache-info")
            for unit in pollers:
                previous = stopping[host.name, unit]
                exits = host.succeed(f'cat /var/lib/hydra-stop-probes/{unit}').splitlines()
                assert exits.count(previous + ' success present') == 1, (host.name, unit, exits)
            for unit in ["hydra-scheduler", "hydra-reconcile-a", "hydra-reconcile-b", "hydra-host-group.timer"]:
                host.wait_for_unit(unit, timeout=timedelta(seconds=30))
            # Pause scheduling for the two-job planner barrier and the timer for
            # deterministic single-pass election assertions, *after* proving boot.
            host.succeed("systemctl stop hydra-host-group.timer hydra-scheduler")
            host.wait_until_succeeds("test $(systemctl is-active hydra-host-group) = inactive", timeout=timedelta(seconds=45))
        writer_tunnel(fleet, fleet.control)
        assert fleet.plan("installation", saved=prepared.saved, live=fleet.observe(), keys=prepared.keys) == prepared.saved

    return expected_args


def stop_scheduler(fleet: Fleet):
    with fleet.machines.subtest('Stop the scheduler while its current pass is waiting on PostgreSQL'):
        # Isolate this service before any work or admissions. A competing
        # scheduler or reconciler could otherwise be the blocked connection.
        for host in fleet.controls:
            host.succeed('systemctl stop hydra-reconcile-a hydra-reconcile-b')
        unit = 'hydra-scheduler.service'
        fleet.control.succeed(f'test "$(systemctl show -p KillMode --value {unit})" = mixed')
        lock_script = r"""BEGIN;
        SET application_name = 'scheduler-barrier';
        LOCK TABLE hydra_resource_reserved.pool IN ACCESS EXCLUSIVE MODE;
        \! timeout 45 sh -c 'until test -e /run/release-lock; do sleep 0.1; done'
        ROLLBACK;
        """
        fleet.control.succeed(
            f'printf %s {shlex.quote(lock_script)} >/run/block.sql',
            f'systemd-run --unit=scheduler-barrier --setenv=PATH=/run/current-system/sw/bin:/bin '
            f'--setenv=PGSERVICEFILE={DIRECTORY}/pg.conf '
            '$(command -v psql) -Xqw -v ON_ERROR_STOP=1 -d service=managed -f /run/block.sql',
        )

        def barrier(query):
            return fleet.dba('psql -XqAtw -d managed -c ' + shlex.quote(query)).strip()

        holder = "SELECT pid FROM pg_stat_activity WHERE application_name='scheduler-barrier' AND state='idle in transaction'"
        blocked = f"SELECT pid FROM pg_stat_activity WHERE ({holder}) = ANY(pg_blocking_pids(pid))"
        try:
            fleet.machines.retry(lambda _: barrier(holder).isdecimal(), timeout=timedelta(seconds=15))
            fleet.control.succeed(f'systemctl start {unit}')
            fleet.machines.retry(lambda _: barrier(blocked).isdecimal(), timeout=timedelta(seconds=15))
            backend = barrier(blocked)
            assert backend.isdecimal()
            ident = fleet.control.succeed(f'systemctl show -p InvocationID --value {unit}').strip()
            assert re.fullmatch('[0-9a-f]{32}', ident)
            fleet.control.succeed(f'systemctl stop --no-block {unit}')
            fleet.control.wait_until_succeeds(
                f'test "$(systemctl show -p SubState --value {unit})" = stop-sigterm', timeout=timedelta(seconds=5)
            )
            assert barrier(blocked) == backend
        finally:
            fleet.control.succeed('touch /run/release-lock')
        fleet.control.wait_until_succeeds(f'test "$(systemctl is-active {unit})" = inactive', timeout=timedelta(seconds=30))
        fleet.control.succeed(f'test "$(systemctl show -p Result --value {unit})" = success')
        diagnostics = fleet.control.succeed(f'journalctl _SYSTEMD_INVOCATION_ID={ident} -o cat --no-pager')
        assert 'managed shared group:' not in diagnostics, diagnostics
        assert not barrier(f'SELECT pid FROM pg_stat_activity WHERE pid={backend}')
        assert not fleet.launch_rows('true')

    if not fleet.lose_peer:
        with fleet.machines.subtest('Lose an established PostgreSQL connection while draining an in-flight pass'):
            # Keep this lock on a separate, still connected machine. Both
            # clients have authenticated and submitted real queries before
            # unplugging control. No statement timeout or systemd kill here.
            fleet.peer.succeed(
                f'printf %s {shlex.quote(lock_script.replace("timeout 45", "timeout 120"))} >/run/block.sql',
                f'systemd-run --unit=scheduler-barrier --setenv=PATH=/run/current-system/sw/bin:/bin '
                f'--setenv=PGSERVICEFILE={DIRECTORY}/pg.conf '
                '$(command -v psql) -Xqw -v ON_ERROR_STOP=1 -d service=managed -f /run/block.sql',
            )
            fleet.machines.retry(lambda _: barrier(holder).isdecimal(), timeout=timedelta(seconds=15))

            # The VM server normally drops both sockets in ~10s (for the
            # worker partition drill). Give these two test connections a
            # longer server deadline, then restore defaults before the cut.
            # Otherwise the control backend can no longer send its result.
            def check_tcp_defaults(wanted):
                # SHOW on dba()'s Unix socket always reports 0 for these
                # settings. Read the effective values on a new TLS connection.
                query = (
                    "SELECT setting FROM pg_settings "
                    "WHERE name IN ('tcp_keepalives_idle', 'tcp_user_timeout') AND "
                    "(SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()) ORDER BY name"
                )
                got = fleet.control.succeed(
                    f'PGSERVICEFILE={DIRECTORY}/pg.conf psql -XqAtw -d service=managed -c {shlex.quote(query)}'
                ).splitlines()
                assert got == wanted, (got, wanted)

            check_tcp_defaults(['5', '10000'])
            fleet.dba_sql(
                'ALTER DATABASE managed SET tcp_keepalives_idle = 180; ALTER DATABASE managed SET tcp_user_timeout = 180000;'
            )
            check_tcp_defaults(['180', '180000'])
            # Ablate only the client bounds. Preserve credentials and TLS
            # without printing them. A normal client should still be waiting
            # after the poller disconnects, and succeed when we reconnect.
            fleet.control.succeed(
                f"umask 077; sed '/^keepalives/d; /^tcp_user_timeout=/d' {DIRECTORY}/pg.conf >/run/unbounded.conf",
                'systemd-run --unit=hold-control --setenv=PGSERVICEFILE=/run/unbounded.conf '
                '$(command -v psql) -XqAtw -o /run/control-pool-count -v ON_ERROR_STOP=1 -d "service=managed application_name=no-bounds" '
                '-c "SELECT count(*) FROM hydra_resource_reserved.pool"',
            )
            baseline = blocked + " AND application_name='no-bounds'"
            actual = blocked + " AND application_name<>'no-bounds'"
            fleet.machines.retry(lambda _: barrier(baseline).isdecimal(), timeout=timedelta(seconds=15))
            unbounded = barrier(baseline)
            fleet.control.succeed(f'systemctl start {unit}')
            fleet.machines.retry(lambda _: barrier(actual).isdecimal(), timeout=timedelta(seconds=15))
            backend = barrier(actual)
            assert backend.isdecimal() and unbounded.isdecimal() and unbounded != backend
            fleet.dba_sql('ALTER DATABASE managed RESET tcp_keepalives_idle; ALTER DATABASE managed RESET tcp_user_timeout;')
            check_tcp_defaults(['5', '10000'])
            ident = fleet.control.succeed(f'systemctl show -p InvocationID --value {unit}').strip()
            assert re.fullmatch('[0-9a-f]{32}', ident)
            fleet.control.block()
            try:
                started = time.monotonic()
                fleet.control.succeed(f'systemctl stop --no-block {unit}')
                fleet.control.wait_until_succeeds(
                    f'test "$(systemctl show -p SubState --value {unit})" = stop-sigterm', timeout=timedelta(seconds=5)
                )
                assert barrier(actual) == backend
                fleet.control.wait_until_succeeds(
                    f'test "$(systemctl is-active {unit})" = inactive', timeout=timedelta(seconds=65)
                )
                print(f'H5 connection lost during query: TERM to inactive {time.monotonic() - started:.2f}s')
                fleet.control.succeed(
                    f'test "$(systemctl show -p Result --value {unit})" = success', 'systemctl is-active hold-control'
                )
                diagnostics = fleet.control.succeed(f'journalctl _SYSTEMD_INVOCATION_ID={ident} -o cat --no-pager')
                # The process drained a *failed* pass, not a completed one.
                assert 'managed shared group:' in diagnostics and 'status 143' not in diagnostics, diagnostics
                assert barrier(baseline) == unbounded
            finally:
                fleet.control.unblock()
            try:
                fleet.control.wait_until_succeeds(
                    f'PGSERVICEFILE={DIRECTORY}/pg.conf psql -XqAtw -d service=managed '
                    '-c "SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()" | grep -Fx t',
                    timeout=timedelta(seconds=15),
                )
                assert barrier(baseline) == unbounded
            finally:
                fleet.peer.succeed('touch /run/release-lock')
            fleet.control.wait_until_succeeds(
                'test "$(systemctl is-active hold-control)" = inactive', timeout=timedelta(seconds=30)
            )
            assert barrier('SELECT count(*) FROM hydra_resource_reserved.pool') == '1'
            fleet.control.succeed('grep -Fx 1 /run/control-pool-count', 'rm /run/unbounded.conf')
            fleet.machines.retry(
                lambda _: not barrier(f'SELECT pid FROM pg_stat_activity WHERE pid IN ({backend},{unbounded})'),
                timeout=timedelta(seconds=30),
            )
            assert not fleet.launch_rows('true')


def admit_workers(fleet: Fleet, prepared: Prepared, installed: Installed) -> Admissions:
    directory_at_admission = None
    with fleet.machines.subtest("Start two systemd workers, verify their gRPC identities and refresh both routes"):
        fleet.actors = {}
        fleet.configs = {}
        for vm, claimant in fleet.workers:
            install(
                vm,
                "config",
                installed.bundle | {"record.json": prepared.saved | {"authorities": installed.authorities[::-1]}},
                reject=True,
            )
            cfg = json.loads(vm.succeed(f"cat {DIRECTORY}/worker.json"))
            assert cfg["claimant"] == claimant and cfg["port"] == fleet.worker_ports[vm.name]
            assert cfg["importAdvertisedSignatures"] and cfg["publicationCache"]
            fleet.configs[vm.name] = cfg
            for host in fleet.controls:
                write(host, vm.name, cfg)
            vm.fail("hydra-fleet-install enable")
            vm.fail("systemctl is-active hydra-worker")
            vm.succeed("systemctl start hydra-worker")
            fleet.actors[vm.name] = fleet.invocation(vm)
        assert len(set(fleet.actors.values())) == 2
        # H1 negative control: enable reopening for BOTH cases below; a
        # waitClosed caused by a disabled policy would prove nothing.
        fleet.policy(fleet.controls, reopen=True)
        for m in fleet.reconcile().values():
            assert m["routeReachable"] and m["action"] == "waitClosed", m
            assert m["admitted"] is None and m["live"] is None and m["directoryRevision"] == 0, m
        # H4: older decoders rejected omitted optional fields. This deliberately
        # exercises the defaults separately from the explicit production policy.
        compact = fleet.render("hostGroupConfig", receipt=fleet.receipts["a"], allowReopen=True)
        for member in compact["members"]:
            assert member.pop("drainRequested") is False
        write(fleet.active, "defaults", compact)
        report = fleet.active.succeed(f"timeout 40 {SCHEDULER} inspect-managed-host-group /tmp/defaults.json")
        for m in fleet.members(json.loads(report)).values():
            assert m["drainRequested"] is False and m["readyForLaunch"] is False, m
            assert {r["kind"] for r in m["blockingReasons"]} == {"gateClosed", "directoryMissing"}, m
        # The right invocation on the wrong route cannot open either gate.
        mismatch = fleet.primary.fail(fleet.register(fleet.worker1, fleet.actors[fleet.worker2.name]) + " 2>&1")
        assert "route did not confirm the expected systemd invocation" in mismatch, mismatch
        if fleet.lose_peer:
            with fleet.machines.subtest(
                'First registration through pinned operator, then read-only recovery before advertisement'
            ):
                for ctl in fleet.controls:
                    ctl.succeed('systemctl stop hydra-gateway')
                secret(fleet.admin, 'known_hosts', installed.ssm_pins, STATE_DIR)
                secret(fleet.admin, 'expected-account', '123456789012', STATE_DIR)

                # The earlier negative control deliberately enabled reopening.
                # Only the original, non-reopening policy permits this action.
                def initial_command(ctl, vm, actor):
                    return (
                        f'ssm-operator {STATE_DIR} register-initial --worker {vm.name} '
                        f'--controller {ctl.name} --invocation {actor}'
                    )

                error = fleet.admin.fail(
                    initial_command(fleet.primary, fleet.worker1, fleet.actors[fleet.worker1.name]) + ' 2>&1'
                )
                assert 'controller policy differs' in error, error
                fleet.policy(fleet.controls)
                # v2 also guards a first-ever gate. The installed timer policy
                # must not, by itself, allow even a matching initial invocation.
                disabled = fleet.primary.fail(fleet.register(fleet.worker1, fleet.actors[fleet.worker1.name]) + ' 2>&1')
                assert 'allowReopen is disabled' in disabled, disabled
                error = fleet.admin.fail(
                    initial_command(fleet.primary, fleet.worker1, fleet.actors[fleet.worker2.name]) + ' 2>&1'
                )
                assert 'worker invocation mismatch' in error, error
                assert all(m['admitted'] is None for m in fleet.inspect_group().values())
                for ctl, (vm, claimant) in zip(fleet.controls, fleet.workers, strict=True):
                    command = initial_command(ctl, vm, fleet.actors[vm.name])
                    for issued in (True, False):
                        receipt = json.loads(fleet.admin.succeed(command))
                        assert receipt == dict(
                            account='123456789012',
                            region='us-east-2',
                            instanceId=fleet.ssm_ids[vm.name],
                            claimant=claimant,
                            invocation=fleet.actors[vm.name],
                            issued=issued,
                            status='awaiting-advertisement',
                        ), receipt
                    host_group = json.loads(ctl.succeed(f'cat {DIRECTORY}/host-group.json'))
                    assert host_group == fleet.render('hostGroupConfig', receipt=fleet.receipts['a'])
                    ctl.succeed('test -z "$(find /run -maxdepth 1 -name hydra-register.\\* -print -quit)"')
                    # Independently require the packaged CLI's own idle retry.
                    fleet.registered(ctl, vm, fleet.actors[vm.name], reopened=False)
                secret(fleet.admin, 'known_hosts', prepared.pins, STATE_DIR)
        else:
            for controller, (vm, _) in zip(fleet.controls, fleet.workers, strict=True):
                fleet.registered(controller, vm, fleet.actors[vm.name])
                fleet.registered(controller, vm, fleet.actors[vm.name], reopened=False)
        # Compare exactly one competing pass per controller. A second timer
        # firing can legitimately win a later election and overwrite the first
        # result. Exercise recurring polling separately on the surviving peer.
        for host in fleet.controls:
            host.succeed("rm -f /run/host-pass.json")
        for host in fleet.controls:
            host.succeed("systemctl start --no-block hydra-host-group")
        results = []
        for host in fleet.controls:
            host.wait_until_succeeds(
                "test -s /run/host-pass.json && test $(systemctl is-active hydra-host-group) = inactive",
                timeout=timedelta(seconds=45),
            )
            results.append(json.loads(host.succeed("cat /run/host-pass.json")))
        assert sorted(r["elected"] for r in results) == [False, True], results
        winner = next(r for r in results if r["elected"])
        assert all(m["action"] == "advertise" and m["directoryUpdated"] for m in fleet.members(winner).values()), winner
        for name, m in fleet.inspect_group().items():
            assert serving(m, fleet.actors[name]) and m["directoryRevision"] == 1, m
            assert m["readyForLaunch"] is True and not m["blockingReasons"], m
        captured = {}
        if fleet.lose_peer:
            with fleet.machines.subtest("Bind real worker invocations over pinned SSH to the idle roster before any work"):
                secret(fleet.admin, "known_hosts", installed.ssm_pins, STATE_DIR)
                secret(fleet.admin, "expected-account", "123456789012", STATE_DIR)
                for vm, claimant in fleet.workers:
                    command = f"ssm-operator {STATE_DIR} admission --worker {vm.name} --controller peer"
                    binding = json.loads(fleet.admin.succeed(command))
                    assert binding['invocation'] == fleet.actors[vm.name] and binding['claimant'] == claimant
                    assert binding['instanceId'] == fleet.ssm_ids[vm.name]
                    captured[vm.name] = binding
                directory_at_admission = json.loads(fleet.dba('timeout 15 simulate-drain routes'))
                secret(fleet.admin, "known_hosts", prepared.pins, STATE_DIR)
        for host in fleet.controls:
            host.succeed("systemctl start hydra-planner hydra-gateway")
            host.wait_until_succeeds("curl -fsS http://localhost:8080/api/v1/ready | jq -e .ready", timeout=timedelta(seconds=45))

    return Admissions(captured=captured, directory_at_admission=directory_at_admission)


def overlap(fleet: Fleet, prepared: Prepared, installed: Installed, admissions: Admissions) -> InitialBuilds:
    with fleet.machines.subtest("Give HiGHS two simultaneous requests and verify real overlapping Nix builds"):
        redo_delivery = None
        if not fleet.db_nodes and not fleet.lose_peer:
            with fleet.machines.subtest('Accept a fresh queue trigger then lose the entire batch acknowledgement'):
                first, redo_delivery = fleet.queued_trigger()
                fleet.runs = {'a': first, 'b': DemoRun(fleet.gateway, 'b', 'probe-b', force=True)}
        elif fleet.boundaries:
            with fleet.machines.subtest("Lose one trigger response and retain the other before writer loss"):
                fleet.runs = before_reconciliation(fleet)
        else:
            fleet.runs = {lane: DemoRun(fleet.mixed_delivery, lane, f"probe-{lane}", force=True) for lane in fleet.lanes}
        assert [fleet.runs[lane].run_id for lane in fleet.lanes] == [1, 1001]
        if fleet.boundaries or not fleet.db_nodes:
            with fleet.machines.subtest('Accepted triggers are not settled even before either ledger holds a grant'):
                fleet.admin.succeed(OPERATOR_CMD + 'verify-released')
                result = fleet.admin.fail(OPERATOR_CMD + 'verify-settled 2>&1')
                assert 'accepted triggers and successful evaluations differ: a' in result, result
        for lane in fleet.lanes:
            for host in fleet.controls:
                host.succeed(f"systemctl start hydra-reconcile-{lane}")
            write(fleet.primary, "receipt", fleet.receipts[lane] | {"trustDirectSuccess": True})
            fleet.primary.wait_until_succeeds(
                f"{RECONCILER} /tmp/receipt.json probe-{lane} | grep -qx transferred", timeout=timedelta(seconds=60)
            )
        if fleet.boundaries:
            stop_staging(fleet)
        for host in fleet.controls:
            host.succeed("systemctl start hydra-scheduler")
        fleet.machines.retry(
            lambda _: any(
                host.execute("journalctl -u hydra-planner -o cat | grep -F '\"selected\":2'")[0] == 0 for host in fleet.controls
            ),
            timeout=timedelta(seconds=60),
        )

        if fleet.boundaries:
            with fleet.machines.subtest("Lose the writer after both placements but before either launch claim"):
                reservations = before_claim(fleet)

        def overlapping(last):
            if all(vm.execute(BUSY)[0] == 0 for vm, _ in fleet.workers):
                return True
            if last:
                for vm, _ in fleet.workers:
                    print(vm.succeed("journalctl -b -u 'hydra-*.service' -o cat --no-pager | tail -20"))
                print(fleet.primary.succeed("journalctl -u hydra-scheduler --no-pager | tail -25"))
            return False

        fleet.machines.retry(overlapping, timeout=timedelta(seconds=90))
        if fleet.boundaries:
            current = sorted(fleet.launch_rows('true'))
            assert [r[:4] for r in current] == [r[:4] for r in reservations], current
            assert all(r[4:6] == ['t', 'claimed'] for r in current), current
            confirm_alternate_imports(fleet)
        with fleet.machines.subtest("Verify and reinstall all six roles without interrupting active builds"):
            snapshot = fleet.observe()
            assert fleet.plan("installation", saved=prepared.saved, live=snapshot, keys=prepared.keys) == prepared.saved

            def role_id(vm):
                unit = (
                    "hydra-gateway" if vm in fleet.controls else ("hydra-worker" if vm.name in fleet.hosts else "hydra-evaluator")
                )
                return vm.succeed(f"systemctl show {unit} -p InvocationID --value").strip()

            active_ids = {vm.name: role_id(vm) for vm in fleet.applications}
            assert all(len(value) == 32 for value in active_ids.values())
            fleet.admin.succeed(OPERATOR_CMD + "checkpoint", OPERATOR_CMD + "preflight", OPERATOR_CMD + "reinstall")
            audit_balances(fleet, 'managed', unfinished=2, held=2)
            progress_backup = fleet.admin.succeed(f"cat {STATE_DIR}/progress.json")
            facts = json.loads(progress_backup)["facts"]
            assert all(facts.values()) and len(facts["source_a"]) == len(facts["source_b"]) == 1
            assert {vm.name: role_id(vm) for vm in fleet.applications} == active_ids
            for vm, _ in fleet.workers:
                assert fleet.invocation(vm) == fleet.actors[vm.name]
                vm.succeed(BUSY)
        refusal = fleet.primary.fail(fleet.register(fleet.worker1, fleet.actors[fleet.worker1.name]) + ' 2>&1')
        assert 'cannot register worker on a held warm slot' in refusal, refusal
        held(fleet.inspect_group()[fleet.worker1.name], fleet.actors[fleet.worker1.name])
        fleet.policy(fleet.controls, ["worker-a", "worker-b"])
        refusal = fleet.primary.fail(fleet.register(fleet.worker1, fleet.actors[fleet.worker1.name]) + ' 2>&1')
        assert 'cannot register worker while drainRequested' in refusal, refusal
        for name, m in fleet.reconcile().items():
            held(m, fleet.actors[name])
            assert m["drainRequested"] and m["live"] == fleet.actors[name], m
        with fleet.machines.subtest("A missing route is not evidence of termination"):
            actor = fleet.actors[fleet.worker1.name]
            fleet.worker1.block()
            try:
                # The driver still sees the builder, but the controller cannot
                # reach it on the data network. Neither event permits a drain.
                isolated = fleet.reconcile()[fleet.worker1.name]
                held(isolated, actor)
                assert not isolated["routeReachable"] and isolated["live"] is None, isolated
                fleet.primary.fail(f"timeout 3 bash -c 'exec 3<>/dev/tcp/worker1/{fleet.worker_ports[fleet.worker1.name]}'")
                fleet.worker1.succeed(BUSY)
                isolated_report = fleet.inspect_report()
                held(fleet.members(isolated_report)[fleet.worker1.name], actor)
                if fleet.lose_peer:
                    # Same absence of a live gRPC route as after exit. There is
                    # still a real QEMU process. Feed this *running* observation
                    # to the simulated provider, never a termination token.
                    assert fleet.worker1.process is not None and fleet.worker1.process.poll() is None
                    write(
                        fleet.admin,
                        'provider',
                        dict(
                            binding=admissions.captured[fleet.worker1.name],
                            inspection=isolated_report,
                            instance=fleet.ssm_ids[fleet.worker1.name],
                            state='running',
                        ),
                    )
                    assert fleet.admin.succeed('simulate-ec2 < /tmp/provider.json').strip() == 'running: termination refused'
                    fleet.worker1.succeed(BUSY)
            finally:
                fleet.worker1.unblock()
            fleet.machines.retry(
                lambda _: fleet.inspect_group()[fleet.worker1.name]["live"] == actor, timeout=timedelta(seconds=30)
            )
            assert fleet.invocation(fleet.worker1) == actor

        # Do not reconfigure worker trust or input URLs after the crash.
        for vm, _ in fleet.workers:
            vm.succeed(BUSY)
        fleet.infra.succeed(f"garage bucket deny {fleet.garage_bucket} --key publisher --write")
        if fleet.db_nodes and not fleet.boundaries:
            with fleet.machines.subtest("Crash the named writer during both builds and prove their exact grants survive"):
                failure = crash_writer(fleet, while_building=True)
        if fleet.lose_peer:
            with fleet.machines.subtest('Roll a compatible controller generation with two charged assignments'):
                original_rows = sorted(fleet.launch_rows('true'))
                assert len(original_rows) == 2 and all(x[4:6] == ['t', 'claimed'] for x in original_rows)
                current = fleet.control.succeed('readlink -f /run/current-system').strip()
                generation = current + '/specialisation/cadence'
                fleet.control.succeed(f'test -x {generation}/bin/switch-to-configuration')
                remote_id = role_id(fleet.peer)
                schedule = f'{DIRECTORY}/shared-schedule.json'
                for host in fleet.controls:
                    host.succeed(f'jq -e ".interval == 1000" {schedule}')
                # Quiesce only this control. The peer must keep serving without
                # waiting for its partner to come back. No worker gates touched.
                fleet.control.succeed('systemctl stop hydra-fleet.target hydra-host-group.timer hydra-fleet-config.service')
                fleet.control.fail('systemctl is-active hydra-scheduler hydra-gateway')
                fleet.peer.succeed('hydra-fleet-ready')
                for lane in fleet.lanes:
                    remote = DemoRun(
                        lambda path, payload: request_from(fleet.peer, path, payload),
                        lane,
                        fleet.runs[lane].trigger_id,
                        force=True,
                        expect_replay=True,
                    )
                    assert (remote.run_id, remote.epoch) == (fleet.runs[lane].run_id, fleet.runs[lane].epoch)
                # Only the disposable test guest runs this command. Test, not boot:
                # its later clean replacement returns to the base generation.
                fleet.control.succeed(f'{generation}/bin/switch-to-configuration test >&2')
                assert fleet.control.succeed('readlink -f /run/current-system').strip() != current
                fleet.admin.succeed(OPERATOR_CMD + 'preflight', OPERATOR_CMD + 'reinstall', OPERATOR_CMD + 'verify')
                fleet.control.succeed(f'jq -e ".interval == 1700" {schedule}', 'hydra-fleet-ready')
                fleet.peer.succeed(f'jq -e ".interval == 1000" {schedule}', 'hydra-fleet-ready')
                assert role_id(fleet.peer) == remote_id and role_id(fleet.control) != active_ids['control']
                assert fleet.admin.succeed(f'cat {STATE_DIR}/progress.json') == progress_backup
                assert sorted(fleet.launch_rows('true')) == original_rows
                for vm, _ in fleet.workers:
                    assert fleet.invocation(vm) == fleet.actors[vm.name]
            fleet.primary, fleet.backup = fleet.peer, fleet.control
        with fleet.machines.subtest(f"Lose {fleet.primary.name}, leaving only {fleet.backup.name} for control and signed inputs"):
            process = fleet.primary.process
            assert process is not None and process.poll() is None
            fleet.primary.crash()
            assert process.poll() is not None
            fleet.active = fleet.backup
            for vm, _ in fleet.workers:
                vm.wait_until_succeeds(f"curl -fsS {fleet.staging_url}/nix-cache-info", timeout=timedelta(seconds=30))
        with fleet.machines.subtest("Local Nix success cannot settle a build while publication is refused"):
            # Do not count the earlier read-only probe from localhost. Require an
            # attempted cache write from each worker, not just a disabled key.
            for vm, _ in fleet.workers:
                ip = fleet.infra.succeed(f"getent ahostsv4 {vm.name} | head -1 | cut -d' ' -f1").strip()
                assert ip and ip != "127.0.0.1"
                if fleet.boundaries:
                    denied_put = (
                        "journalctl -u cache-relay -o cat | "
                        f"grep -F 'forwarded 403 {ip} PUT /{fleet.garage_bucket}/nix-cache-info'"
                    )
                else:
                    denied_put = (
                        "journalctl -u garage -o cat | grep -F 'error 403 Forbidden' | "
                        f"grep -F 'response to {ip}:' | grep -F 'PUT /{fleet.garage_bucket}/nix-cache-info'"
                    )
                fleet.infra.wait_until_succeeds(denied_put, timeout=timedelta(seconds=120))
                vm.succeed(f"test -e {fleet.outputs['a']} || test -e {fleet.outputs['b']}")
            if fleet.boundaries:
                with fleet.machines.subtest("Lose the writer with both cache publications refused and both grants charged"):
                    failure = crash_writer(fleet, while_building=False)
            for name, m in fleet.reconcile().items():
                held(m, fleet.actors[name])
            for run in fleet.runs.values():
                state = run.read()
                assert state["evaluation"]["status"] == "succeeded", state
                assert state["status"] != "succeeded" and not any(b["status"] == "succeeded" for b in state["builds"]), state
            with fleet.machines.subtest("Rebuild every controller and the operator on empty disks while publication is blocked"):
                charged = sorted(fleet.launch_rows("s.held"))
                assert len(charged) == 2 and {r[6] for r in charged} == set(fleet.actors.values()), charged
                assert all(r[2] == "0" and r[4:6] == ["t", "claimed"] for r in charged), charged
                fleet.admin.shutdown()
                last_controller = fleet.backup.process
                assert last_controller is not None and last_controller.poll() is None
                fleet.backup.crash()
                assert last_controller.poll() is not None and process.poll() is not None
                assert sorted(fleet.launch_rows("s.held")) == charged
                for vm, _ in fleet.workers:
                    assert fleet.invocation(vm) == fleet.actors[vm.name]
                    vm.wait_until_fails(
                        f"curl -fsS --max-time 2 {fleet.staging_url}/nix-cache-info", timeout=timedelta(seconds=25)
                    )
                for host in fleet.controls:
                    # No QEMU process still holds the old controller disk. Require
                    # *both* a fresh host key and no installation or staging data.
                    disk = host.state_dir / "controller.qcow2"
                    assert disk.is_file() and not disk.is_symlink()
                    disk.unlink()
                    host.start()
                for host in fleet.controls:
                    host.wait_for_unit("multi-user.target")
                    host.succeed(
                        "test ! -e /var/lib/hydra-fleet-install/config",
                        "test ! -e /var/lib/hydra-fleet-install/credentials",
                        "test ! -e /var/lib/staging/nix-cache-info",
                    )
                    host.fail("systemctl is-active hydra-gateway")
                old_keys = prepared.host_keys.copy()
                new_pins = connect_operator(fleet, fleet.controls, prepared.host_keys)
                assert all(old_keys[h.name] != prepared.host_keys[h.name] for h in fleet.controls)
                # No operator disk, controller checkpoints, artifact signer,
                # publisher credential, worker or evaluator SSH access needed.
                restored = {
                    name: value
                    for name, value in prepared.operator_inputs.items()
                    if name in ("ca.pem", "password-control") or name.startswith("staging-")
                }
                restored["observer-password"] = installed.observer_password
                restore_inputs(fleet, restored, prepared.pins, prepared.keys)
                for absent in (
                    "inputs/artifacts",
                    "inputs/password-worker",
                    "inputs/password-eval-a",
                    "inputs/password-eval-b",
                    "inputs/garage",
                    "admin-password",
                    "pending.json",
                ):
                    fleet.admin.succeed(f"test ! -e {STATE_DIR}/{absent}")
                secret(fleet.admin, "completed.json", json.dumps(installed.completed), STATE_DIR)
                secret(fleet.admin, "progress.json", progress_backup, STATE_DIR)
                restore = OPERATOR_CMD + "restore-controllers"
                # Old SSH keys, foreign histories, a stale roster and a missing
                # staging key must all fail before any role is installed.
                assert "Host key verification failed" in fleet.admin.fail(restore + " 2>&1")
                secret(fleet.admin, "known_hosts", new_pins, STATE_DIR)
                writer_tunnel(fleet, fleet.control)
                secret(
                    fleet.admin,
                    "completed.json",
                    json.dumps(installed.completed | {"record": installed.foreign_installation}),
                    STATE_DIR,
                )
                fleet.admin.fail(restore)
                secret(fleet.admin, "completed.json", json.dumps(installed.completed | {"roster": []}), STATE_DIR)
                assert "roster checkpoint mismatch" in fleet.admin.fail(restore + " 2>&1")
                with fleet.machines.subtest('Reject duplicate roster fields before either controller is installed'):
                    ambiguous = '{"roster":[],' + json.dumps(installed.completed)[1:]
                    assert json.loads(ambiguous) == installed.completed
                    secret(fleet.admin, "completed.json", ambiguous, STATE_DIR)
                    assert 'operator failed (ValueError)' in fleet.admin.fail(restore + ' 2>&1')
                    for host in fleet.controls:
                        host.succeed('test ! -e /var/lib/hydra-fleet-install/credentials')
                secret(fleet.admin, "completed.json", json.dumps(installed.completed), STATE_DIR)
                fleet.admin.succeed(f"mv {STATE_DIR}/inputs/staging-peer {STATE_DIR}/offline")
                fleet.admin.fail(restore)
                fleet.admin.succeed(f"mv {STATE_DIR}/offline {STATE_DIR}/inputs/staging-peer")
                for host in fleet.controls:
                    host.succeed("test ! -e /var/lib/hydra-fleet-install/credentials")
                fleet.admin.succeed(restore, OPERATOR_CMD + "verify")
                for host in fleet.controls:
                    host.succeed(
                        "test ! -e /var/lib/hydra-fleet-install/setup-a",
                        "test ! -e /var/lib/hydra-fleet-install/roster",
                        f"curl -fsS http://localhost:{fleet.staging_port}/nix-cache-info",
                    )
                    host.wait_for_unit("hydra-host-group.timer", timeout=timedelta(seconds=30))
                    host.succeed("systemctl stop hydra-host-group.timer")
                    host.wait_until_succeeds("test $(systemctl is-active hydra-host-group) = inactive")
                    fleet.active = host
                    assert (
                        fleet.plan("installation", saved=prepared.saved, live=fleet.observe(), keys=prepared.keys)
                        == prepared.saved
                    )
                    for run in fleet.runs.values():
                        assert run.read()["status"] != "succeeded"
                    for name, m in fleet.inspect_group().items():
                        held(m, fleet.actors[name])
                        assert m["directoryRevision"] == 1 and m["live"] == fleet.actors[name], m
                assert sorted(fleet.launch_rows("s.held")) == charged
                # Return to a single surviving controller. Only re-create the
                # test-only gate's checked client configs, never an admission.
                reconstructed = fleet.primary.process
                assert reconstructed is not None and reconstructed.poll() is None
                if fleet.boundaries:
                    with fleet.machines.subtest('Lose the restored controller holding a row lock against the next host election'):
                        strand_election_lock(fleet, fleet.primary, fleet.backup, charged)
                else:
                    fleet.primary.crash()
                assert reconstructed.poll() is not None
                fleet.active = fleet.backup
                if fleet.db_nodes:
                    # --controller selects the renderer. The operator's independent
                    # metadata reads still need a live, pinned TLS route.
                    writer_tunnel(fleet, fleet.active)
                    fleet.admin.succeed(OPERATOR_CMD + f'verify --controller {fleet.active.name}')
                for vm, _ in fleet.workers:
                    assert fleet.invocation(vm) == fleet.actors[vm.name]
                    write(fleet.active, vm.name, fleet.configs[vm.name])
                for name, m in fleet.reconcile().items():
                    held(m, fleet.actors[name])
            if fleet.boundaries:
                with fleet.machines.subtest(
                    "Lose the acknowledgements of both successful cache advertisements before settlement"
                ):
                    accepted_objects = lose_cache_acknowledgements(fleet, charged)
            else:
                fleet.infra.succeed(f"garage bucket allow {fleet.garage_bucket} --key publisher --write")
        # No new trigger, operator-side publish or worker restart may be needed.
        for lane, run in fleet.runs.items():
            output = run.wait(120)
            assert output == fleet.outputs[lane]
            run.replay()
        if fleet.boundaries:
            for info, accepted in accepted_objects.items():
                assert fleet.infra.succeed(f"hydra-k3s-garage read-receiver {info}") == accepted
        with fleet.machines.subtest("Replay direct and Lambda deliveries through the surviving gateway"):
            if redo_delivery is not None:
                with fleet.machines.subtest('Redeliver the lost batch and isolate two dead letters after controller loss'):
                    redo_delivery()
            for run in fleet.runs.values():
                path = run.base + "/trigger"
                same = record(run.payload)
                bad = {"messageId": "invalid", "body": "{}"}
                changed = dict(run.payload, force=not run.payload["force"])
                conflict = dict(record(changed), messageId="conflict")
                status = fleet.active.succeed(
                    shlex.join(
                        [
                            "curl",
                            "-sS",
                            "--max-time",
                            "10",
                            "-w",
                            "%{http_code}",
                            "-o",
                            "/run/conflict.json",
                            "--json",
                            json.dumps(changed),
                            "http://localhost:8080" + path,
                        ]
                    )
                )
                assert (
                    status.strip() == "409"
                    and json.loads(fleet.active.succeed("cat /run/conflict.json"))["code"] == "trigger_conflict"
                )
                batch = [bad, conflict, dict(same, messageId="late-retry")]
                assert fleet.deliver_batch(path, batch, run.run_id) == {'invalid', 'conflict'}
                run.replay()
                receipt = fleet.deliver(path, same)
                assert receipt["replayed"] is True and receipt["runId"] == run.run_id, receipt
                history = fleet.gateway(run.base + "/runs", None)
                assert [(r["epoch"], r["id"]) for r in history["runs"]] == [(run.epoch, run.run_id)], history
        physical = {}
        operations = {slot['claimant']: int(slot['operation']) for slot in fleet.slots.values()}
        observed = []
        for vm, claimant in fleet.workers:
            assert fleet.invocation(vm) == fleet.actors[vm.name]
            result = vm.succeed(f"cat {' '.join(fleet.outputs.values())} 2>/dev/null || :").strip()
            observed.append(result)
            [bound] = [row for row in charged if row[6] == fleet.actors[vm.name]]
            physical[fleet.runs[result].run_id, 0] = ObservedGrant(
                int(bound[0]), operations[claimant], int(claimant), fleet.actors[vm.name]
            )
        assert sorted(observed) == fleet.lanes, observed
        if fleet.db_nodes:
            with fleet.machines.subtest("Rejoin the old writer only after both original claims have settled"):
                rejoin_writer(fleet, *failure)

    return InitialBuilds(charged=charged, reconstructed=reconstructed, operations=operations, physical=physical)


def recover_losses(fleet: Fleet, prepared: Prepared, admissions: Admissions, builds: InitialBuilds, expected_args) -> Settlement:
    before_loss = list(fleet.runs.values())
    unused_id = None
    if fleet.lose_peer:
        with fleet.machines.subtest("Retire an unused grant, return the delayed manager first and execute only the replacement"):
            unused_run = delayed_dispatch(fleet, builds)
            before_loss.append(unused_run)
            unused_id = unused_run.run_id

    # Exercise both directions on existing installations. Fix the intended
    # victim and standby before the new trigger; do not infer them from a grant.
    reverse_hosts = not (fleet.lose_peer or fleet.boundaries)
    if reverse_hosts:
        failed_host, failed_slot, failed_id = fleet.worker1, 'worker-a', '19'
        fallback_host, fallback_slot, fallback_id = fleet.worker2, 'worker-b', '20'
    else:
        failed_host, failed_slot, failed_id = fleet.worker2, 'worker-b', '20'
        fallback_host, fallback_slot, fallback_id = fleet.worker1, 'worker-a', '19'
    assert builds.operations == {'19': 81, '20': 82}
    for vm, slot_name, who in ((failed_host, failed_slot, failed_id), (fallback_host, fallback_slot, fallback_id)):
        assert fleet.endpoints['workers'][slot_name]['host'] == vm.name
        assert fleet.slots[slot_name]['claimant'] == fleet.configs[vm.name]['claimant'] == who

    with fleet.machines.subtest("Crash an executing systemd host; replan only with positive termination evidence"):
        # Reserve the other idle worker for fallback. Keep its gRPC endpoint up.
        print(f'Charged host loss: {failed_host.name}/{failed_id} -> {fallback_host.name}/{fallback_id}', flush=True)
        fleet.policy([fleet.active], [fallback_slot])
        assert fleet.reconcile()[fallback_host.name]["closed"]
        for vm in fleet.evaluators.values():
            vm.succeed(f"cp {SOURCES}/interrupted.nix {SOURCES}/b.nix")
        lost = DemoRun(fleet.gateway, "b", "systemd-host-loss", force=True)
        failed_host.wait_until_succeeds(BUSY, timeout=timedelta(seconds=90))
        dead, survivor = fleet.actors[failed_host.name], fleet.actors[fallback_host.name]
        original = fleet.launch_rows("s.held")
        assert len(original) == 1 and original[0][2:] == ["0", failed_id, "t", "claimed", dead, ""], original
        request, generation = original[0][:2]
        where = f"g.request_id={int(request)} AND g.generation={int(generation)}"
        boot = failed_host.succeed("cat /proc/sys/kernel/random/boot_id").strip()
        proc = failed_host.process
        assert proc is not None and proc.poll() is None and fleet.invocation(failed_host) == dead
        failed_host.succeed(BUSY)
        failed_host.crash()
        # QEMU's monitor quit waits for process exit. Loss of the route alone
        # would NOT establish this (see the earlier partition).
        assert proc.poll() is not None
        proof = f"qemu-exit-{proc.pid}"
        # The directory knows the original survivor. Keep reopening disabled
        # first, then change only this policy. No test gate for this transition.
        fleet.policy([fleet.active], [failed_slot])
        blocked = fleet.reconcile()
        held(blocked[failed_host.name], dead)
        standby = blocked[fallback_host.name]
        assert standby["action"] == "waitClosed" and standby["admitted"] is None, standby
        assert standby["live"] == standby["directoryWorker"] == survivor, standby
        fleet.policy([fleet.active], [failed_slot], reopen=True)
        resumed = fleet.reconcile()
        held(resumed[failed_host.name], dead)
        assert resumed[fallback_host.name]["reopened"], resumed
        assert serving(fleet.inspect_group()[fallback_host.name], survivor)
        cmd = f"{SCHEDULER} replan-lost-managed-warm-group {DIRECTORY}/lane-b-schedule.json {lost.trigger_id} {failed_id}"
        for args, reason in [
            (f"{dead} {fallback_id} --host-termination qemu {boot} timeout", "invalid termination proof"),
            (f"{dead} {fallback_id} --termination-evidence host-terminated:qemu:{boot}:{survivor}:{proof}", "actor mismatch"),
            (f"{survivor} {fallback_id} --host-termination qemu {boot} {proof}", "different worker instance"),
        ]:
            refusal = fleet.active.fail(f"{cmd} {args} 2>&1")
            assert reason in refusal, refusal
            assert fleet.launch_rows(where) == original
        if fleet.lose_peer:
            with fleet.machines.subtest(
                'Check the retained binding against the new controller and a simulated provider after QEMU exit'
            ):
                assert proc.poll() is not None
                write(
                    fleet.admin,
                    'provider',
                    dict(
                        binding=admissions.captured[failed_host.name],
                        inspection=fleet.inspect_report(),
                        instance=fleet.ssm_ids[failed_host.name],
                        state='terminated',
                    ),
                )
                proof_read = json.loads(fleet.admin.succeed('simulate-ec2 < /tmp/provider.json'))
                assert proof_read == dict(
                    account='123456789012',
                    region='us-east-2',
                    instanceId=fleet.ssm_ids[failed_host.name],
                    state='terminated',
                    requestId='qemu-stub',
                    invocation=dead,
                    claimant=failed_id,
                )
                # A claimant-level hold is not the exact assignment. Check the
                # entire live set separately. QEMU, not the stub, supplies proof.
                assert fleet.launch_rows('s.held') == original
        verified = f"{cmd} {dead} {fallback_id} --host-termination qemu {boot} {proof}"
        replanned = json.loads(fleet.active.succeed(verified))
        assert replanned == {
            "action": "replanned",
            "assignment": 1,
            "claimant": fallback_id,
            "operation": str(builds.operations[fallback_id]),
        }, replanned
        fallback_host.wait_until_succeeds(BUSY, timeout=timedelta(seconds=90))
        evidence = f"host-terminated:qemu:{boot}:{dead}:{proof}"
        retired = [request, generation, "0", failed_id, "f", "retired-claimed", dead, evidence]
        expected = [retired, [request, generation, "1", fallback_id, "t", "claimed", survivor, ""]]
        assert fleet.launch_rows(where) == expected, fleet.launch_rows(where)
        # A late result on the retired assignment must be rejected by the
        # completion store itself, not just by the CLI's replan preflight.
        late = f"timeout 60 gate /tmp/{failed_host.name}.json late {request} {generation} 0"
        fleet.active.succeed(late)
        refusal = fleet.active.fail(verified + " 2>&1")
        assert "not a pending held assignment" in refusal, refusal
        assert fleet.launch_rows(where) == expected
        assert fleet.reconcile()[failed_host.name]["closed"]
        assert lost.wait(150) == fleet.outputs["interrupted"]
        lost.replay()
        fleet.active.succeed(late)
        fallback_host.succeed(f"test $(cat {fleet.outputs['interrupted']}) = interrupted")
        assert fleet.launch_rows(where)[0] == retired and not fleet.launch_rows("s.held")

    with fleet.machines.subtest("Drain the survivor, replace it without a disk and reject its stale invocation"):
        fleet.policy([fleet.active], ["worker-a", "worker-b"])
        assert fleet.reconcile()[fallback_host.name]["closed"]
        if fleet.lose_peer:
            with fleet.machines.subtest("Elect a lab controller, refuse unverified drains and hold one scale-in intent"):
                # The operator backup covered only the first two source rows.
                fleet.admin.succeed(OPERATOR_CMD + f'verify-released --controller {fleet.active.name}')
                result = fleet.admin.fail(OPERATOR_CMD + f'verify-settled --controller {fleet.active.name} 2>&1')
                assert 'unwitnessed trigger registrations:' in result, result
                fleet.admin.succeed(OPERATOR_CMD + f'checkpoint --controller {fleet.active.name}')
                audit_balances(fleet)
                assert len(before_loss) == 3 and not fleet.launch_rows('s.held')
                retiree = fallback_host.process
                assert retiree is not None and retiree.poll() is None and fleet.invocation(fallback_host) == survivor
                # These are real pinned admissions and the current closed routes.
                # Only a separate scratch database and fake group receive writes.
                fleet.dba('createdb capacity_lab')
                observation = dict(
                    binding=admissions.captured[fallback_host.name],
                    routes=admissions.directory_at_admission,
                    closed=fleet.inspect_report(),
                    identity={k: fleet.configs[fallback_host.name][k] for k in ('history', 'wireHistory', 'pool', 'scope')},
                    held=[[row[3], str(builds.operations[row[3]])] for row in builds.charged],
                    slots={
                        who: dict(
                            host=vm.name, port=fleet.worker_ports[vm.name], operation=str(builds.operations[who]), pool='steady'
                        )
                        for vm, who in fleet.workers
                    },
                    runs=[r.run_id for r in (*before_loss, lost)],
                )

                def simulate_drain(value):
                    return json.loads(fleet.dba("timeout 20 simulate-drain <<'END'\n" + json.dumps(value) + "\nEND"))

                gone = fleet.members(observation['closed'])[failed_host.name]
                assert proc.poll() is not None and gone['routeReachable'] is False and gone['live'] is None, gone
                snapshot = simulate_drain(observation)
                ack = snapshot['ack']
                assert (
                    ack['command']['instanceId'] == fleet.ssm_ids[fallback_host.name] and ack['command']['invocation'] == survivor
                )
                assert retiree.poll() is None and fleet.invocation(fallback_host) == survivor
        fallback_host.shutdown()
        if fleet.lose_peer:
            with fleet.machines.subtest(
                "Require the original scale-in effect across election, without a second provider command"
            ):
                assert retiree.poll() is not None
                result = simulate_drain(observation | snapshot)
                assert result['state'] == 'terminated' and result['instanceId'] == fleet.ssm_ids[fallback_host.name]
                print(
                    'Simulated scale-in 1 -> 2 -> 1; one named decrease across takeover after QEMU exit:',
                    result['instanceId'],
                    survivor,
                )
        fallback_host.start()
        fallback_host.wait_for_unit("multi-user.target")
        fallback_host.succeed("test ! -e /var/lib/execution")
        prepare_worker(fleet, prepared.operator_inputs, fallback_host)
        install(fallback_host, "config", {"record.json": prepared.saved, "live.json": fleet.observe()})
        fallback_host.succeed("systemctl start hydra-worker")
        replacement = fleet.invocation(fallback_host)
        assert fleet.actors[fallback_host.name] != replacement
        # Test the stale identity on an eligible slot. A refusal because the
        # slot was still draining would not exercise the identity challenge.
        fleet.policy([fleet.active], [failed_slot], reopen=True)
        empty = fleet.reconcile()[fallback_host.name]
        assert not empty["drainRequested"] and not empty["held"], empty
        assert empty["routeReachable"] and empty["directoryWorker"] == survivor, empty
        assert empty["action"] == "waitClosed" and empty["live"] is None and empty["admitted"] is None, empty
        stale = fleet.active.fail(fleet.register(fallback_host, fleet.actors[fallback_host.name]) + " 2>&1")
        assert "route did not confirm the expected systemd invocation" in stale, stale
        unchanged = fleet.inspect_group()[fallback_host.name]
        assert unchanged["admitted"] is None and unchanged["directoryWorker"] == survivor, unchanged
        assert unchanged["directoryRevision"] == empty["directoryRevision"] == 1, unchanged
        directory_floor = ""
        if not fleet.db_nodes and not fleet.lose_peer:
            clone_database(fleet, "managed", "earlier_managed")
            with fleet.machines.subtest("Reject changed winning work and a jointly changed native result on a restored copy"):
                contrast_winning_work(fleet, lost)
        fleet.registered(fleet.active, fallback_host, replacement, advertise=True)
        fleet.active.succeed("systemctl start hydra-host-group.timer")
        fleet.machines.retry(
            lambda _: serving(fleet.inspect_group()[fallback_host.name], replacement), timeout=timedelta(seconds=45)
        )
        refreshed = fleet.inspect_group()
        assert refreshed[fallback_host.name]["directoryRevision"] == 2, refreshed
        assert refreshed[failed_host.name]["admitted"] is None, refreshed
        if not fleet.db_nodes and not fleet.lose_peer:
            fleet.admin.succeed(OPERATOR_CMD + "checkpoint --controller peer")
            directory_floor = fleet.admin.succeed(f"cat {STATE_DIR}/progress.json")
            routes = json.loads(directory_floor)["facts"]["directory"]
            assert len(routes) == 2 and any(entry[0] == "2" for entry in routes.values())

    with fleet.machines.subtest("Recover signed outputs on a separate read-only machine without either original worker"):
        # Only grant SELECT on existing Hydra tables. This observer does not
        # inherit the control role and cannot connect to the evaluator journals.
        sql = [f"CREATE ROLE hydra_receiver LOGIN PASSWORD '{fleet.receiver_password}';"]
        for db in fleet.receiver_databases:
            sql.extend(
                [
                    f"GRANT CONNECT ON DATABASE {db} TO hydra_receiver;",
                    rf"\connect {db}",
                    "SELECT format('GRANT USAGE ON SCHEMA %I TO hydra_receiver; "
                    "GRANT SELECT ON ALL TABLES IN SCHEMA %I TO hydra_receiver;', nspname, nspname) "
                    "FROM pg_namespace WHERE starts_with(nspname, 'hydra_')",
                    r"\gexec",
                ]
            )
        fleet.dba_sql("\n".join(sql))
        fleet.receiver.start()
        fleet.receiver.wait_for_unit("multi-user.target")
        secret(fleet.receiver, "aws", prepared.recv_creds)
        fleet.receiver.succeed(f"ln -s /etc/hydra-receiver.conf {DIRECTORY}/pg.conf")
        check_db = "PGSERVICEFILE=/etc/hydra-receiver.conf psql -XAt -v ON_ERROR_STOP=1 -d service=managed -c "
        fleet.receiver.succeed(check_db + "'SELECT count(*) FROM hydra_resource_reserved.launches'")
        denied = fleet.receiver.fail(check_db + "'DELETE FROM hydra_resource_reserved.launches WHERE false' 2>&1")
        assert "permission denied" in denied, denied
        earlier = [*before_loss, lost]
        for run in earlier:
            run.recover(partial(recover, fleet))
        if not fleet.db_nodes:
            audit_balances(fleet)

    with fleet.machines.subtest("Lose the primary evaluator after a committed report and realize on the replacement worker"):
        before = {lane: initial_reports(fleet.writer_node, lane, patroni=bool(fleet.db_nodes)) for lane in fleet.lanes}
        # The receiver retains the earlier outputs. Use a fresh job on
        # the successor. In the charged-build promotion drill only, let the
        # original finish later with a conflicting derivation for that job.
        # In the opposite-controller drill lose B after its earlier host-loss
        # job. Its successor consumes B's attached ledger capacity, not A's.
        loss_lane = "b" if fleet.lose_peer else "a"
        origin = fleet.evaluators[loss_lane]
        delayed = bool(fleet.db_nodes) and not fleet.boundaries
        resume_original = None
        for vm in fleet.evaluators.values():
            job = 'interrupted' if delayed and vm is origin else 'resumed'
            source = rescue_source(f"{SOURCES}/{job}.nix")
            vm.succeed("printf %s " + shlex.quote(source) + f" > {SOURCES}/{loss_lane}.nix")
        origin.succeed("touch /tmp/slow-eval-a")
        fallback_host.succeed(f"test ! -e {fleet.drvs['resumed']}")
        fleet.active.fail(staged(fleet.active, fleet.narinfo('resumed')))
        loss = DemoRun(fleet.gateway, loss_lane, "systemd-eval-loss", force=True)
        assert loss.run_id not in {r.run_id for r in earlier}

        def recorded(table, condition=""):
            query = f"SELECT count(*) FROM hydra_resource_reserved.{table} WHERE request_id={loss.run_id} {condition}"
            cmd = f"psql -XAt -d ledger_{loss_lane} -c " + shlex.quote(query)
            return fleet.dba(cmd).strip() == "1"

        fleet.machines.retry(
            lambda _: recorded("report_cursor", "AND frontier >= 1 AND total IS NULL"), timeout=timedelta(seconds=60)
        )
        original_evaluator = evaluator_identity(fleet, origin, loss)
        if fleet.lose_peer:
            # Match the actual parent after the ledger advanced, not just a
            # configuration or the standalone comparison process.
            cmdlines = origin.succeed("ps -ww -u hydra-fleet -o args=").splitlines()
            prefix = [fleet.parallel_iets, "eval-jobs", *expected_args, f"{SOURCES}/{loss_lane}.nix"]
            assert any(line.split() == prefix for line in cmdlines), [line[:180] for line in cmdlines if 'iets' in line]
            print("H3: committed nonterminal prefix with the installed two-worker deterministic Iets process", flush=True)
        if fleet.boundaries:
            with fleet.machines.subtest(
                "Lose the writer during Iets evaluation and require the original report on the promoted standby"
            ):
                old_writer, prefix = crash_during_evaluation(fleet, loss.run_id, before)
        elif delayed:
            assert loss_lane == 'a'
            resume_original = pause_original(fleet, origin, loss, before)
        else:
            origin.crash()
        fleet.machines.retry(lambda _: recorded("report_successors"), timeout=timedelta(seconds=90))
        fleet.machines.retry(
            lambda last: compare_reports(fleet.writer_node, before, last, patroni=bool(fleet.db_nodes)),
            timeout=timedelta(seconds=60),
        )
        fallback_host.wait_until_succeeds(BUSY, timeout=timedelta(seconds=150))
        [executing] = fleet.launch_rows("s.held")
        assert executing[1:] == ["0", "0", fallback_id, "t", "claimed", replacement, ""], executing
        fallback_host.succeed(BUSY)
        assert loss.wait(180) == fleet.outputs["resumed"]
        fallback_host.succeed(f"test $(cat {fleet.outputs['resumed']}) = resumed")
        loss.replay()
        # An HTTP health check is not evidence of an actual signed import.
        fleet.active.succeed(staged(fleet.active, fleet.narinfo('resumed'), client=fallback_host))
        fleet.active.succeed("systemctl stop hydra-host-group.timer")
        fleet.active.wait_until_succeeds("test $(systemctl is-active hydra-host-group) = inactive")
        fleet.policy([fleet.active], ["worker-a", "worker-b"])
        assert fleet.reconcile()[fallback_host.name]["closed"]
        fallback_host.shutdown()
        loss.recover(partial(recover, fleet))
        # Derive the expected winners independently, from the observed stores,
        # original InvocationIDs, exact replan and diskless replacement.
        builds.physical[lost.run_id, 0] = ObservedGrant(
            int(request), builds.operations[failed_id], int(failed_id), dead, evidence
        )
        builds.physical[lost.run_id, 1] = ObservedGrant(
            int(request), int(replanned['operation']), int(replanned['claimant']), survivor
        )
        builds.physical[loss.run_id, 0] = ObservedGrant(
            int(executing[0]), builds.operations[fallback_id], int(fallback_id), replacement
        )
        finished = [*earlier, loss]
        snapshot = settled_fleet(
            fleet.writer_node,
            finished,
            loss.run_id,
            recoveries=fleet.recoveries,
            patroni=bool(fleet.db_nodes),
            reassigned=lost.run_id,
            unused=unused_id,
            physical=builds.physical,
        )
        if not fleet.db_nodes:
            # No outstanding *build* charge. Count evaluator obligations from
            # the independent per-operation evidence above (H8 on 7b3457aec).
            parent = [row for row in snapshot['lanes'][loss_lane]['ledger'] if row[0] == loss.run_id]
            holds = sum(int(row[6]) for row in parent)
            unfinished = int(any(row[2] == 'pending' for row in parent))
            audit_balances(fleet, 'ledger_' + loss_lane if holds or unfinished else None, unfinished=unfinished, held=holds)
        assert fleet.plan("installation", saved=prepared.saved, live=fleet.observe(), keys=prepared.keys) == prepared.saved
        if resume_original is not None:
            with fleet.machines.subtest("Resume the original after recovery and reject its conflicting late Iets selection"):
                resume_original(snapshot)
        with fleet.machines.subtest("Settle only the delivered successor and retire the predecessor on independent evidence"):
            snapshot = retire_original(fleet, fleet.active, loss, original_evaluator, delayed)
            if not delayed:
                assert (
                    settled_fleet(
                        fleet.writer_node,
                        finished,
                        loss.run_id,
                        recoveries=fleet.recoveries,
                        patroni=bool(fleet.db_nodes),
                        reassigned=lost.run_id,
                        unused=unused_id,
                        physical=builds.physical,
                    )
                    == snapshot
                )
            fleet.admin.succeed(OPERATOR_CMD + f'verify-released --controller {fleet.active.name}')
            refused = fleet.admin.fail(OPERATOR_CMD + f'verify-settled --controller {fleet.active.name} 2>&1')
            assert 'unwitnessed evaluator retirement' in refused, refused
            fleet.admin.succeed(OPERATOR_CMD + f'checkpoint --controller {fleet.active.name}')
            audit_balances(fleet)
        if fleet.boundaries:
            with fleet.machines.subtest("Rejoin the last writer only after successor completion and fourth cold recovery"):
                rejoin(fleet, old_writer, fleet.active)
                assert evaluation_prefix(old_writer, loss.run_id, before) == prefix
                assert (
                    settled_fleet(
                        old_writer,
                        finished,
                        loss.run_id,
                        recoveries=fleet.recoveries,
                        patroni=True,
                        reassigned=lost.run_id,
                        physical=builds.physical,
                    )
                    == snapshot
                )
                loss.replay()

    return Settlement(
        lost=lost,
        loss=loss,
        finished=finished,
        physical=builds.physical,
        snapshot=snapshot,
        unused_id=unused_id,
        directory_floor=directory_floor,
    )
