# Peer-loss variant only. Delay an admitted worker before it can claim
# a build. No worker death or reopening through registration.
def delayed_dispatch():
    # Admission on a fixed (reserveWhileCold=false) fleet requires live
    # gRPC challenges. Keep the managers up, but withdraw the only staging
    # backend until a grant exists. No controller timer is active here.
    initial = inspect_group()
    active.succeed('systemctl stop nginx')
    for vm, _ in workers:
        assert serving(initial[vm.name], actors[vm.name]), initial
        vm.wait_until_succeeds("curl -sS -o /dev/null -w '%{http_code}' --max-time 5 "
                               f"{staging_url}/nix-cache-info | grep -x 503", timeout=timedelta(seconds=25))
    for vm in evaluators.values():
        vm.succeed(f'cp {inputs}/delayed.nix {inputs}/a.nix')
    run = DemoRun(gateway, 'a', 'systemd-no-show', force=True)
    retry(lambda _: bool(launch_rows('s.held')), timeout=timedelta(seconds=90))
    [grant] = launch_rows('s.held')
    # A clean scheduler exit can follow an unconfirmed gRPC command.
    # Its remote Nix subprocess may still be retrying the 503. Keep the
    # backend unavailable until BOTH ends have drained; SIGSTOP on the
    # manager alone does not pause its children.
    active.succeed('systemctl stop hydra-scheduler',
                   'test "$(systemctl show -p Result --value hydra-scheduler)" = success')
    stopped = {}
    for vm, _ in workers:
        assert invocation(vm) == actors[vm.name]
        pid = vm.succeed('systemctl show -p MainPID --value hydra-worker').strip()
        assert pid.isdecimal() and int(pid) > 1
        group = vm.succeed('systemctl show -p ControlGroup --value hydra-worker').strip()
        assert group == '/system.slice/hydra-worker.service', group
        procs = '/sys/fs/cgroup' + group + '/cgroup.procs'
        pending = vm.succeed(f'cat {procs}').split()
        assert pid in pending
        if pending != [pid]:
            print('Remote preflight outlived scheduler exit:', vm.name,
                  vm.succeed(f'ps -o pid=,ppid=,comm= -p "$(paste -sd, {procs})"'), flush=True)
        alone = f'test "$(cat {procs})" = {pid}'
        vm.wait_until_succeeds(alone, timeout=timedelta(seconds=100))
        stopped[vm.name] = pid
        vm.succeed(f'kill -STOP {pid}', f"test ! -e {drvs['delayed']} && test ! -e {outputs['delayed']}")
        vm.wait_until_succeeds(f"grep -Eq '^State:[[:space:]]+T' /proc/{pid}/status", timeout=timedelta(seconds=10))
        vm.succeed(alone)
    assert launch_rows('s.held') == [grant]
    rid, gen, _, claimant = grant[:4]
    assert grant == [rid, '0', '0', claimant, 't', '', '', ''], grant
    [(late_vm, _)] = [(vm, who) for vm, who in workers if who == claimant]
    [(winner, fallback)] = [(vm, who) for vm, who in workers if who != claimant]
    where = f'g.request_id={int(rid)} AND g.generation={int(gen)}'
    cmd = f'{scheduler} replan-unused-managed-warm-group {directory}/lane-a-schedule.json {run.trigger_id}'
    refusal = 'grant is not a pending held assignment on the target claimant'
    assert refusal in active.fail(f'{cmd} {fallback} 2>&1')
    assert launch_rows(where) == [grant]
    reply = json.loads(active.succeed(f'{cmd} {claimant} {fallback} --require-replacement'))
    assert reply == dict(action='replanned', assignment=1, claimant=fallback, operation=str(operations[fallback])), reply
    retired = [rid, gen, '0', claimant, 'f', 'retired-unused', '', '']
    pending = [rid, gen, '1', fallback, 't', '', '', '']
    assert launch_rows(where) == [retired, pending]
    assert refusal in active.fail(f'{cmd} {claimant} {fallback} --require-replacement 2>&1')
    stale = f'timeout 60 gate /tmp/{late_vm.name}.json late {rid} {gen} 0'
    active.succeed(stale)
    # On this pin gRPC serves execution; SQL upkeep revisits unsettled
    # launches, not new grants. Count completed Launch.unsettledM scans
    # on the managed DB, not BEGIN, a connection, or any other SQL. Both
    # worker managers are stopped at this point. Extension in postgres only.
    dba_sql('CREATE EXTENSION pg_stat_statements;')
    scans = """SELECT coalesce(sum(calls),0) FROM pg_stat_statements
               WHERE dbid=(SELECT oid FROM pg_database WHERE datname='managed') AND userid='hydra_worker'::regrole
                 AND query LIKE '%encode(l.occurrence,%'
                 AND query LIKE '%hydra_resource_reserved.launches AS l%'
                 AND query LIKE '%WHERE l.boundary = %'
                 AND query LIKE '%ORDER BY g.request_id, g.generation, g.assignment LIMIT %'"""

    def completed_scans():
        return int(dba('psql -XqAtw -v ON_ERROR_STOP=1 -c ' + shlex.quote(scans)).strip())

    before = completed_scans()
    assert before > 0
    dba('psql -XqAtw -d managed -v ON_ERROR_STOP=1 -c "SET ROLE hydra_worker; SELECT 1;"')
    assert completed_scans() == before
    payload = archive(active, 'delayed')
    active.succeed('systemctl start nginx')
    for vm, _ in workers:
        vm.wait_until_succeeds(f'curl -fsS {staging_url}/nix-cache-info', timeout=timedelta(seconds=30))
    late_vm.succeed(f'kill -CONT {stopped[late_vm.name]}')
    active.succeed('systemctl start hydra-scheduler')
    retry(lambda _: completed_scans() >= before + 2, timeout=timedelta(seconds=30))
    returned = inspect_group()
    assert serving(returned[late_vm.name], actors[late_vm.name]), returned
    held(returned[winner.name], actors[winner.name])
    assert invocation(late_vm) == actors[late_vm.name]
    winner.succeed(f"grep -Eq '^State:[[:space:]]+T' /proc/{stopped[winner.name]}/status")
    run.replay()
    assert launch_rows(where) == [retired, pending]
    assert run.read()['status'] != 'succeeded'
    active.fail(staged(active, narinfo('delayed')))
    audit_balances('managed', unfinished=1, held=1)
    winner.succeed(f'kill -CONT {stopped[winner.name]}')
    winner.wait_until_succeeds(busy, timeout=timedelta(seconds=90))
    actor = actors[winner.name]
    assert invocation(winner) == actor
    assert launch_rows(where) == [retired, [rid, gen, '1', fallback, 't', 'claimed', actor, '']]
    active.succeed(staged(active, narinfo('delayed'), client=winner))
    active.succeed(staged(active, payload, client=winner))
    late_vm.fail(busy)
    assert run.wait(150) == outputs['delayed']
    run.replay()
    active.succeed(stale)
    # Check stores, actor and archive independently of the metadata GET.
    print('Delayed staging:', active.succeed(staged(active, narinfo('delayed'))).strip(),
          active.succeed(staged(active, payload)).strip(), flush=True)
    late_vm.succeed(f"test ! -e {outputs['delayed']}")
    assert invocation(late_vm) == actors[late_vm.name]
    assert launch_rows(where)[0] == retired and not launch_rows('s.held')
    late_vm.succeed(f"test ! -e {drvs['delayed']}")
    active.fail(staged(active, payload, client=late_vm))
    active.fail(staged(active, narinfo('delayed'), client=late_vm))
    winner.succeed(f"test $(cat {outputs['delayed']}) = delayed")
    physical[run.run_id, 0] = ObservedGrant(int(rid), operations[claimant], int(claimant), None)
    physical[run.run_id, 1] = ObservedGrant(int(rid), operations[fallback], int(fallback), actor)
    print('Unused systemd grant:', run.run_id, rid, claimant, actors[late_vm.name], 'returned before', fallback, actor)
    return run
