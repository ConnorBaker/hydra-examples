with subtest("Pin SSH hosts, provision the fleet over SSH and back up the pending registration"):
    host_keys = {}
    pins = connect_operator(applications, host_keys)
    secret(admin, "known_hosts", pins, state_dir)
    operator_inputs = {"ca.pem": ca_pem, "password-control": CTRL_PW, "password-worker": WORK_PW,
                       "password-eval-a": EVAL_A_PW, "password-eval-b": EVAL_B_PW}
    for name, value in operator_inputs.items():
        secret(admin, name, value, f"{state_dir}/inputs")
    with subtest("Fresh-only TLS database bootstrap from the operator"):
        if db_nodes:
            writer_tunnel()
            dba_sql(f"ALTER ROLE hydra_admin LOGIN PASSWORD '{ADMIN_PW}';")
            check_proxy(admin, f"PGHOST={RDS_HOST} PGSSLMODE=verify-full PGSSLROOTCERT={TLS_CA} "
                        f"PGPASSWORD={ADMIN_PW} psql -XqAtw -U hydra_admin -d postgres", writer_node)
        secret(admin, "admin-password", ADMIN_PW, state_dir)
        secret(admin, "password-worker", WORK_PW + "\n", f"{state_dir}/inputs")
        assert "invalid password format" in admin.fail(operator_cmd + "bootstrap 2>&1")
        secret(admin, "password-worker", WORK_PW, f"{state_dir}/inputs")
        admin.succeed(operator_cmd + "bootstrap")
        assert "database or role already present" in admin.fail(operator_cmd + "bootstrap 2>&1")
        admin.succeed(f"rm {state_dir}/admin-password")
        if db_nodes:
            dba_sql('ALTER ROLE hydra_admin NOLOGIN PASSWORD NULL;')
            pub_creds, recv_creds = storage.provision_garage()
        else:
            pub_creds, recv_creds = storage.check_storage()
    signing_key = admin.succeed("nix key generate-secret --key-name artifacts-1")
    operator_inputs.update(garage=pub_creds, artifacts=signing_key)
    staging_keys = {}
    for host in controls:
        key = admin.succeed(f"nix key generate-secret --key-name inputs-{host.name}")
        creds = {"ca.pem": ca_pem, "password": CTRL_PW, "input-key": key}
        install(host, "credentials", creds | {"password": CTRL_PW + "\n"}, reject=True)
        install(host, "credentials", creds | {"password": EVAL_A_PW}, reject=True)
        host.succeed("test ! -e /var/lib/hydra-fleet-install/credentials")
        operator_inputs["staging-" + host.name] = key
    # Use a second, independent set of test inputs at recovery time. The
    # driver retains the originals, not a snapshot of any VM disk.
    for name, value in operator_inputs.items():
        if name == "garage" or name == "artifacts" or name.startswith("staging-"):
            secret(admin, name, value, f"{state_dir}/inputs")
    for host in controls:
        staging_keys[host.name] = admin.succeed(f"nix key convert-secret-to-public < {state_dir}/inputs/staging-{host.name}").strip()
    cache_pub = admin.succeed(f"nix key convert-secret-to-public < {state_dir}/inputs/artifacts").strip()
    keys = {"staging": staging_keys, "artifact": cache_pub}
    secret(admin, "public.json", json.dumps(keys), state_dir)
    staging_pub = " ".join(staging_keys[k] for k in sorted(staging_keys))
    for vm, _ in workers:
        prepare_worker(vm, fresh=True)
    dba("observe-fleet fresh")
    # Valid pair, different signer name, but the same key material. Neither
    # an immutable host credential nor a database history may be created.
    reused = operator_inputs["staging-control"].replace("inputs-control:", "artifacts-1:")
    secret(admin, "artifacts", reused, f"{state_dir}/inputs")
    reused_pub = admin.succeed(f"nix key convert-secret-to-public < {state_dir}/inputs/artifacts").strip()
    assert reused_pub == "artifacts-1:" + staging_keys["control"].split(":")[1]
    secret(admin, "public.json", json.dumps(keys | {"artifact": reused_pub}), state_dir)
    assert "independent staging" in admin.fail(operator_cmd + "prepare 2>&1")
    for machine in applications:
        machine.succeed("test ! -e /var/lib/hydra-fleet-install/credentials")
    dba("observe-fleet fresh")
    secret(admin, "artifacts", signing_key, f"{state_dir}/inputs")
    secret(admin, "public.json", json.dumps(keys), state_dir)
    if not db_nodes and primary is control:
        with subtest('A stale worker password stops preparation before any durable intent or credential transfer'):
            secret(admin, 'password-worker', CTRL_PW, f'{state_dir}/inputs')
            assert 'worker1: hydra-fleet-install check-inputs failed' in admin.fail(operator_cmd + 'prepare 2>&1')
            admin.succeed(f'test ! -e {state_dir}/preparing.json')
            empty_applications()
            dba('observe-fleet fresh')
            secret(admin, 'password-worker', WORK_PW, f'{state_dir}/inputs')
        with subtest('A leftover evaluator intent prevents fresh preparation on all hosts'):
            marker = '/var/lib/hydra-fleet-install/journal-started'
            evaluator2.succeed(f'install -d -m 0700 {marker}', 'chmod 0700 /var/lib/hydra-fleet-install')
            assert 'evaluator2: hydra-fleet-install check-inputs failed' in admin.fail(operator_cmd + 'prepare 2>&1')
            admin.succeed(f'test ! -e {state_dir}/preparing.json')
            empty_applications()
            dba('observe-fleet fresh')
            evaluator2.succeed(f'rmdir {marker}')  # remove the empty test marker only
        with subtest("Resume from lost journal and setup replies, never guess a receiptless commit"):
            interrupted_preparation(evaluator1, "hydra-fleet-install journal", "journal-a", "prepare")
            interrupted_preparation(control, "hydra-fleet-install setup a", "setup-a", "resume-prepare")
            # PostgreSQL has committed A but the original host checkpoint is
            # unavailable. A receiptless resume must not issue A or attach B.
            path = '/var/lib/hydra-fleet-install/setup-a'
            control.succeed(f'mv {path} {path}.retained')
            assert 'uncertain commit without receipt' in admin.fail(operator_cmd + 'resume-prepare 2>&1')
            control.succeed(f'test ! -e {path}', 'test ! -e /var/lib/hydra-fleet-install/setup-b-started',
                            f'mv {path}.retained {path}')
            # The last value is the real one. A last-key-wins decoder would
            # resume the interrupted commit and issue B on conflicting proof.
            with subtest('Reject an ambiguous receipt before issuing setup B'):
                receipt = control.succeed(f'cat {path}/receipt')
                field = next(iter(json.loads(receipt)))
                conflict = '{' + json.dumps(field) + ':null,' + receipt.lstrip()[1:]
                assert json.loads(conflict) == json.loads(receipt)
                secret(control, 'receipt', conflict, path)
                assert 'setup-receipt a failed' in admin.fail(operator_cmd + 'resume-prepare 2>&1')
                control.succeed('test ! -e /var/lib/hydra-fleet-install/setup-b-started')
                admin.succeed(f'test ! -e {state_dir}/setup-b-started.json')
                secret(control, 'receipt', receipt, path)
            dba('observe-fleet setup-a >/dev/null')
            admin.succeed(operator_cmd + "resume-prepare")
    else:
        admin.succeed(operator_cmd + "prepare")
    saved = json.loads(admin.succeed(f"cat {state_dir}/pending.json"))
    admin.fail(operator_cmd + "prepare")
    admin.fail(operator_cmd + "restore-controllers")
    for host in controls:
        install(host, "credentials", {"ca.pem": ca_pem, "password": EVAL_A_PW,
                "input-key": operator_inputs["staging-" + host.name]}, reject=True)
        host.succeed(f"test $(stat -c %U:%G:%a {directory}/pg.conf) = root:root:600",
                     "test $(stat -c %a /var/lib/hydra-fleet-install) = 700",
                     f"test ! -e {directory}/input-key", f"test ! -e {directory}/aws", f"test ! -e {directory}/signing")
        assert host.succeed("nix key convert-secret-to-public < /var/lib/hydra-fleet-install/credentials/input-key").strip() == staging_keys[host.name]
        host.wait_until_succeeds(f"curl -fsS http://localhost:{staging_port}/nix-cache-info", timeout=timedelta(seconds=30))
    for lane, vm in evaluators.items():
        vm.succeed(f"test $(grep -c '^\\[' {directory}/pg.conf) = 1", f"grep -Fx '[journal_{lane}]' {directory}/pg.conf")
    jobs = {"probe-a": "a", "probe-b": "b", "systemd-eval-loss": "resumed", "systemd-host-loss": "interrupted"}
    if lose_peer:
        jobs["systemd-no-show"] = "delayed"
    drvs = {lane: primary.succeed(f"readlink -f {inputs}/{lane}.drv").strip() for lane in jobs.values()}
    outputs = {lane: primary.succeed(f"nix-store -q --outputs {drv}").strip() for lane, drv in drvs.items()}
    assert len(set(staging_keys.values())) == 2
    for vm, _ in workers:
        for host in controls:
            vm.succeed(f"curl -4fsS --max-time 5 http://{host.name}:{staging_port}/nix-cache-info")
        for path in list(drvs.values()) + list(outputs.values()):
            vm.succeed(f"test ! -e {path}")
        assert vm.succeed(f"nix key convert-secret-to-public < {directory}/signing").strip() == cache_pub
    infra.succeed("hydra-k3s-garage check-receiver-write")

