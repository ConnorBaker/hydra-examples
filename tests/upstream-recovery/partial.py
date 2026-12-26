"""Interrupt real setup and attach transactions in diagnose.py's disposable PG18.

Abort a source or ledger precommit after the managed intent commits, or
abort history creation after policy installation. Never edit a Hydra row.
"""
import json
import os
import runpy
import socket
import subprocess
from pathlib import Path

INTENT = 'hydra_installation_intent.precommitted'
POLICY = 'hydra_resource_reserved.report_policy'
HISTORY = 'hydra_resource_reserved.report_policy_history'
RECEIPTS = 'hydra_resource_reserved.installation_receipts'


def check(work, setup, psql, *, pinned=False, oid_pins=False):
    assert work.parent == Path(os.environ['PGHOST'])
    path = work / 'services'
    original = path.read_text()
    outcomes = {}
    targets = None
    if pinned:
        helpers = runpy.run_path(str(Path(__file__).with_name('redirect.py')))
        targets = helpers['Targets'](psql, path, oid_pins=oid_pins)
    try:
        for lane in ('a', 'b'):
            cases = ('control', 'src', 'led', 'history', 'offline')
            if pinned:
                cases += ('man', 'recreate_src', 'recreate_led')
                if lane == 'a':
                    cases += ('lease',)
            for case in cases:
                label = f'{lane}_{case}'
                assert label not in outcomes
                outcomes[label] = exercise(work, setup, psql, lane, case, original, targets)
    finally:
        path.write_text(original)
    expected = {f'{lane}_{case}' for lane in 'ab' for case in ('control', 'src', 'led', 'history', 'offline')}
    if pinned:
        expected |= {'a_man', 'b_man', 'a_lease', 'a_recreate_src', 'a_recreate_led',
                     'b_recreate_src', 'b_recreate_led'}
    assert outcomes.keys() == expected, outcomes.keys() ^ expected
    assert all(type(blocked) is bool for blocked in outcomes.values()), outcomes
    return sum(outcomes.values())


def refused(result, reason):
    assert result.returncode == 1 and not result.stdout, result.stderr[:300]
    assert result.stderr.decode().strip() == 'uncaught exception: ' + reason, result.stderr[:300]


def offline(result, data):
    assert result.returncode == 1 and not result.stdout, result.stderr[:300]
    address = f"{data['host']}:{data['port']}"
    reason = f'uncaught exception: evaluator journal verification failed for {address}: '
    assert result.stderr.decode().startswith(reason), result.stderr[:300]


def verify_interruption(targets, dbs, lane, case):
    planned = targets.pins(lane, dbs)
    for role in ('src', 'led'):
        db = dbs[f'sr_{role}_{lane}']
        if case == 'history' or (case == 'recreate_led' and role == 'src'):
            assert json.loads(targets.sql(db, f'SELECT planned_pins FROM {INTENT}')) == planned
        else:
            count = targets.sql(db, "SELECT count(*) FROM pg_namespace WHERE starts_with(nspname,'hydra_')")
            assert count == '0', (db, count)
    return planned


def verify_receipt(targets, dbs, lane, data, planned, output):
    sql = targets.sql
    managed, ledger = dbs['sr_man'], dbs[f'sr_led_{lane}']
    kind = 'setup' if lane == 'a' else 'attach-group'
    receipt = json.loads(output)
    assert receipt['jobset'] == lane and receipt['port'] == data['port']
    queue = receipt['managedWarmQueue']
    for key in ('evaluation', 'realization'):
        assert queue['evaluator'][key + 'Origin'] == planned['evalOrigin'][key]
    for key in ('scope', 'wireHistory'):
        assert queue[key] == (planned if lane == 'a' else data['existingManaged'])[key]
    assert targets.pins(lane, dbs) == planned
    for db in (dbs[f'sr_src_{lane}'], ledger):
        assert json.loads(sql(db, f'SELECT planned_pins FROM {INTENT}')) == planned
    assert sql(managed, f"SELECT receipt_json FROM {RECEIPTS} WHERE kind='{kind}'") == output.decode().strip()
    assert sql(managed, 'SELECT epoch FROM hydra_resource_reserved.warm_fleet') == '0'
    assert sql(ledger, f"SELECT to_regclass('{POLICY}') IS NOT NULL") == 't'
    assert sql(ledger, f"""SELECT count(*) FROM pg_trigger WHERE tgrelid = '{HISTORY}'::regclass
        AND tgname = 'retain_policy_history' AND tgenabled IN ('O','A')""") == '1'
    return receipt


