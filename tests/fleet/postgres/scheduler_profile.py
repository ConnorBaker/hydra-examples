"""Optional PostgreSQL timing comparison. Uses the existing TLS setup.

Each sample starts from a COPY of the same quiescent managed database.
Never capture SQL, service files, worker descriptors or credentials in results.
"""
import json
import os
import socket
import statistics
import subprocess
import time
from pathlib import Path

from runner import DemoRun
from settlement import _BUILDS, exact_evaluations, read_evidence

from .activation import wake_workers
from .evaluation import require_fresh_evaluation
from .fleet import Fleet
from .runtime import Lab, free_port, run, wait_for


def instants(stderr):
    pairs = [line.split()[1:] for line in stderr.splitlines() if line.startswith('BENCH ')]
    result = {name: int(t) for name, t in pairs}
    assert len(pairs) == len(result), 'expected one measured scheduling pass'
    return result


def elapsed(start, end):
    assert 0 < start <= end, (start, end)
    return round((end - start) / 1_000_000, 3)


def breakdown(start, stop, stamps, log, plan, solvers):
    # The FFI pool no longer launches a process per transaction. Measure
    # stage walls here and database sessions independently with traffic().
    times = {'wall': elapsed(start, stop)}
    names = ['setup', 'admit', 'request', 'reply', 'visit', 'end']
    assert list(stamps) == names, (log, stamps)
    assert start < stamps['setup'] < stamps['end'] < stop
    for name, left, right in zip(('open', 'observe', 'planner', 'commit', 'held'), names, names[1:]):
        lo, hi = stamps[left], stamps[right]
        times[name] = elapsed(lo, hi)
    times['pass'] = elapsed(stamps['setup'], stamps['end'])
    proposal = instants(plan)
    assert '"termination":"Optimal"' in plan and list(proposal) == ['model', 'checked'], plan[-900:]
    command, begin, end = solvers.read_text().split()
    begin, end = int(begin), int(end)
    assert command == 'solver' and stamps['request'] <= proposal['model'] < begin < end < proposal['checked'] <= stamps['reply']
    # Upper bound: snapshot checks, LP formatting, file creation and
    # timeout/wrapper startup. Not just pure formatModel CPU time.
    times['model_upper'] = elapsed(proposal['model'], begin)
    times['solve'] = elapsed(begin, end)
    times['check_upper'] = elapsed(end, proposal['checked'])
    return times


def occupy_slots(fleet: Fleet, count, probe, config):
    install = fleet.install
    lab = fleet.lab
    active = lab.read_rows('managed', """
        SELECT json_build_array(request_id::text, operation::text, claimant::text, convert_from(descriptor,'UTF8'))
        FROM hydra_resource_reserved.recoverable_grants
        JOIN hydra_resource_reserved.slot_grants USING (request_id,generation,operation)
        WHERE held AND assignment=0 AND generation=0 ORDER BY request_id""")
    rows = active.strip().splitlines()
    assert 0 < count <= len(rows)
    local = json.loads(config.read_text())
    running = []
    for row in rows[:count]:
        rid, operation, claimant, descriptor = json.loads(row)
        port = free_port()
        boundary = lab.work / f'hold-{claimant}'
        marker = Path(f'{boundary}.started')
        [route] = [r for r in local['routes'] if r['claimant'] == claimant]
        route.update(host='127.0.0.1', port=port)
        cfg = lab.nix_cfg('workerConfig', {
            'receiptA': install.receipt_a, 'claimant': claimant,
            'cacheBucket': 'fixture', 'region': 'us-east-2', 'signingKeyPath': str(lab.work / 'no-signing'),
            'serviceFile': lab.service_file, 'host': '127.0.0.1', 'port': port, 'directory': str(boundary),
        })
        spec = lab.work / f'bound-{claimant}.json'
        spec.write_text(json.dumps(cfg))
        args = [lab.psql, str(spec), rid, operation, descriptor]
        service = lab.spawn([probe, 'serve', *args], env=os.environ | {'LEAN_NUM_THREADS': '2'})

        def listening():
            assert service.poll() is None, (service.returncode, claimant)
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=1):
                    return True
            except OSError:
                return False

        wait_for(listening, f'worker {claimant} did not bind')
        run([probe, 'start', *args])
        wait_for(lambda: marker.exists() and marker.read_text() == '1', 'no active occurrence')
        running.append((service, marker, claimant))
    config.write_text(json.dumps(local))
    return running


def traffic(lab: Lab):
    # Separate connection to postgres, not one of the seven measured DBs.
    # Read only accumulated backend statistics; no SQL contents or logging.
    query = """SELECT count(*), sum(numbackends), sum(sessions), sum(active_time), json_object_agg(datname,sessions)
               FROM pg_stat_database WHERE datname IN
               ('managed','source_a','source_b','ledger_a','ledger_b','journal_a','journal_b')"""
    stats = run([lab.psql, '-XqAtw', '-d', 'postgres', '-c', query]).strip().split('|')
    assert stats[0] == '7', stats
    return int(stats[1]), int(stats[2]), float(stats[3]), json.loads(stats[4])