with subtest("Compare Iets reports before and after removing volatile process-pool timing"):
    # A tiny job sometimes reports wallMs=0 every time. Do not rely on the
    # clock ticking to detect the regression. Compare every non-stats field.
    def evaluate(args):
        command = shlex.join([iets, "eval-jobs", *args, f"{inputs}/a.nix"])
        return evaluator1.succeed(f"IETS_NIX_FALLBACK=never {command} 2>/tmp/iets.log || {{ cat /tmp/iets.log; exit 1; }}")

    old = json.loads(evaluate(legacy_args))
    assert "wallMs" in old.pop("stats")
    current = evaluate(evaluation_args)
    assert json.loads(current) == old
    assert old["attrPath"] == ["ci", "job"]
    assert old["drvPath"] == primary.succeed(f"readlink -f {inputs}/a.drv").strip()
    assert all(evaluate(evaluation_args) == current for _ in range(3))

with subtest("Compare ordered parallel report bytes across both evaluator machines"):
    # Independent of the installed service. The peer-loss installation
    # below also exercises parallel journal takeover on the fresh profile.
    def parallel(vm, change=False):
        expression = f"let a = (import {inputs}/a.nix).ci.job; b = (import {inputs}/b.nix).ci.job; in "
        expression += "{ z = b; nested = { b = a; a = " + ("b" if change else "a") + "; }; }"
        command = shlex.join([parallel_iets, "eval-jobs", "--impure", "--force-recurse", "--workers", "2",
                              "--eval-store", "daemon", "--deterministic-reports", "--stats-file", "/tmp/stats",
                              "-E", expression])
        raw = vm.succeed(f"rm -f /tmp/stats; IETS_NIX_FALLBACK=never {command} 2>/tmp/iets.log || "
                         "{ cat /tmp/iets.log; exit 1; }")
        rows = [json.loads(line) for line in raw.splitlines()]
        telemetry = [json.loads(line) for line in vm.succeed("cat /tmp/stats").splitlines()]
        paths = [["nested", "a"], ["nested", "b"], ["z"]]
        assert [r["attrPath"] for r in rows] == paths and all("stats" not in r for r in rows), rows
        assert [r["drvPath"] for r in rows] == [drvs["b" if change else "a"], drvs["a"], drvs["b"]]
        assert sorted(r["attrPath"] for r in telemetry if "wallMs" in r["stats"]) == paths, telemetry
        return raw

    reference = parallel(evaluator1)
    for vm in (evaluator2, evaluator1, evaluator2):
        assert parallel(vm) == reference
    changed = parallel(evaluator2, change=True)
    assert changed.splitlines()[0] != reference.splitlines()[0]
    assert changed.splitlines()[1:] == reference.splitlines()[1:]


with subtest("Provision a fixed, elected two-claimant fleet without a Kubernetes scaler"):
    journals = {lane: vm.succeed("hydra-fleet-install journal-receipt").strip() for lane, vm in evaluators.items()}
    provision = "hydra-fleet-install setup-receipt b < /tmp/authorities.json"
    write(primary, "authorities", journals | {"b": journals["a"]})
    primary.fail(provision)
    write(primary, "authorities", journals)
    authorities = [journals[lane] for lane in lanes]
    receipts = {lane: json.loads(primary.succeed(f"hydra-fleet-install setup-receipt {lane} < /tmp/authorities.json"))
                for lane in lanes}
    recoveries = RecoveryBook(receipts["a"]["managedWarmQueue"]["wireHistory"], "probe-receiver")
    boot = dict(receipt_a=receipts['a'], receipt_b=receipts['b'], authorities=authorities)

    live = observe()
    assert saved == plan("installation", boot=boot, live=live, keys=keys)
    bundle = {"record.json": saved, "live.json": live}
    files = plan("files", saved=saved, live=live)
    assert not files["shared-schedule.json"]["reserveWhileCold"]
    assert not files["host-group.json"]["allowReopen"]
    # Interruption between credentials and config. A boot must not arm a
    # partial setup. Reinstalling credentials must restore the missing /run.
    primary.shutdown()
    primary.start()
    primary.wait_for_unit("multi-user.target")
    primary.fail("systemctl is-active hydra-gateway")
    primary.succeed(f"test ! -e {directory}/pg.conf")
    primary.succeed("systemctl start hydra-fleet-credentials")
    primary.succeed(f"test -s {directory}/pg.conf")
    # Resume from the durable setup receipts after a full power cycle. A
    # different journal binding is not an interrupted version of this plan.
    write(primary, "authorities", dict(a=journals["b"], b=journals["a"]))
    primary.fail(provision)
    write(primary, "authorities", journals)
    assert json.loads(primary.succeed(provision)) == receipts["b"]
    writer_tunnel()
    assert observe() == live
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
    other = plan("installation", boot=foreign_boot, live=foreign_live, keys=keys)
    install(primary, "config", {"record.json": other, "live.json": foreign_live},
            reject=True, reason="live database pin mismatch: source_a")
    # A record with the wrong public key may still agree with a real DB.
    # Require the *local* signed replica to match before committing it.
    swapped = {primary.name: staging_keys[backup.name], backup.name: staging_keys[primary.name]}
    wrong_keys = keys | {"staging": swapped}
    wrong_record = plan("installation", boot=boot, live=live, keys=wrong_keys)
    install(primary, "config", bundle | {"record.json": wrong_record}, reject=True, reason="staging signer")
    install(primary, "config", bundle | {"live.json": live | {"managed": live["managed"] | {"scalerElection": False}}}, reject=True)
    primary.succeed("test ! -e /var/lib/hydra-fleet-install/config")
    for host in controls:
        install(host, "config", {"record.json": saved}, reject=True)
    if not db_nodes and not lose_peer:
        with subtest('Reject an earlier journal receipt before any configuration checkpoint'):
            old = '/var/lib/hydra-fleet-install/journal/receipt'
            assert journals['a'] != journals['b']
            evaluator2.succeed(f'cp -p {old} /run/retained-receipt')
            secret(evaluator2, 'receipt', json.dumps(journals['a']), '/var/lib/hydra-fleet-install/journal')
            assert 'evaluator2: hydra-fleet-install check-inputs failed' in admin.fail(operator_cmd + 'configure 2>&1')
            for vm in applications:
                vm.succeed('test ! -e /var/lib/hydra-fleet-install/config')
            assert evaluator2.succeed('hydra-fleet-install journal-receipt').strip() == journals['a']
            evaluator2.succeed(f'cp -p /run/retained-receipt {old}')
            assert observe() == live
    admin.succeed(operator_cmd + "configure")
    for vm in applications:
        vm.fail("systemctl is-active hydra-fleet.target")
        vm.succeed("test -s /var/lib/hydra-fleet-install/config/record.json")
    # Even a validated checkpoint must not start until explicitly enabled.
    backup.shutdown()
    backup.start()
    backup.wait_for_unit("multi-user.target")
    backup.fail("systemctl is-active hydra-gateway")
    backup.succeed(f"test ! -e {directory}/gateway.json")
    admin.succeed(operator_cmd + "configure")
    assert plan("installation", saved=saved, live=observe(), keys=keys) == saved
    roster = "hydra-fleet-install roster < /tmp/observed.json"
    write(primary, "observed", live | {"managed": live["managed"] | {"scalerElection": False}})
    primary.fail(roster)
    primary.succeed("test ! -e /var/lib/hydra-fleet-install/roster")
    admin.succeed(operator_cmd + "finalize")
    completed = json.loads(admin.succeed(f"cat {state_dir}/completed.json"))
    assert completed["record"] == saved and len(completed["roster"]) == 2
    # Restore pre-DDL state with no intent: do not retry even on a fully
    # installed fleet. Restore just the intent to simulate a lost SSH reply;
    # read the controller receipt and both committed scopes without new DDL.
    admin.succeed(f"mv {state_dir}/completed.json /root/completed-backup",
                  f"mv {state_dir}/roster-started.json /root/intent-backup")
    assert "Roster already present" in admin.fail(operator_cmd + "finalize 2>&1")
    admin.succeed(f"test ! -e {state_dir}/roster-started.json", f"test ! -e {state_dir}/completed.json",
                  f"mv /root/intent-backup {state_dir}/roster-started.json", operator_cmd + "finalize",
                  f"cmp /root/completed-backup {state_dir}/completed.json")
    write(primary, "observed", observe())
    assert json.loads(primary.succeed(roster)) == saved
    # Even with real committed DDL and a controller receipt, a missing
    # independent progress floor must not start a gateway or a poller.
    assert "progress requires the independent observer" in admin.fail(operator_cmd + "activate 2>&1")
    for vm in applications:
        vm.fail("systemctl is-active hydra-fleet.target")
    # Independent recovery access: the operator loses the privileged
    # evaluator logins with its first disk. A DBA supplies only SELECTs.
    observer_password = "recovery-observer-fixture"
    dba_sql(f"CREATE ROLE hydra_observer LOGIN PASSWORD '{observer_password}';\n" + OBSERVER_GRANTS)
    denied = admin.fail(f"PGHOST={RDS_HOST} PGSSLMODE=verify-full PGSSLROOTCERT={TLS_CA} "
                        f"PGPASSWORD={observer_password} psql -Xw -U hydra_observer -d journal_b "
                        "-c 'DELETE FROM hydra_evaluation_journal.authority WHERE false' 2>&1")
    assert "permission denied" in denied, denied
    secret(admin, "observer-password", observer_password, f"{state_dir}/inputs")
    for db, table in (("source_a", "hydra_jobset_run_registry.runs"),
                      ("journal_b", "hydra_evaluation_journal.reports"),
                      ("ledger_a", "hydra_resource_reserved.slot_grants"),
                      ("ledger_b", "hydra_resource_reserved.predecessor_retirements"),
                      ("managed", "hydra_resource_reserved.recoverable_requests")):
        denied = admin.fail(f"PGHOST={RDS_HOST} PGSSLMODE=verify-full PGSSLROOTCERT={TLS_CA} "
                            f"PGPASSWORD={observer_password} psql -Xw -U hydra_observer -d {db} "
                            f"-c 'SELECT * FROM {table} LIMIT 0' 2>&1")
        assert "permission denied" in denied, denied
    admin.fail(operator_cmd + "activate")
    admin.fail(operator_cmd + 'checkpoint')
    dba_sql(RETIREMENT_GRANTS)
    assert "missing progress witness" in admin.fail(operator_cmd + "activate 2>&1")
    admin.succeed(operator_cmd + "checkpoint", operator_cmd + "verify")
    # Even with no work and all original intent files, losing the verified
    # floor cannot be treated as authorization to initialize another.
    if not db_nodes and not lose_peer:
        with subtest("Refuse to recreate a lost witness even with every database empty"):
            admin.succeed(f"mv {state_dir}/progress.json /root/first-floor")
            assert "missing progress witness" in admin.fail(operator_cmd + "checkpoint 2>&1")
            admin.succeed(f"test ! -e {state_dir}/progress.json", f"mv /root/first-floor {state_dir}/progress.json",
                          operator_cmd + "verify")
    # A missing DBA view must not look like an empty obligation set.
    admin.fail(operator_cmd + "verify-released")
    dba_sql(AUDIT_GRANTS)
    admin.succeed(operator_cmd + "verify-released")
    admin.fail(operator_cmd + "verify-settled")
    dba_sql(DELIVERY_GRANTS)
    audit_balances()
    admin.succeed(operator_cmd + "activate")
    if lose_peer:
        with subtest("Preflight via the EC2 SSH transport and local SSM stand-in; refuse a misrouted tunnel"):
            assert set(ssm_ids) == set(host_keys)
            check = f"ssm-operator {state_dir} preflight"
            pinned = "".join(f"{ssm_ids[name]} {key}\n" for name, key in sorted(host_keys.items()))
            secret(admin, "known_hosts", pinned, state_dir)
            admin.succeed("touch /run/misroute")
            assert "Host key verification failed" in admin.fail(check + " 2>&1")
            assert admin.succeed("cat /run/session-targets").splitlines() == [ssm_ids["control"] + " peer"]
            admin.succeed("rm /run/misroute /run/session-targets", check)
            assert set(admin.succeed("cat /run/session-targets").splitlines()) == {
                f"{instance} {name}" for name, instance in ssm_ids.items()}
            assert admin.succeed(f"cat {state_dir}/known_hosts").splitlines() == pinned.splitlines()
            secret(admin, "known_hosts", pins, state_dir)
    if not db_nodes and not lose_peer:
        clone_database("source_a", "earlier_a")