def expand(work, invoke, sql, dbs, receipts):
    """Exercise the repaired history with a real, one-time fleet expansion."""
    lanes = []
    previous = {}
    for receipt in receipts:
        queue = receipt['managedWarmQueue']
        rule = queue['rule']
        worker, = rule['placements']
        second = dict(worker, id='w20', worker='b20', operation='81', claimant='20')
        lanes.append({'receipt': receipt, 'rule': dict(rule, placements=[worker, second])})
        db = dbs['sr_led_' + receipt['jobset']]
        assert sql(db, f'SELECT count(*) FROM {HISTORY}') == '0'
        previous[db] = sql(db, f"SELECT encode(policy, 'hex') FROM {POLICY}")
        assert previous[db]
    limits = [{'name': 'cpu', 'maximum': 4}]
    config = work / f'expand-{len(lanes)}.json'
    config.write_text(json.dumps({'realizationResourceLimits': limits, 'lanes': lanes}))
    result = invoke(config, '--expand-group')
    assert result.returncode == 0, result.stderr[:300]
    updated = json.loads(result.stdout)['lanes']
    assert len(updated) == len(lanes)
    for lane, receipt in zip(lanes, updated):
        assert receipt['jobset'] == lane['receipt']['jobset']
        assert receipt['managedWarmQueue']['rule'] == lane['rule']
        assert receipt['managedWarmQueue']['destination']['resourceLimits'] == limits
        db = dbs['sr_led_' + receipt['jobset']]
        assert sql(db, f"SELECT encode(policy, 'hex') FROM {HISTORY}") == previous[db]
        current = sql(db, f"SELECT encode(policy, 'hex') FROM {POLICY}")
        assert current and current != previous[db]
    assert sql(dbs['sr_man'], 'SELECT completed FROM hydra_resource_reserved.group_migrations') == 't'