def profile_pass(fleet: Fleet, case, gateway, transfer, server, client, claim):
    install = fleet.install
    lab = fleet.lab
    settings = dict(slots=2, demand=2, lanes=2, controllers=1, occupied=0, held=0, runs=3, native=0, recovery=0)
    assert set(case) <= settings.keys()
    settings.update(case)
    slots, demand, lanes, controllers, occupied, held_count, repeats, native, recovery = settings.values()
    assert not recovery or (native and controllers == 2)
    assert slots == len(install.qa['rule']['placements']) and slots >= demand + held_count
    assert 0 <= occupied <= held_count <= 4 and 0 < demand <= 4
    assert controllers in (1, 2) and lanes in (1, 2) and (native or controllers == 1)
    config = fleet.cfg_files['shared-schedule.json']
    action = 'schedule-managed-warm-shared-group'
    if lanes == 1:
        config = fleet.cfg_files['lane-a-schedule.json']
        action = 'schedule-managed-warm-group'
        # Same cold policy, planner and page bounds; submit only A work.
        single = json.loads(config.read_text())
        shared = json.loads(fleet.cfg_files['shared-schedule.json'].read_text())
        single['remotePlanner'] = shared['remotePlanner']
        assert single['reserveWhileCold'] and single['routes'] == shared['routes']
        config.write_text(json.dumps(single))
    args = [action, str(config), '--once']
    assert 'HYDRA_SQL_DISABLE_FFI' not in os.environ
    env = os.environ | {'LEAN_NUM_THREADS': '2'}
    expected = {}
    for lane in install.sources:
        (lab.work / f'{lane}.nix.done').touch()

    def queue(index):
        lane = 'ab'[index % lanes]
        trigger = f'sample-{index}'
        (lab.work / f'{lane}.nix').write_text(trigger)
        fresh = DemoRun(gateway, lane, trigger, force=True)
        expected[fresh.run_id] = (lane, trigger)
        # Ledger settlement alone is not a delivery barrier. As for the
        # load fixture, finish materializing the named job before rewriting
        # the source or starting the next trial.
        transfer(lane, trigger)
        require_fresh_evaluation(fleet, fresh)

    def grants():
        rows = [json.loads(line) for line in lab.read_rows('managed', _BUILDS).splitlines()]
        authorized = [r for r in rows if r[5] is not None]
        assert all(r[6] and r[5] == 0 and r[2] == 'pending' for r in authorized), authorized
        for row in authorized:
            if row[8] == 'claimed':
                assert row[9:12] == [f'fixture-{row[7]}'.encode().hex(), None, None]
            else:
                assert row[8:12] == [None] * 4, row[:10]
        assert len(authorized) == len({r[0] for r in authorized}) == len({r[7] for r in authorized})
        return {(r[0], r[1], r[4], r[7], r[8]) for r in authorized}

    for i in range(held_count):
        queue(i)
    if held_count:
        run([fleet.scheduler, *args], env=env)
    reserved = grants()
    assert len(reserved) == held_count and all(r[-1] is None for r in reserved)
    for i in range(held_count, demand + held_count):
        queue(i)
    # Close all non-benchmark clients. A different scheduler or interaction
    # with another installation would invalidate the paired measurements.
    for proc in lab.processes:
        proc.terminate()
    for proc in lab.processes:
        proc.wait(timeout=10)
    # No user DB connections survive a sample. The gRPC workers only
    # access PostgreSQL in response to dispatch. One active occurrence
    # per hold stays behind its barrier across the cloned trials.
    running = occupy_slots(fleet, occupied, claim, config) if occupied else []
    initial = grants()
    assert len(initial) == held_count and {r[:-1] for r in initial} == {r[:-1] for r in reserved}
    assert {str(r[3]) for r in initial if r[-1] == 'claimed'} == {c for _, _, c in running}
    saved = read_evidence(lab.read_rows)
    selected, outstanding = exact_evaluations(saved, expected, None, prefixes='ab', prefix='prefix')
    assert not outstanding and len(selected) == held_count + demand
    for rid, path in selected.items():
        assert path.endswith('-fleet-' + expected[rid][1] + '.drv'), (path, expected[rid])
    keys = {r[0] for r in saved['children']}
    assert len(keys) == len(expected)
    run([lab.psql, '-X', '-c', 'CREATE DATABASE queued TEMPLATE managed'])
    print('Profile inputs:', settings, ' CPUs available:', len(os.sched_getaffinity(0)), 'load:', os.getloadavg(), flush=True)
    times = []
    # Interleave packaged and measured passes. The paired-controller
    # control only uses the packaged executable, as concurrent processes
    # do not provide a single set of non-overlapping phase boundaries.
    for n in range(repeats if native else 2 * repeats):
        # Only the destination is mutated by admission and scaling. Check
        # evaluation/registry rows before EVERY pass rather than assuming it.
        if n:
            run([lab.psql, '-X', '-v', 'ON_ERROR_STOP=1', '-c', 'DROP DATABASE managed',
                 '-c', 'CREATE DATABASE managed TEMPLATE queued'])
        assert saved == read_evidence(lab.read_rows) and grants() == initial
        directory = lab.work / f'pass-{n}'
        directory.mkdir()
        output = directory / 'planner'
        timings = directory / 'solver'
        instrument = n % 2 == 1 and not native
        with output.open('w') as stream:
            advice = lab.spawn([server if instrument else lab.paths['highs'], f'127.0.0.1:{fleet.highs_port}'],
                                      stderr=stream, env=env | {'PROBE_TIMES': str(timings)})
        children = []
        try:
            def online():
                assert advice.poll() is None, output.read_text()[-800:]
                try:
                    with socket.create_connection(('127.0.0.1', fleet.highs_port), timeout=1):
                        return True
                except OSError:
                    return False

            wait_for(online, 'HiGHS did not start', seconds=35)
            wait_for(lambda: not traffic(lab)[0], 'unrelated active database session', seconds=5)
            _, connections, active_ms, opened = traffic(lab)
            load = os.getloadavg()[0]
            start = time.monotonic_ns()
            for i in range(controllers):
                child = lab.spawn([client if instrument else fleet.scheduler, *args],
                                         text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         env=env, cwd=directory)
                children.append(child)
            outcomes = [child.communicate(timeout=300) for child in children]
            stop = time.monotonic_ns()
            wait_for(lambda: not traffic(lab)[0], 'sessions survived the scheduler', seconds=5)
            _, after, backend_ms, ended = traffic(lab)
            if controllers == 2:
                print('Racing controllers:', [p.returncode for p in children], 'authorized:', sorted(grants()), flush=True)
            stale = 0
            for child, (stdout, log) in zip(children, outcomes, strict=True):
                # A competing grant can invalidate a proposal after reserve.
                # Classify this one diagnostic only in a two-controller race.
                # The strict trial also requires a successful peer. The
                # recovery-only ablation tests a solo retry independently.
                if (controllers == 2 and child.returncode == 1 and not stdout.strip() and
                        log.strip() == 'hydra-scheduler-postgres: optimistic contention: registration authorization changed after reservation'):
                    stale += 1
                else:
                    assert child.returncode == 0, (child.returncode, stdout[-500:], log[-1200:], output.read_text()[-500:])
            if controllers == 2:
                after_race = read_evidence(lab.read_rows)
                assert {r[0] for r in grants()} == keys
                run([fleet.scheduler, *args], env=env)
                assert after_race == read_evidence(lab.read_rows), 'follow-up changed a delivery or grant'
                if stale == controllers:
                    print('H10: both schedulers refused after reservation; exact grants, clean solo retry without change', flush=True)
                    assert recovery, 'neither scheduling pass completed'
        finally:
            for child in children + [advice]:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=10)
        plan = output.read_text()
        assert '"termination":"Optimal"' in plan, plan[-900:]
        sample = breakdown(start, stop, instants(log), log, plan, timings) if instrument else {'wall': elapsed(start, stop)}
        sample.update(pg_sessions=after - connections, pg_active_ms=round(backend_ms - active_ms, 3), load1=load, stale=stale)
        assert sample['pg_sessions'] > 0 and sample['pg_active_ms'] > 0, sample
        counts = {db: ended[db] - opened[db] for db in opened}
        assert sum(counts.values()) == sample['pg_sessions'] and min(counts.values()) >= 0
        print('PostgreSQL sessions by database:', counts, flush=True)
        # The published FFI implementation pools up to 4 writers and 8
        # readers per (service file, service name), not one TCP session.
        # Active RPC fixture workers use their own one-shot connections.
        if not running:
            assert max(counts.values()) <= 12 * controllers, (counts, sample)
        final = grants()
        assert {r[0] for r in final} == keys and initial <= final, (initial, keys, final)
        assert lab.observe() == install.initial_state
        # Record client instrumentation independently of the actual packaged
        # first pass. Both must authorize exactly one slot per runnable job.
        sample['mode'] = 'timed' if instrument else 'packaged'
        if running:
            # The stub kubectl models cold replicas, not these gRPC actors.
            # Do not ask the scaler to reconcile an incompatible provider.
            assert all(proc.poll() is None and marker.read_text() == '1' for proc, marker, _ in running)
        else:
            sample['activate'] = wake_workers(fleet, {str(r[3]) for r in final})
        assert grants() == final
        print('Scheduler sample:', n, json.dumps(sample, sort_keys=True), flush=True)
        times.append(sample)
    stats = {}
    for mode in sorted({t['mode'] for t in times}):
        trials = [t for t in times if t['mode'] == mode]
        assert len(trials) == repeats
        stats[mode] = {key: [round(f(values), 3) for f in (min, statistics.median, max)]
                       for key in trials[0] if key != 'mode' for values in [[t[key] for t in trials]]}
        print('Scheduler median (ms):', mode, {k: v[1] for k, v in stats[mode].items() if not k.endswith('_clients')}, flush=True)
    data = {'case': settings, 'samples': times, 'min_median_max': stats,
            'cpus': len(os.sched_getaffinity(0)), 'lean_threads': int(env['LEAN_NUM_THREADS'])}
    Path(os.environ['out']).write_text(json.dumps(data, indent=2, sort_keys=True) + '\n')