with subtest("Reboot every control and evaluation host from persistent checkpoints alone"):
    for lane, vm in evaluators.items():
        vm.wait_for_open_port(endpoints["evaluators"][lane]["port"], timeout=timedelta(seconds=30))
    for host in controls:
        host.wait_until_succeeds("curl -fsS http://localhost:8080/api/v1/ready | jq -e .ready", timeout=timedelta(seconds=45))
    pollers = ['hydra-scheduler', 'hydra-reconcile-a', 'hydra-reconcile-b']
    stopping = {}
    for host in controls:
        for unit in pollers:
            host.succeed(f'systemctl show -p After --value {unit} | tr " " "\\n" | grep -Fx network-addresses-eth1.service')
            old_id = host.succeed(f'systemctl show -p InvocationID --value {unit}').strip()
            assert re.fullmatch('[0-9a-f]{32}', old_id)
            stopping[host.name, unit] = old_id
    reboot_group = (*controls, *evaluators.values())
    boot_ids = {vm.name: vm.succeed("cat /proc/sys/kernel/random/boot_id") for vm in reboot_group}
    for vm in reboot_group:
        vm.succeed(f"touch {directory}/volatile-marker")
        vm.shutdown()
    for vm in reboot_group:
        vm.start()
    for vm in reboot_group:
        vm.wait_for_unit("multi-user.target", timeout=timedelta(seconds=90))
        assert vm.succeed("cat /proc/sys/kernel/random/boot_id") != boot_ids[vm.name]
        vm.succeed(f"test ! -e {directory}/volatile-marker")
        vm.wait_for_unit("hydra-fleet.target", timeout=timedelta(seconds=60))
        vm.succeed(f"test -s {directory}/pg.conf", f"test -s {inputs}/a.nix")
        unit = "hydra-gateway" if vm in controls else "hydra-evaluator"
        vm.wait_for_unit(unit, timeout=timedelta(seconds=30))
        pid = vm.succeed(f"systemctl show -p MainPID --value {unit}").strip()
        assert pid.isdecimal() and int(pid) > 0
        vm.succeed(f"test $(stat -c %U:%a {directory}/pg.conf) = root:600",
                   f"test $(stat -c %U:%a {directory}/private) = root:700",
                   f"test $(stat -c %U:%a /proc/{pid}/root{directory}/pg.conf) = hydra-fleet:400",
                   f"awk '$5 == \"{directory}/pg.conf\" && $6 ~ /^ro,/ {{ok=1}} END {{exit !ok}}' /proc/{pid}/mountinfo")
    for lane, vm in evaluators.items():
        vm.wait_for_open_port(endpoints["evaluators"][lane]["port"], timeout=timedelta(seconds=45))
        actual = json.loads(vm.succeed(f"cat {directory}/evaluator.json"))
        assert actual["prelaunchAuthority"] == authorities[lanes.index(lane)]
        expected_args = (["--impure", "--workers", "2", "--force-recurse", "--eval-store", "daemon",
                          "--deterministic-reports"] if lose_peer else evaluation_args)
        assert actual["iets"] == (parallel_iets if lose_peer else iets)
        assert {p["key"]: p["evaluationArgs"] for p in actual["profiles"]} == {
            "lane-" + key: expected_args for key in lanes}
    for host in controls:
        host.wait_until_succeeds("curl -fsS http://localhost:8080/api/v1/ready | jq -e .ready", timeout=timedelta(seconds=45))
        host.succeed(f"curl -fsS http://localhost:{staging_port}/nix-cache-info")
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
    writer_tunnel()
    assert plan("installation", saved=saved, live=observe(), keys=keys) == saved