def exercise(work, setup, psql, lane, case, services, targets=None):
    """Return True for a reproduced blocker, False for a verified control."""
    label = f'{lane}_{case}'
    recreate = case.startswith('recreate_')
    path = work / 'services'
    keys = ('src_a', 'led_a', 'man') if targets and lane == 'a' else ('src_a', 'led_a', 'src_b', 'led_b', 'man')
    dbs = {f'sr_{key}': f'test_{label}_{key}' for key in keys}
    spare = f'test_{label}_spare'
    for service, db in dbs.items():
        subprocess.run(['createdb', db], check=True, timeout=15)
        services = services.replace(f'dbname={service}\n', f'dbname={db}\n')
    path.write_text(services)
    src, ledger, managed = dbs['sr_src_' + lane], dbs['sr_led_' + lane], dbs['sr_man']

    def sql(db, text):
        return subprocess.check_output([psql, '-XAtq', '-v', 'ON_ERROR_STOP=1', '-d', db, '-c', text],
                                       text=True, timeout=15).strip()

    def has(db, name):
        return sql(db, f"SELECT to_regclass('{name}') IS NOT NULL") == 't'

    def receipts():
        return int(sql(managed, f'SELECT count(*) FROM {RECEIPTS}')) if has(managed, RECEIPTS) else 0

    def invoke(config, *options, verify=False):
        args = [setup, psql, *options, config]
        if verify:
            args.append('--verify-journal')
        if targets:
            content, routes = config.read_bytes(), path.read_bytes()
        result = subprocess.run(args, check=False, capture_output=True, timeout=30)
        if targets:
            assert config.read_bytes() == content and path.read_bytes() == routes
        return result

    first = work / 'work' / 'setup-a.json'
    data = json.loads(first.read_text())
    initial = []
    fleet = []
    inspect, resume, recover = '--inspect-installation', '--continue-setup', '--recover-receipt'
    if lane == 'b':
        result = invoke(first)
        assert result.returncode == 0, result.stderr[:300]
        fleet.append(json.loads(result.stdout))
        queue = fleet[0]['managedWarmQueue']
        data = json.loads((work / 'work' / 'attach-b.json').read_text())
        data['existingManaged'] = {k: queue['destination'][k] for k in (
            'evaluationOrigin', 'realizationOrigin', 'ledgerHistory', 'pool', 'resourceLimits')}
        data['existingManaged'].update({k: queue[k] for k in ('wireHistory', 'scope')})
        initial = ['--attach-group']
        inspect, resume, recover = '--inspect-attach-installation', '--continue-attach-group', '--recover-attach-receipt'
    if case == 'lease':
        # A real controlled-intake setup, not a grouped input with an invalid flag.
        for key in ('groupedManaged', 'reserveWhileCold', 'scalerElection', 'realizationResourceLimits'):
            del data[key]
        data['issue'] = {'installation': 'a' * 64, 'holder': 'b' * 64}
    config = work / (label + '.json')
    stop_db, stop_table = (ledger, HISTORY) if case == 'history' else (src, INTENT)
    if case == 'recreate_led':
        stop_db = ledger  # after both managed and source precommits
    sql(stop_db, f"""
        CREATE FUNCTION test_cut() RETURNS event_trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF EXISTS (SELECT FROM pg_event_trigger_ddl_commands() WHERE object_identity = '{stop_table}')
          THEN RAISE EXCEPTION 'test stop at {stop_table}'; END IF;
        END $$;
        CREATE EVENT TRIGGER test_stop ON ddl_command_end WHEN TAG IN ('CREATE TABLE') EXECUTE FUNCTION test_cut();
    """)
    # Reserve a private, non-listening loopback endpoint before writing the
    # config. Neither journal verification nor the redirect changes those bytes.
    with socket.socket() as endpoint:
        endpoint.bind(('127.0.0.1', 0))
        data.update(host='127.0.0.1', port=endpoint.getsockname()[1])
        raw = json.dumps(data).encode()
        config.write_bytes(raw)
        before = receipts()
        stopped = invoke(config, *initial)
        assert stopped.returncode == 1 and not stopped.stdout and b'test stop at' in stopped.stderr, stopped.stderr[:360]
        sql(stop_db, 'DROP EVENT TRIGGER test_stop; DROP FUNCTION test_cut()')
        assert receipts() == before and not has(stop_db, stop_table)
        assert sql(managed, f'SELECT count(*) FROM {INTENT}') == str(before + 1)
        assert has(ledger, POLICY) == (case == 'history')
        if targets:
            assert before == int(lane == 'b') and f'test stop at {stop_table}'.encode() in stopped.stderr
            kind = 'setup' if lane == 'a' else 'attach-group'
            planned = verify_interruption(targets, dbs, lane, case)
            if case == 'history':
                original_policy = sql(ledger, f"SELECT encode(policy, 'hex') FROM {POLICY}")
                assert original_policy
            # No receipt exists yet. A failure here alone cannot prove that
            # receipt recovery checks policy history: it first looks up the row.
            assert has(managed, RECEIPTS) == bool(before)
            missing = (f'no installation receipt recorded for {kind} intent' if before else
                       f'installation receipt table missing for {kind} recovery')
            snapshot = targets.snapshot(dbs.values())
            refused(invoke(config, recover), missing)
            if case == 'lease':
                reason = ('cannot continue setup for leased controlled intake; '
                          'controllerTerm is not persisted in precommitted intent')
                for action in (inspect, resume):
                    refused(invoke(config, action), reason)
                assert targets.snapshot(dbs.values()) == snapshot
                print('H13 control', label, 'leased intake refused; dumps unchanged', flush=True)
                return False
            if case in ('src', 'led', 'man'):
                # The managed redirect carries the actual precommit, so a
                # missing intent cannot mask failure to check its identity.
                service = 'sr_man' if case == 'man' else f'sr_{case}_{lane}'
                displaced = dbs[service]
                template = ['--template', displaced] if case == 'man' else []
                subprocess.run(['createdb', *template, spare], check=True, timeout=20)
                snapshot.update(targets.snapshot([spare]))
                with targets.redirect(service, displaced, spare) as (actual, _):
                    role = {'src': 'source', 'led': 'ledger', 'man': 'managed'}[case]
                    sysid = planned[case + 'Identity']['sysId']
                    assert actual['sysId'] == sysid
                    reason = (f'{role} database identity changed since precommit: '
                              f'expected "{displaced}" ({sysid}), got "{spare}" ({sysid})')
                    for action in (inspect, resume):
                        refused(invoke(config, action), reason)
                targets.route(service, displaced)
            if case == 'offline':
                for action in (inspect, resume):
                    offline(invoke(config, action, verify=True), data)
            if recreate:
                # Keep the empty first target for the restoration check. A
                # replacement on this cluster can have the exact same name.
                service = f'sr_{case.removeprefix("recreate_")}_{lane}'
                identity, old_oid = targets.route(service, stop_db)
                sql(managed, f'ALTER DATABASE {stop_db} RENAME TO {spare}')
                subprocess.run(['createdb', stop_db], check=True, timeout=15)
                replacement, new_oid = targets.route(service, stop_db)
                assert replacement == identity and old_oid != new_oid
                original = snapshot
                snapshot = {db: digest for db, digest in original.items() if db != stop_db}
                snapshot.update(targets.snapshot([spare, stop_db]))
                role = 'source' if stop_db == src else 'ledger'
                replacement_db = stop_db + '_replacement'

                def restore():
                    sql(managed, f'ALTER DATABASE {stop_db} RENAME TO {replacement_db}')
                    sql(managed, f'ALTER DATABASE {spare} RENAME TO {stop_db}')
                    assert targets.route(service, stop_db) == (identity, old_oid)
                    assert targets.snapshot([stop_db])[stop_db] == original[stop_db]
        elif case in ('src', 'led'):
            subprocess.run(['createdb', spare], check=True, timeout=15)
            displaced = src if case == 'src' else ledger
            path.write_text(services.replace(f'dbname={displaced}\n', f'dbname={spare}\n'))
            assert not has(displaced, INTENT) and not has(spare, INTENT)
        verified = case == 'offline' and not targets
        status = invoke(config, inspect, verify=verified)
        guarded = recreate and status.returncode == 1
        if guarded:
            # An arbitrary error isn't evidence of an identity fence. Require
            # the same role-specific refusal from *both* operations, and check
            # every dump (including the preserved original) after each one.
            reason = (f'{role} database OID changed since precommit for "{stop_db}" '
                      f'({identity["sysId"]}): expected OID {old_oid}, got OID {new_oid}')
            for action in (inspect, resume):
                refused(status if action == inspect else invoke(config, action), reason)
                assert receipts() == before and targets.snapshot(snapshot) == snapshot, (label, action)
            restore()
            assert targets.snapshot(original) == original and not has(replacement_db, INTENT)
            snapshot = original | targets.snapshot([replacement_db])
            status = invoke(config, inspect)
        assert status.returncode == 0, status.stderr[:240]
        info = json.loads(status.stdout)
        assert info['status'] == 'interrupted_precommit' and info['resumable'] is True
        assert receipts() == before and not has(stop_db, stop_table)
        if targets:
            assert info['kind'] == kind and path.read_text() == services
            assert targets.snapshot(snapshot) == snapshot, label
        result = invoke(config, resume, verify=verified)
        assert config.read_bytes() == raw
        if verified:
            offline(result, data)
        else:
            assert result.returncode == 0 and result.stdout, result.stderr[:300]
        assert receipts() == before + 1
        if recreate:
            # Treat the first continuation's reply as lost. Recovery, inspection
            # and retry must replay it without a second installation or write.
            committed = targets.snapshot(snapshot)
            if guarded:
                assert committed[replacement_db] == snapshot[replacement_db], label
        replay = invoke(config, recover)
        assert replay.returncode == 0 and replay.stdout, replay.stderr[:240]
        if not verified:
            assert replay.stdout == result.stdout
        if targets:
            receipt = verify_receipt(targets, dbs, lane, data, planned, result.stdout)
            if case == 'offline':
                committed = targets.snapshot(dbs.values())
                for action in (inspect, resume, recover):
                    offline(invoke(config, action, verify=True), data)
                assert targets.snapshot(dbs.values()) == committed
            status = invoke(config, inspect)
            assert status.returncode == 0, status.stderr[:300]
            assert json.loads(status.stdout) == {'status': 'committed', 'kind': kind,
                                                  'resumable': False, 'receipt': receipt}
            retried = invoke(config, resume)
            assert retried.returncode == 0 and retried.stdout == replay.stdout, retried.stderr[:300]
            detail = 'exact receipt recovered; policy history and trigger present'
            if case in ('src', 'led', 'man'):
                detail = 'redirect refused, dumps unchanged; restored route resumed and replayed exactly'
            if case == 'offline':
                detail = 'verified inspect/continue refused, dumps unchanged; unverified continuation and replay exact'
            if case == 'history':
                assert sql(ledger, f"SELECT encode(policy, 'hex') FROM {POLICY}") == original_policy
                expand(work, invoke, sql, dbs, fleet + [receipt])
                detail = 'completed missing history and trigger; expansion retained the original policy'
            if recreate:
                assert receipts() == before + 1 and targets.snapshot(committed) == committed, label
                if guarded:
                    assert targets.route(service, stop_db) == (identity, old_oid)
                    detail = 'replacement refused without writes; original resumed once and replayed exactly'
                else:
                    restore()
                    refused(invoke(config, recover), f'{role} database "{stop_db}" is missing Hydra schemas')
                    assert receipts() == before + 1 and not has(stop_db, INTENT)
                    assert targets.snapshot([stop_db])[stop_db] == original[stop_db]
                    print('H13 BLOCKER', label, 'same name and cluster, OID', old_oid, '->', new_oid,
                          'resumed on replacement; original now refuses receipt recovery', flush=True)
                    return True
            print('H13 control', label, detail, flush=True)
            return False
        actual_ledger = spare if case == 'led' else ledger
        assert has(actual_ledger, HISTORY) == (case != 'history')
        if case in ('src', 'led'):
            assert has(spare, INTENT) and not has(displaced, INTENT)
            path.write_text(services)
            restored = invoke(config, recover)
            assert restored.returncode == 1 and not restored.stdout and config.read_bytes() == raw
            role = 'source' if case == 'src' else 'ledger'
            reason = f'uncaught exception: {role} database "{displaced}" is missing Hydra schemas'
            assert restored.stderr.decode().strip() == reason, restored.stderr[:300]
            assert receipts() == before + 1 and not has(displaced, INTENT)
            detail = 'continued on different database; original route now refuses recovery'
        elif case == 'history':
            assert has(ledger, POLICY) and not has(ledger, HISTORY)
            detail = 'published receipt without report_policy_history'
        elif verified:
            detail = 'inspect resumable; live check refused after receipt committed'
        else:
            detail = 'exact receipt recovered; policy history present'
        print('H13', 'control' if case == 'control' else 'BLOCKER', label, detail, flush=True)
        return case != 'control'