if not db_nodes:
    with subtest('Stop the scheduler while its current pass is waiting on PostgreSQL'):
        # Isolate this service before any work or admissions. A competing
        # scheduler or reconciler could otherwise be the blocked connection.
        for host in controls:
            host.succeed('systemctl stop hydra-reconcile-a hydra-reconcile-b')
        unit = 'hydra-scheduler.service'
        control.succeed(f'test "$(systemctl show -p KillMode --value {unit})" = mixed')
        lock_script = r"""BEGIN;
        SET application_name = 'scheduler-barrier';
        LOCK TABLE hydra_resource_reserved.pool IN ACCESS EXCLUSIVE MODE;
        \! timeout 45 sh -c 'until test -e /run/release-lock; do sleep 0.1; done'
        ROLLBACK;
        """
        control.succeed(f'printf %s {shlex.quote(lock_script)} >/run/block.sql',
                        f'systemd-run --unit=scheduler-barrier --setenv=PATH=/run/current-system/sw/bin:/bin '
                        f'--setenv=PGSERVICEFILE={directory}/pg.conf '
                        '$(command -v psql) -Xqw -v ON_ERROR_STOP=1 -d service=managed -f /run/block.sql')

        def barrier(query):
            return dba('psql -XqAtw -d managed -c ' + shlex.quote(query)).strip()

        holder = "SELECT pid FROM pg_stat_activity WHERE application_name='scheduler-barrier' AND state='idle in transaction'"
        blocked = f"SELECT pid FROM pg_stat_activity WHERE ({holder}) = ANY(pg_blocking_pids(pid))"
        try:
            retry(lambda _: barrier(holder).isdecimal(), timeout=timedelta(seconds=15))
            control.succeed(f'systemctl start {unit}')
            retry(lambda _: barrier(blocked).isdecimal(), timeout=timedelta(seconds=15))
            backend = barrier(blocked)
            assert backend.isdecimal()
            ident = control.succeed(f'systemctl show -p InvocationID --value {unit}').strip()
            assert re.fullmatch('[0-9a-f]{32}', ident)
            control.succeed(f'systemctl stop --no-block {unit}')
            control.wait_until_succeeds(f'test "$(systemctl show -p SubState --value {unit})" = stop-sigterm',
                                        timeout=timedelta(seconds=5))
            assert barrier(blocked) == backend
        finally:
            control.succeed('touch /run/release-lock')
        control.wait_until_succeeds(f'test "$(systemctl is-active {unit})" = inactive', timeout=timedelta(seconds=30))
        control.succeed(f'test "$(systemctl show -p Result --value {unit})" = success')
        diagnostics = control.succeed(f'journalctl _SYSTEMD_INVOCATION_ID={ident} -o cat --no-pager')
        assert 'managed shared group:' not in diagnostics, diagnostics
        assert not barrier(f'SELECT pid FROM pg_stat_activity WHERE pid={backend}')
        assert not launch_rows('true')

    if not lose_peer:
        with subtest('Lose an established PostgreSQL connection while draining an in-flight pass'):
            # Keep this lock on a separate, still connected machine. Both
            # clients have authenticated and submitted real queries before
            # unplugging control. No statement timeout or systemd kill here.
            peer.succeed(f'printf %s {shlex.quote(lock_script.replace("timeout 45", "timeout 120"))} >/run/block.sql',
                         f'systemd-run --unit=scheduler-barrier --setenv=PATH=/run/current-system/sw/bin:/bin '
                         f'--setenv=PGSERVICEFILE={directory}/pg.conf '
                         '$(command -v psql) -Xqw -v ON_ERROR_STOP=1 -d service=managed -f /run/block.sql')
            retry(lambda _: barrier(holder).isdecimal(), timeout=timedelta(seconds=15))
            # The VM server normally drops both sockets in ~10s (for the
            # worker partition drill). Give these two test connections a
            # longer server deadline, then restore defaults before the cut.
            # Otherwise the control backend can no longer send its result.
            def check_tcp_defaults(wanted):
                # SHOW on dba()'s Unix socket always reports 0 for these
                # settings. Read the effective values on a new TLS connection.
                query = ("SELECT setting FROM pg_settings "
                         "WHERE name IN ('tcp_keepalives_idle', 'tcp_user_timeout') AND "
                         "(SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()) ORDER BY name")
                got = control.succeed(f'PGSERVICEFILE={directory}/pg.conf psql -XqAtw -d service=managed '
                                      f'-c {shlex.quote(query)}').splitlines()
                assert got == wanted, (got, wanted)

            check_tcp_defaults(['5', '10000'])
            dba_sql('ALTER DATABASE managed SET tcp_keepalives_idle = 180; '
                    'ALTER DATABASE managed SET tcp_user_timeout = 180000;')
            check_tcp_defaults(['180', '180000'])
            # Ablate only the client bounds. Preserve credentials and TLS
            # without printing them. A normal client should still be waiting
            # after the poller disconnects, and succeed when we reconnect.
            control.succeed(f"umask 077; sed '/^keepalives/d; /^tcp_user_timeout=/d' {directory}/pg.conf >/run/unbounded.conf",
                            'systemd-run --unit=hold-control --setenv=PGSERVICEFILE=/run/unbounded.conf '
                            '$(command -v psql) -XqAtw -o /run/control-pool-count -v ON_ERROR_STOP=1 -d "service=managed application_name=no-bounds" '
                            '-c "SELECT count(*) FROM hydra_resource_reserved.pool"')
            baseline = blocked + " AND application_name='no-bounds'"
            actual = blocked + " AND application_name<>'no-bounds'"
            retry(lambda _: barrier(baseline).isdecimal(), timeout=timedelta(seconds=15))
            unbounded = barrier(baseline)
            control.succeed(f'systemctl start {unit}')
            retry(lambda _: barrier(actual).isdecimal(), timeout=timedelta(seconds=15))
            backend = barrier(actual)
            assert backend.isdecimal() and unbounded.isdecimal() and unbounded != backend
            dba_sql('ALTER DATABASE managed RESET tcp_keepalives_idle; '
                    'ALTER DATABASE managed RESET tcp_user_timeout;')
            check_tcp_defaults(['5', '10000'])
            ident = control.succeed(f'systemctl show -p InvocationID --value {unit}').strip()
            assert re.fullmatch('[0-9a-f]{32}', ident)
            control.block()
            try:
                started = time.monotonic()
                control.succeed(f'systemctl stop --no-block {unit}')
                control.wait_until_succeeds(f'test "$(systemctl show -p SubState --value {unit})" = stop-sigterm',
                                            timeout=timedelta(seconds=5))
                assert barrier(actual) == backend
                control.wait_until_succeeds(f'test "$(systemctl is-active {unit})" = inactive',
                                            timeout=timedelta(seconds=65))
                print(f'H5 connection lost during query: TERM to inactive {time.monotonic() - started:.2f}s')
                control.succeed(f'test "$(systemctl show -p Result --value {unit})" = success',
                                'systemctl is-active hold-control')
                diagnostics = control.succeed(f'journalctl _SYSTEMD_INVOCATION_ID={ident} -o cat --no-pager')
                # The process drained a *failed* pass, not a completed one.
                assert 'managed shared group:' in diagnostics and 'status 143' not in diagnostics, diagnostics
                assert barrier(baseline) == unbounded
            finally:
                control.unblock()
            try:
                control.wait_until_succeeds(f'PGSERVICEFILE={directory}/pg.conf psql -XqAtw -d service=managed '
                                            '-c "SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()" | grep -Fx t',
                                            timeout=timedelta(seconds=15))
                assert barrier(baseline) == unbounded
            finally:
                peer.succeed('touch /run/release-lock')
            control.wait_until_succeeds('test "$(systemctl is-active hold-control)" = inactive',
                                        timeout=timedelta(seconds=30))
            assert barrier('SELECT count(*) FROM hydra_resource_reserved.pool') == '1'
            control.succeed('grep -Fx 1 /run/control-pool-count', 'rm /run/unbounded.conf')
            retry(lambda _: not barrier(f'SELECT pid FROM pg_stat_activity WHERE pid IN ({backend},{unbounded})'),
                  timeout=timedelta(seconds=30))
            assert not launch_rows('true')

with subtest("Start two systemd workers, verify their gRPC identities and refresh both routes"):
    actors = {}
    configs = {}
    for vm, claimant in workers:
        install(vm, "config", bundle | {"record.json": saved | {"authorities": authorities[::-1]}}, reject=True)
        cfg = json.loads(vm.succeed(f"cat {directory}/worker.json"))
        assert cfg["claimant"] == claimant and cfg["port"] == worker_ports[vm.name]
        assert cfg["importAdvertisedSignatures"] and cfg["publicationCache"]
        configs[vm.name] = cfg
        for host in controls:
            write(host, vm.name, cfg)
        vm.fail("hydra-fleet-install enable")
        vm.fail("systemctl is-active hydra-worker")
        vm.succeed("systemctl start hydra-worker")
        actors[vm.name] = invocation(vm)
    assert len(set(actors.values())) == 2
    # H1 negative control: enable reopening for BOTH cases below; a
    # waitClosed caused by a disabled policy would prove nothing.
    policy(controls, reopen=True)
    for m in reconcile().values():
        assert m["routeReachable"] and m["action"] == "waitClosed", m
        assert m["admitted"] is None and m["live"] is None and m["directoryRevision"] == 0, m
    # H4: older decoders rejected omitted optional fields. This deliberately
    # exercises the defaults separately from the explicit production policy.
    compact = render("hostGroupConfig", receipt=receipts["a"], allowReopen=True)
    for member in compact["members"]:
        assert member.pop("drainRequested") is False
    write(active, "defaults", compact)
    report = active.succeed(f"timeout 40 {scheduler} inspect-managed-host-group /tmp/defaults.json")
    for m in members(json.loads(report)).values():
        assert m["drainRequested"] is False and m["readyForLaunch"] is False, m
        assert {r["kind"] for r in m["blockingReasons"]} == {"gateClosed", "directoryMissing"}, m
    # The right invocation on the wrong route cannot open either gate.
    mismatch = primary.fail(register(worker1, actors[worker2.name]) + " 2>&1")
    assert "route did not confirm the expected systemd invocation" in mismatch, mismatch
    if lose_peer:
        with subtest('First registration through pinned operator, then read-only recovery before advertisement'):
            for ctl in controls:
                ctl.succeed('systemctl stop hydra-gateway')
            secret(admin, 'known_hosts', pinned, state_dir)
            secret(admin, 'expected-account', '123456789012', state_dir)
            # The earlier negative control deliberately enabled reopening.
            # Only the original, non-reopening policy permits this action.
            def initial_command(ctl, vm, actor):
                return (f'ssm-operator {state_dir} register-initial --worker {vm.name} '
                        f'--controller {ctl.name} --invocation {actor}')
            error = admin.fail(initial_command(primary, worker1, actors[worker1.name]) + ' 2>&1')
            assert 'controller policy differs' in error, error
            policy(controls)
            # v2 also guards a first-ever gate. The installed timer policy
            # must not, by itself, allow even a matching initial invocation.
            disabled = primary.fail(register(worker1, actors[worker1.name]) + ' 2>&1')
            assert 'allowReopen is disabled' in disabled, disabled
            error = admin.fail(initial_command(primary, worker1, actors[worker2.name]) + ' 2>&1')
            assert 'worker invocation mismatch' in error, error
            assert all(m['admitted'] is None for m in inspect_group().values())
            for ctl, (vm, claimant) in zip(controls, workers, strict=True):
                command = initial_command(ctl, vm, actors[vm.name])
                for issued in (True, False):
                    receipt = json.loads(admin.succeed(command))
                    assert receipt == dict(account='123456789012', region='us-east-2', instanceId=ssm_ids[vm.name],
                                           claimant=claimant, invocation=actors[vm.name], issued=issued,
                                           status='awaiting-advertisement'), receipt
                installed = json.loads(ctl.succeed(f'cat {directory}/host-group.json'))
                assert installed == render('hostGroupConfig', receipt=receipts['a'])
                ctl.succeed('test -z "$(find /run -maxdepth 1 -name hydra-register.\\* -print -quit)"')
                # Independently require the packaged CLI's own idle retry.
                registered(ctl, vm, actors[vm.name], reopened=False)
            secret(admin, 'known_hosts', pins, state_dir)
    else:
        for controller, (vm, _) in zip(controls, workers, strict=True):
            registered(controller, vm, actors[vm.name])
            registered(controller, vm, actors[vm.name], reopened=False)
    # Compare exactly one competing pass per controller. A second timer
    # firing can legitimately win a later election and overwrite the first
    # result. Exercise recurring polling separately on the surviving peer.
    for host in controls:
        host.succeed("rm -f /run/host-pass.json")
    for host in controls:
        host.succeed("systemctl start --no-block hydra-host-group")
    results = []
    for host in controls:
        host.wait_until_succeeds("test -s /run/host-pass.json && test $(systemctl is-active hydra-host-group) = inactive",
                                 timeout=timedelta(seconds=45))
        results.append(json.loads(host.succeed("cat /run/host-pass.json")))
    assert sorted(r["elected"] for r in results) == [False, True], results
    winner = next(r for r in results if r["elected"])
    assert all(m["action"] == "advertise" and m["directoryUpdated"] for m in members(winner).values()), winner
    for name, m in inspect_group().items():
        assert serving(m, actors[name]) and m["directoryRevision"] == 1, m
        assert m["readyForLaunch"] is True and not m["blockingReasons"], m
    captured = {}
    if lose_peer:
        with subtest("Bind real worker invocations over pinned SSH to the idle roster before any work"):
            secret(admin, "known_hosts", pinned, state_dir)
            secret(admin, "expected-account", "123456789012", state_dir)
            for vm, claimant in workers:
                command = f"ssm-operator {state_dir} admission --worker {vm.name} --controller peer"
                binding = json.loads(admin.succeed(command))
                assert binding['invocation'] == actors[vm.name] and binding['claimant'] == claimant
                assert binding['instanceId'] == ssm_ids[vm.name]
                captured[vm.name] = binding
            directory_at_admission = json.loads(dba('timeout 15 simulate-drain routes'))
            secret(admin, "known_hosts", pins, state_dir)
    for host in controls:
        host.succeed("systemctl start hydra-planner hydra-gateway")
        host.wait_until_succeeds("curl -fsS http://localhost:8080/api/v1/ready | jq -e .ready", timeout=timedelta(seconds=45))

with subtest("Give HiGHS two simultaneous requests and verify real overlapping Nix builds"):
    redo_delivery = None
    if not db_nodes and not lose_peer:
        with subtest('Accept a fresh queue trigger then lose the entire batch acknowledgement'):
            first, redo_delivery = queued_trigger()
            runs = {'a': first, 'b': DemoRun(gateway, 'b', 'probe-b', force=True)}
    elif boundaries:
        with subtest("Lose one trigger response and retain the other before writer loss"):
            runs = before_reconciliation()
    else:
        runs = {lane: DemoRun(mixed_delivery, lane, f"probe-{lane}", force=True) for lane in lanes}
    assert [runs[lane].run_id for lane in lanes] == [1, 1001]
    if boundaries or not db_nodes:
        with subtest('Accepted triggers are not settled even before either ledger holds a grant'):
            admin.succeed(operator_cmd + 'verify-released')
            result = admin.fail(operator_cmd + 'verify-settled 2>&1')
            assert 'accepted triggers and successful evaluations differ: a' in result, result
    for lane in lanes:
        for host in controls:
            host.succeed(f"systemctl start hydra-reconcile-{lane}")
        write(primary, "receipt", receipts[lane] | {"trustDirectSuccess": True})
        primary.wait_until_succeeds(f"{reconciler} /tmp/receipt.json probe-{lane} | grep -qx transferred", timeout=timedelta(seconds=60))
    if boundaries:
        stop_staging()
    for host in controls:
        host.succeed("systemctl start hydra-scheduler")
    retry(lambda _: any(host.execute("journalctl -u hydra-planner -o cat | grep -F '\"selected\":2'")[0] == 0
                        for host in controls), timeout=timedelta(seconds=60))
    busy = "pgrep -fx '/nix/store/[^ ]*/bin/sleep 75'"

    if boundaries:
        with subtest("Lose the writer after both placements but before either launch claim"):
            reservations = before_claim()

    def overlapping(last):
        if all(vm.execute(busy)[0] == 0 for vm, _ in workers):
            return True
        if last:
            for vm, _ in workers:
                print(vm.succeed("journalctl -b -u 'hydra-*.service' -o cat --no-pager | tail -20"))
            print(primary.succeed("journalctl -u hydra-scheduler --no-pager | tail -25"))
        return False

    retry(overlapping, timeout=timedelta(seconds=90))
    if boundaries:
        current = sorted(launch_rows('true'))
        assert [r[:4] for r in current] == [r[:4] for r in reservations], current
        assert all(r[4:6] == ['t', 'claimed'] for r in current), current
        confirm_alternate_imports()
    with subtest("Verify and reinstall all six roles without interrupting active builds"):
        snapshot = observe()
        assert plan("installation", saved=saved, live=snapshot, keys=keys) == saved
        def role_id(vm):
            unit = "hydra-gateway" if vm in controls else ("hydra-worker" if vm.name in hosts else "hydra-evaluator")
            return vm.succeed(f"systemctl show {unit} -p InvocationID --value").strip()
        active_ids = {vm.name: role_id(vm) for vm in applications}
        assert all(len(value) == 32 for value in active_ids.values())
        admin.succeed(operator_cmd + "checkpoint", operator_cmd + "preflight", operator_cmd + "reinstall")
        audit_balances('managed', unfinished=2, held=2)
        progress_backup = admin.succeed(f"cat {state_dir}/progress.json")
        facts = json.loads(progress_backup)["facts"]
        assert all(facts.values()) and len(facts["source_a"]) == len(facts["source_b"]) == 1
        assert {vm.name: role_id(vm) for vm in applications} == active_ids
        for vm, _ in workers:
            assert invocation(vm) == actors[vm.name]
            vm.succeed(busy)
    refusal = primary.fail(register(worker1, actors[worker1.name]) + ' 2>&1')
    assert 'cannot register worker on a held warm slot' in refusal, refusal
    held(inspect_group()[worker1.name], actors[worker1.name])
    policy(controls, ["worker-a", "worker-b"])
    refusal = primary.fail(register(worker1, actors[worker1.name]) + ' 2>&1')
    assert 'cannot register worker while drainRequested' in refusal, refusal
    for name, m in reconcile().items():
        held(m, actors[name])
        assert m["drainRequested"] and m["live"] == actors[name], m
    with subtest("A missing route is not evidence of termination"):
        actor = actors[worker1.name]
        worker1.block()
        try:
            # The driver still sees the builder, but the controller cannot
            # reach it on the data network. Neither event permits a drain.
            isolated = reconcile()[worker1.name]
            held(isolated, actor)
            assert not isolated["routeReachable"] and isolated["live"] is None, isolated
            primary.fail(f"timeout 3 bash -c 'exec 3<>/dev/tcp/worker1/{worker_ports[worker1.name]}'")
            worker1.succeed(busy)
            isolated_report = inspect_report()
            held(members(isolated_report)[worker1.name], actor)
            if lose_peer:
                # Same absence of a live gRPC route as after exit. There is
                # still a real QEMU process. Feed this *running* observation
                # to the simulated provider, never a termination token.
                assert worker1.process is not None and worker1.process.poll() is None
                write(admin, 'provider', dict(binding=captured[worker1.name], inspection=isolated_report,
                                             instance=ssm_ids[worker1.name], state='running'))
                assert admin.succeed('simulate-ec2 < /tmp/provider.json').strip() == 'running: termination refused'
                worker1.succeed(busy)
        finally:
            worker1.unblock()
        retry(lambda _: inspect_group()[worker1.name]["live"] == actor, timeout=timedelta(seconds=30))
        assert invocation(worker1) == actor

    # Do not reconfigure worker trust or input URLs after the crash.
    for vm, _ in workers:
        vm.succeed(busy)
    infra.succeed(f"garage bucket deny {GARAGE_BUCKET} --key publisher --write")
    if db_nodes and not boundaries:
        with subtest("Crash the named writer during both builds and prove their exact grants survive"):
            failure = crash_writer(while_building=True)
    if lose_peer:
        with subtest('Roll a compatible controller generation with two charged assignments'):
            original_rows = sorted(launch_rows('true'))
            assert len(original_rows) == 2 and all(x[4:6] == ['t', 'claimed'] for x in original_rows)
            current = control.succeed('readlink -f /run/current-system').strip()
            generation = current + '/specialisation/cadence'
            control.succeed(f'test -x {generation}/bin/switch-to-configuration')
            remote_id = role_id(peer)
            schedule = f'{directory}/shared-schedule.json'
            for host in controls:
                host.succeed(f'jq -e ".interval == 1000" {schedule}')
            # Quiesce only this control. The peer must keep serving without
            # waiting for its partner to come back. No worker gates touched.
            control.succeed('systemctl stop hydra-fleet.target hydra-host-group.timer hydra-fleet-config.service')
            control.fail('systemctl is-active hydra-scheduler hydra-gateway')
            peer.succeed('hydra-fleet-ready')
            for lane in lanes:
                remote = DemoRun(lambda path, payload: request_from(peer, path, payload), lane,
                                 runs[lane].trigger_id, force=True, expect_replay=True)
                assert (remote.run_id, remote.epoch) == (runs[lane].run_id, runs[lane].epoch)
            # Only the disposable test guest runs this command. Test, not boot:
            # its later clean replacement returns to the base generation.
            control.succeed(f'{generation}/bin/switch-to-configuration test >&2')
            assert control.succeed('readlink -f /run/current-system').strip() != current
            admin.succeed(operator_cmd + 'preflight', operator_cmd + 'reinstall', operator_cmd + 'verify')
            control.succeed(f'jq -e ".interval == 1700" {schedule}', 'hydra-fleet-ready')
            peer.succeed(f'jq -e ".interval == 1000" {schedule}', 'hydra-fleet-ready')
            assert role_id(peer) == remote_id and role_id(control) != active_ids['control']
            assert admin.succeed(f'cat {state_dir}/progress.json') == progress_backup
            assert sorted(launch_rows('true')) == original_rows
            for vm, _ in workers:
                assert invocation(vm) == actors[vm.name]
        primary, backup = peer, control
    with subtest(f"Lose {primary.name}, leaving only {backup.name} for control and signed inputs"):
        process = primary.process
        assert process is not None and process.poll() is None
        primary.crash()
        assert process.poll() is not None
        active = backup
        for vm, _ in workers:
            vm.wait_until_succeeds(f"curl -fsS {staging_url}/nix-cache-info", timeout=timedelta(seconds=30))
    with subtest("Local Nix success cannot settle a build while publication is refused"):
        # Do not count the earlier read-only probe from localhost. Require an
        # attempted cache write from each worker, not just a disabled key.
        for vm, _ in workers:
            ip = infra.succeed(f"getent ahostsv4 {vm.name} | head -1 | cut -d' ' -f1").strip()
            assert ip and ip != "127.0.0.1"
            if boundaries:
                denied_put = ("journalctl -u cache-relay -o cat | "
                              f"grep -F 'forwarded 403 {ip} PUT /{GARAGE_BUCKET}/nix-cache-info'")
            else:
                denied_put = ("journalctl -u garage -o cat | grep -F 'error 403 Forbidden' | "
                              f"grep -F 'response to {ip}:' | grep -F 'PUT /{GARAGE_BUCKET}/nix-cache-info'")
            infra.wait_until_succeeds(denied_put, timeout=timedelta(seconds=120))
            vm.succeed(f"test -e {outputs['a']} || test -e {outputs['b']}")
        if boundaries:
            with subtest("Lose the writer with both cache publications refused and both grants charged"):
                failure = crash_writer(while_building=False)
        for name, m in reconcile().items():
            held(m, actors[name])
        for run in runs.values():
            state = run.read()
            assert state["evaluation"]["status"] == "succeeded", state
            assert state["status"] != "succeeded" and not any(
                b["status"] == "succeeded" for b in state["builds"]), state
        with subtest("Rebuild every controller and the operator on empty disks while publication is blocked"):
            charged = sorted(launch_rows("s.held"))
            assert len(charged) == 2 and {r[6] for r in charged} == set(actors.values()), charged
            assert all(r[2] == "0" and r[4:6] == ["t", "claimed"] for r in charged), charged
            admin.shutdown()
            last_controller = backup.process
            assert last_controller is not None and last_controller.poll() is None
            backup.crash()
            assert last_controller.poll() is not None and process.poll() is not None
            assert sorted(launch_rows("s.held")) == charged
            for vm, _ in workers:
                assert invocation(vm) == actors[vm.name]
                vm.wait_until_fails(f"curl -fsS --max-time 2 {staging_url}/nix-cache-info", timeout=timedelta(seconds=25))
            for host in controls:
                # No QEMU process still holds the old controller disk. Require
                # *both* a fresh host key and no installation or staging data.
                disk = host.state_dir / "controller.qcow2"
                assert disk.is_file() and not disk.is_symlink()
                disk.unlink()
                host.start()
            for host in controls:
                host.wait_for_unit("multi-user.target")
                host.succeed("test ! -e /var/lib/hydra-fleet-install/config",
                             "test ! -e /var/lib/hydra-fleet-install/credentials",
                             "test ! -e /var/lib/staging/nix-cache-info")
                host.fail("systemctl is-active hydra-gateway")
            old_keys = host_keys.copy()
            new_pins = connect_operator(controls, host_keys)
            assert all(old_keys[h.name] != host_keys[h.name] for h in controls)
            # No operator disk, controller checkpoints, artifact signer,
            # publisher credential, worker or evaluator SSH access needed.
            restored = {name: value for name, value in operator_inputs.items()
                        if name in ("ca.pem", "password-control") or name.startswith("staging-")}
            restored["observer-password"] = observer_password
            restore_inputs(restored, pins, keys)
            for absent in ("inputs/artifacts", "inputs/password-worker", "inputs/password-eval-a",
                           "inputs/password-eval-b", "inputs/garage", "admin-password", "pending.json"):
                admin.succeed(f"test ! -e {state_dir}/{absent}")
            secret(admin, "completed.json", json.dumps(completed), state_dir)
            secret(admin, "progress.json", progress_backup, state_dir)
            restore = operator_cmd + "restore-controllers"
            # Old SSH keys, foreign histories, a stale roster and a missing
            # staging key must all fail before any role is installed.
            assert "Host key verification failed" in admin.fail(restore + " 2>&1")
            secret(admin, "known_hosts", new_pins, state_dir)
            writer_tunnel()
            secret(admin, "completed.json", json.dumps(completed | {"record": other}), state_dir)
            admin.fail(restore)
            secret(admin, "completed.json", json.dumps(completed | {"roster": []}), state_dir)
            assert "roster checkpoint mismatch" in admin.fail(restore + " 2>&1")
            with subtest('Reject duplicate roster fields before either controller is installed'):
                ambiguous = '{"roster":[],' + json.dumps(completed)[1:]
                assert json.loads(ambiguous) == completed
                secret(admin, "completed.json", ambiguous, state_dir)
                assert 'operator failed (ValueError)' in admin.fail(restore + ' 2>&1')
                for host in controls:
                    host.succeed('test ! -e /var/lib/hydra-fleet-install/credentials')
            secret(admin, "completed.json", json.dumps(completed), state_dir)
            admin.succeed(f"mv {state_dir}/inputs/staging-peer {state_dir}/offline")
            admin.fail(restore)
            admin.succeed(f"mv {state_dir}/offline {state_dir}/inputs/staging-peer")
            for host in controls:
                host.succeed("test ! -e /var/lib/hydra-fleet-install/credentials")
            admin.succeed(restore, operator_cmd + "verify")
            for host in controls:
                host.succeed("test ! -e /var/lib/hydra-fleet-install/setup-a",
                             "test ! -e /var/lib/hydra-fleet-install/roster",
                             f"curl -fsS http://localhost:{staging_port}/nix-cache-info")
                host.wait_for_unit("hydra-host-group.timer", timeout=timedelta(seconds=30))
                host.succeed("systemctl stop hydra-host-group.timer")
                host.wait_until_succeeds("test $(systemctl is-active hydra-host-group) = inactive")
                active = host
                assert plan("installation", saved=saved, live=observe(), keys=keys) == saved
                for run in runs.values():
                    assert run.read()["status"] != "succeeded"
                for name, m in inspect_group().items():
                    held(m, actors[name])
                    assert m["directoryRevision"] == 1 and m["live"] == actors[name], m
            assert sorted(launch_rows("s.held")) == charged
            # Return to a single surviving controller. Only re-create the
            # test-only gate's checked client configs, never an admission.
            reconstructed = primary.process
            assert reconstructed is not None and reconstructed.poll() is None
            if boundaries:
                with subtest('Lose the restored controller holding a row lock against the next host election'):
                    strand_election_lock(primary, backup, charged)
            else:
                primary.crash()
            assert reconstructed.poll() is not None
            active = backup
            if db_nodes:
                # --controller selects the renderer. The operator's independent
                # metadata reads still need a live, pinned TLS route.
                writer_tunnel(active)
                admin.succeed(operator_cmd + f'verify --controller {active.name}')
            for vm, _ in workers:
                assert invocation(vm) == actors[vm.name]
                write(active, vm.name, configs[vm.name])
            for name, m in reconcile().items():
                held(m, actors[name])
        if boundaries:
            with subtest("Lose the acknowledgements of both successful cache advertisements before settlement"):
                accepted_objects = lose_cache_acknowledgements(charged)
        else:
            infra.succeed(f"garage bucket allow {GARAGE_BUCKET} --key publisher --write")
    # No new trigger, operator-side publish or worker restart may be needed.
    for lane, run in runs.items():
        output = run.wait(120)
        assert output == outputs[lane]
        run.replay()
    if boundaries:
        for info, accepted in accepted_objects.items():
            assert infra.succeed(f"hydra-k3s-garage read-receiver {info}") == accepted
    with subtest("Replay direct and Lambda deliveries through the surviving gateway"):
        if redo_delivery is not None:
            with subtest('Redeliver the lost batch and isolate two dead letters after controller loss'):
                redo_delivery()
        for run in runs.values():
            path = run.base + "/trigger"
            same = record(run.payload)
            bad = {"messageId": "invalid", "body": "{}"}
            changed = dict(run.payload, force=not run.payload["force"])
            conflict = dict(record(changed), messageId="conflict")
            status = active.succeed(shlex.join([
                "curl", "-sS", "--max-time", "10", "-w", "%{http_code}", "-o", "/run/conflict.json",
                "--json", json.dumps(changed), "http://localhost:8080" + path,
            ]))
            assert status.strip() == "409" and json.loads(active.succeed("cat /run/conflict.json"))["code"] == "trigger_conflict"
            batch = [bad, conflict, dict(same, messageId="late-retry")]
            assert deliver_batch(path, batch, run.run_id) == {'invalid', 'conflict'}
            run.replay()
            receipt = deliver(path, same)
            assert receipt["replayed"] is True and receipt["runId"] == run.run_id, receipt
            history = gateway(run.base + "/runs", None)
            assert [(r["epoch"], r["id"]) for r in history["runs"]] == [(run.epoch, run.run_id)], history
    physical = {}
    operations = {slot['claimant']: int(slot['operation']) for slot in slots.values()}
    observed = []
    for vm, claimant in workers:
        assert invocation(vm) == actors[vm.name]
        result = vm.succeed(f"cat {' '.join(outputs.values())} 2>/dev/null || :").strip()
        observed.append(result)
        [bound] = [row for row in charged if row[6] == actors[vm.name]]
        physical[runs[result].run_id, 0] = ObservedGrant(int(bound[0]), operations[claimant], int(claimant), actors[vm.name])
    assert sorted(observed) == lanes, observed
    if db_nodes:
        with subtest("Rejoin the old writer only after both original claims have settled"):
            rejoin_writer(*failure)

before_loss = list(runs.values())
unused_id = None
if lose_peer:
    with subtest("Retire an unused grant, return the delayed manager first and execute only the replacement"):
        unused_run = delayed_dispatch()
        before_loss.append(unused_run)
        unused_id = unused_run.run_id

# Exercise both directions on existing installations. Fix the intended
# victim and standby before the new trigger; do not infer them from a grant.
reverse_hosts = not (lose_peer or boundaries)
if reverse_hosts:
    failed_host, failed_slot, failed_id = worker1, 'worker-a', '19'
    fallback_host, fallback_slot, fallback_id = worker2, 'worker-b', '20'
else:
    failed_host, failed_slot, failed_id = worker2, 'worker-b', '20'
    fallback_host, fallback_slot, fallback_id = worker1, 'worker-a', '19'
assert operations == {'19': 81, '20': 82}
for vm, slot_name, who in ((failed_host, failed_slot, failed_id), (fallback_host, fallback_slot, fallback_id)):
    assert endpoints['workers'][slot_name]['host'] == vm.name
    assert slots[slot_name]['claimant'] == configs[vm.name]['claimant'] == who

with subtest("Crash an executing systemd host; replan only with positive termination evidence"):
    # Reserve the other idle worker for fallback. Keep its gRPC endpoint up.
    print(f'Charged host loss: {failed_host.name}/{failed_id} -> {fallback_host.name}/{fallback_id}', flush=True)
    policy([active], [fallback_slot])
    assert reconcile()[fallback_host.name]["closed"]
    for vm in evaluators.values():
        vm.succeed(f"cp {inputs}/interrupted.nix {inputs}/b.nix")
    lost = DemoRun(gateway, "b", "systemd-host-loss", force=True)
    failed_host.wait_until_succeeds(busy, timeout=timedelta(seconds=90))
    dead, survivor = actors[failed_host.name], actors[fallback_host.name]
    original = launch_rows("s.held")
    assert len(original) == 1 and original[0][2:] == ["0", failed_id, "t", "claimed", dead, ""], original
    request, generation = original[0][:2]
    where = f"g.request_id={int(request)} AND g.generation={int(generation)}"
    boot = failed_host.succeed("cat /proc/sys/kernel/random/boot_id").strip()
    proc = failed_host.process
    assert proc is not None and proc.poll() is None and invocation(failed_host) == dead
    failed_host.succeed(busy)
    failed_host.crash()
    # QEMU's monitor quit waits for process exit. Loss of the route alone
    # would NOT establish this (see the earlier partition).
    assert proc.poll() is not None
    proof = f"qemu-exit-{proc.pid}"
    # The directory knows the original survivor. Keep reopening disabled
    # first, then change only this policy. No test gate for this transition.
    policy([active], [failed_slot])
    blocked = reconcile()
    held(blocked[failed_host.name], dead)
    standby = blocked[fallback_host.name]
    assert standby["action"] == "waitClosed" and standby["admitted"] is None, standby
    assert standby["live"] == standby["directoryWorker"] == survivor, standby
    policy([active], [failed_slot], reopen=True)
    resumed = reconcile()
    held(resumed[failed_host.name], dead)
    assert resumed[fallback_host.name]["reopened"], resumed
    assert serving(inspect_group()[fallback_host.name], survivor)
    cmd = (f"{scheduler} replan-lost-managed-warm-group {directory}/lane-b-schedule.json "
           f"{lost.trigger_id} {failed_id}")
    for args, reason in [
        (f"{dead} {fallback_id} --host-termination qemu {boot} timeout", "invalid termination proof"),
        (f"{dead} {fallback_id} --termination-evidence host-terminated:qemu:{boot}:{survivor}:{proof}", "actor mismatch"),
        (f"{survivor} {fallback_id} --host-termination qemu {boot} {proof}", "different worker instance"),
    ]:
        refusal = active.fail(f"{cmd} {args} 2>&1")
        assert reason in refusal, refusal
        assert launch_rows(where) == original
    if lose_peer:
        with subtest('Check the retained binding against the new controller and a simulated provider after QEMU exit'):
            assert proc.poll() is not None
            write(admin, 'provider', dict(binding=captured[failed_host.name], inspection=inspect_report(),
                                         instance=ssm_ids[failed_host.name], state='terminated'))
            proof_read = json.loads(admin.succeed('simulate-ec2 < /tmp/provider.json'))
            assert proof_read == dict(account='123456789012', region='us-east-2', instanceId=ssm_ids[failed_host.name],
                                      state='terminated', requestId='qemu-stub', invocation=dead, claimant=failed_id)
            # A claimant-level hold is not the exact assignment. Check the
            # entire live set separately. QEMU, not the stub, supplies proof.
            assert launch_rows('s.held') == original
    verified = f"{cmd} {dead} {fallback_id} --host-termination qemu {boot} {proof}"
    replanned = json.loads(active.succeed(verified))
    assert replanned == {"action": "replanned", "assignment": 1, "claimant": fallback_id,
                         "operation": str(operations[fallback_id])}, replanned
    fallback_host.wait_until_succeeds(busy, timeout=timedelta(seconds=90))
    evidence = f"host-terminated:qemu:{boot}:{dead}:{proof}"
    retired = [request, generation, "0", failed_id, "f", "retired-claimed", dead, evidence]
    expected = [retired, [request, generation, "1", fallback_id, "t", "claimed", survivor, ""]]
    assert launch_rows(where) == expected, launch_rows(where)
    # A late result on the retired assignment must be rejected by the
    # completion store itself, not just by the CLI's replan preflight.
    late = f"timeout 60 gate /tmp/{failed_host.name}.json late {request} {generation} 0"
    active.succeed(late)
    refusal = active.fail(verified + " 2>&1")
    assert "not a pending held assignment" in refusal, refusal
    assert launch_rows(where) == expected
    assert reconcile()[failed_host.name]["closed"]
    assert lost.wait(150) == outputs["interrupted"]
    lost.replay()
    active.succeed(late)
    fallback_host.succeed(f"test $(cat {outputs['interrupted']}) = interrupted")
    assert launch_rows(where)[0] == retired and not launch_rows("s.held")

with subtest("Drain the survivor, replace it without a disk and reject its stale invocation"):
    policy([active], ["worker-a", "worker-b"])
    assert reconcile()[fallback_host.name]["closed"]
    if lose_peer:
        with subtest("Elect a lab controller, refuse unverified drains and hold one scale-in intent"):
            # The operator backup covered only the first two source rows.
            admin.succeed(operator_cmd + f'verify-released --controller {active.name}')
            result = admin.fail(operator_cmd + f'verify-settled --controller {active.name} 2>&1')
            assert 'unwitnessed trigger registrations:' in result, result
            admin.succeed(operator_cmd + f'checkpoint --controller {active.name}')
            audit_balances()
            assert len(before_loss) == 3 and not launch_rows('s.held')
            retiree = fallback_host.process
            assert retiree is not None and retiree.poll() is None and invocation(fallback_host) == survivor
            # These are real pinned admissions and the current closed routes.
            # Only a separate scratch database and fake group receive writes.
            dba('createdb capacity_lab')
            observation = dict(binding=captured[fallback_host.name], routes=directory_at_admission, closed=inspect_report(),
                               identity={k: configs[fallback_host.name][k] for k in
                                         ('history', 'wireHistory', 'pool', 'scope')},
                               held=[[row[3], str(operations[row[3]])] for row in charged],
                               slots={who: dict(host=vm.name, port=worker_ports[vm.name], operation=str(operations[who]),
                                                pool='steady') for vm, who in workers},
                               runs=[r.run_id for r in (*before_loss, lost)])

            def simulate_drain(value):
                return json.loads(dba("timeout 20 simulate-drain <<'END'\n" + json.dumps(value) + "\nEND"))

            gone = members(observation['closed'])[failed_host.name]
            assert proc.poll() is not None and gone['routeReachable'] is False and gone['live'] is None, gone
            snapshot = simulate_drain(observation)
            ack = snapshot['ack']
            assert ack['command']['instanceId'] == ssm_ids[fallback_host.name] and ack['command']['invocation'] == survivor
            assert retiree.poll() is None and invocation(fallback_host) == survivor
    fallback_host.shutdown()
    if lose_peer:
        with subtest("Require the original scale-in effect across election, without a second provider command"):
            assert retiree.poll() is not None
            result = simulate_drain(observation | snapshot)
            assert result['state'] == 'terminated' and result['instanceId'] == ssm_ids[fallback_host.name]
            print('Simulated scale-in 1 -> 2 -> 1; one named decrease across takeover after QEMU exit:',
                  result['instanceId'], survivor)
    fallback_host.start()
    fallback_host.wait_for_unit("multi-user.target")
    fallback_host.succeed("test ! -e /var/lib/execution")
    prepare_worker(fallback_host)
    install(fallback_host, "config", {"record.json": saved, "live.json": observe()})
    fallback_host.succeed("systemctl start hydra-worker")
    replacement = invocation(fallback_host)
    assert actors[fallback_host.name] != replacement
    # Test the stale identity on an eligible slot. A refusal because the
    # slot was still draining would not exercise the identity challenge.
    policy([active], [failed_slot], reopen=True)
    empty = reconcile()[fallback_host.name]
    assert not empty["drainRequested"] and not empty["held"], empty
    assert empty["routeReachable"] and empty["directoryWorker"] == survivor, empty
    assert empty["action"] == "waitClosed" and empty["live"] is None and empty["admitted"] is None, empty
    stale = active.fail(register(fallback_host, actors[fallback_host.name]) + " 2>&1")
    assert "route did not confirm the expected systemd invocation" in stale, stale
    unchanged = inspect_group()[fallback_host.name]
    assert unchanged["admitted"] is None and unchanged["directoryWorker"] == survivor, unchanged
    assert unchanged["directoryRevision"] == empty["directoryRevision"] == 1, unchanged
    directory_floor = ""
    if not db_nodes and not lose_peer:
        clone_database("managed", "earlier_managed")
        with subtest("Reject changed winning work and a jointly changed native result on a restored copy"):
            contrast_winning_work()
    registered(active, fallback_host, replacement, advertise=True)
    active.succeed("systemctl start hydra-host-group.timer")
    retry(lambda _: serving(inspect_group()[fallback_host.name], replacement), timeout=timedelta(seconds=45))
    refreshed = inspect_group()
    assert refreshed[fallback_host.name]["directoryRevision"] == 2, refreshed
    assert refreshed[failed_host.name]["admitted"] is None, refreshed
    if not db_nodes and not lose_peer:
        admin.succeed(operator_cmd + "checkpoint --controller peer")
        directory_floor = admin.succeed(f"cat {state_dir}/progress.json")
        routes = json.loads(directory_floor)["facts"]["directory"]
        assert len(routes) == 2 and any(entry[0] == "2" for entry in routes.values())

with subtest("Recover signed outputs on a separate read-only machine without either original worker"):
    # Only grant SELECT on existing Hydra tables. This observer does not
    # inherit the control role and cannot connect to the evaluator journals.
    sql = [f"CREATE ROLE hydra_receiver LOGIN PASSWORD '{receiver_password}';"]
    for db in receiver_databases:
        sql.extend([f"GRANT CONNECT ON DATABASE {db} TO hydra_receiver;", rf"\connect {db}",
                    "SELECT format('GRANT USAGE ON SCHEMA %I TO hydra_receiver; "
                    "GRANT SELECT ON ALL TABLES IN SCHEMA %I TO hydra_receiver;', nspname, nspname) "
                    "FROM pg_namespace WHERE starts_with(nspname, 'hydra_')", r"\gexec"])
    dba_sql("\n".join(sql))
    receiver.start()
    receiver.wait_for_unit("multi-user.target")
    secret(receiver, "aws", recv_creds)
    receiver.succeed(f"ln -s /etc/hydra-receiver.conf {directory}/pg.conf")
    check_db = "PGSERVICEFILE=/etc/hydra-receiver.conf psql -XAt -v ON_ERROR_STOP=1 -d service=managed -c "
    receiver.succeed(check_db + "'SELECT count(*) FROM hydra_resource_reserved.launches'")
    denied = receiver.fail(check_db + "'DELETE FROM hydra_resource_reserved.launches WHERE false' 2>&1")
    assert "permission denied" in denied, denied
    earlier = [*before_loss, lost]
    for run in earlier:
        run.recover(recover)
    if not db_nodes:
        audit_balances()

with subtest("Lose the primary evaluator after a committed report and realize on the replacement worker"):
    before = {lane: initial_reports(writer_node, lane, patroni=bool(db_nodes)) for lane in lanes}
    # The receiver retains the earlier outputs. Use a fresh job on
    # the successor. In the charged-build promotion drill only, let the
    # original finish later with a conflicting derivation for that job.
    # In the opposite-controller drill lose B after its earlier host-loss
    # job. Its successor consumes B's attached ledger capacity, not A's.
    loss_lane = "b" if lose_peer else "a"
    origin = evaluators[loss_lane]
    delayed = bool(db_nodes) and not boundaries
    resume_original = None
    for vm in evaluators.values():
        job = 'interrupted' if delayed and vm is origin else 'resumed'
        source = rescue_source(f"{inputs}/{job}.nix")
        vm.succeed("printf %s " + shlex.quote(source) + f" > {inputs}/{loss_lane}.nix")
    origin.succeed("touch /tmp/slow-eval-a")
    fallback_host.succeed(f"test ! -e {drvs['resumed']}")
    active.fail(staged(active, narinfo('resumed')))
    loss = DemoRun(gateway, loss_lane, "systemd-eval-loss", force=True)
    assert loss.run_id not in {r.run_id for r in earlier}

    def recorded(table, condition=""):
        query = f"SELECT count(*) FROM hydra_resource_reserved.{table} WHERE request_id={loss.run_id} {condition}"
        cmd = f"psql -XAt -d ledger_{loss_lane} -c " + shlex.quote(query)
        return dba(cmd).strip() == "1"

    retry(lambda _: recorded("report_cursor", "AND frontier >= 1 AND total IS NULL"), timeout=timedelta(seconds=60))
    original_evaluator = evaluator_identity(origin, loss)
    if lose_peer:
        # Match the actual parent after the ledger advanced, not just a
        # configuration or the standalone comparison process.
        cmdlines = origin.succeed("ps -ww -u hydra-fleet -o args=").splitlines()
        prefix = [parallel_iets, "eval-jobs", *expected_args, f"{inputs}/{loss_lane}.nix"]
        assert any(line.split() == prefix for line in cmdlines), [line[:180] for line in cmdlines if 'iets' in line]
        print("H3: committed nonterminal prefix with the installed two-worker deterministic Iets process", flush=True)
    if boundaries:
        with subtest("Lose the writer during Iets evaluation and require the original report on the promoted standby"):
            old_writer, prefix = crash_during_evaluation(loss.run_id, before)
    elif delayed:
        assert loss_lane == 'a'
        resume_original = pause_original(origin, loss, before)
    else:
        origin.crash()
    retry(lambda _: recorded("report_successors"), timeout=timedelta(seconds=90))
    retry(lambda last: compare_reports(writer_node, before, last, patroni=bool(db_nodes)), timeout=timedelta(seconds=60))
    fallback_host.wait_until_succeeds(busy, timeout=timedelta(seconds=150))
    [executing] = launch_rows("s.held")
    assert executing[1:] == ["0", "0", fallback_id, "t", "claimed", replacement, ""], executing
    fallback_host.succeed(busy)
    assert loss.wait(180) == outputs["resumed"]
    fallback_host.succeed(f"test $(cat {outputs['resumed']}) = resumed")
    loss.replay()
    # An HTTP health check is not evidence of an actual signed import.
    active.succeed(staged(active, narinfo('resumed'), client=fallback_host))
    active.succeed("systemctl stop hydra-host-group.timer")
    active.wait_until_succeeds("test $(systemctl is-active hydra-host-group) = inactive")
    policy([active], ["worker-a", "worker-b"])
    assert reconcile()[fallback_host.name]["closed"]
    fallback_host.shutdown()
    loss.recover(recover)
    # Derive the expected winners independently, from the observed stores,
    # original InvocationIDs, exact replan and diskless replacement.
    physical[lost.run_id, 0] = ObservedGrant(int(request), operations[failed_id], int(failed_id), dead, evidence)
    physical[lost.run_id, 1] = ObservedGrant(int(request), int(replanned['operation']), int(replanned['claimant']), survivor)
    physical[loss.run_id, 0] = ObservedGrant(int(executing[0]), operations[fallback_id],
                                             int(fallback_id), replacement)
    finished = [*earlier, loss]
    snapshot = settled_fleet(writer_node, finished, loss.run_id, recoveries=recoveries, patroni=bool(db_nodes), reassigned=lost.run_id,
                             unused=unused_id, physical=physical)
    if not db_nodes:
        # No outstanding *build* charge. Count evaluator obligations from
        # the independent per-operation evidence above (H8 on 7b3457aec).
        parent = [row for row in snapshot['lanes'][loss_lane]['ledger'] if row[0] == loss.run_id]
        holds = sum(int(row[6]) for row in parent)
        unfinished = int(any(row[2] == 'pending' for row in parent))
        audit_balances('ledger_' + loss_lane if holds or unfinished else None, unfinished=unfinished, held=holds)
    assert plan("installation", saved=saved, live=observe(), keys=keys) == saved
    if resume_original is not None:
        with subtest("Resume the original after recovery and reject its conflicting late Iets selection"):
            resume_original(snapshot)
    with subtest("Settle only the delivered successor and retire the predecessor on independent evidence"):
        snapshot = retire_original(active, loss, original_evaluator, delayed)
        if not delayed:
            assert settled_fleet(writer_node, finished, loss.run_id, recoveries=recoveries, patroni=bool(db_nodes), reassigned=lost.run_id,
                                 unused=unused_id, physical=physical) == snapshot
        admin.succeed(operator_cmd + f'verify-released --controller {active.name}')
        refused = admin.fail(operator_cmd + f'verify-settled --controller {active.name} 2>&1')
        assert 'unwitnessed evaluator retirement' in refused, refused
        admin.succeed(operator_cmd + f'checkpoint --controller {active.name}')
        audit_balances()
    if boundaries:
        with subtest("Rejoin the last writer only after successor completion and fourth cold recovery"):
            rejoin(old_writer, active)
            assert evaluation_prefix(old_writer, loss.run_id, before) == prefix
            assert settled_fleet(old_writer, finished, loss.run_id, recoveries=recoveries, patroni=True, reassigned=lost.run_id, physical=physical) == snapshot
            loss.replay()

if not db_nodes and not lose_peer:
    with subtest("Restore all six application roles and the operator from independent backups"):
        restore_all(directory_floor)
        assert settled_fleet(infra, finished, loss.run_id, recoveries=recoveries, reassigned=lost.run_id, physical=physical) == snapshot
