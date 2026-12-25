# Isolated PostgreSQL fixture only. Execute against a fresh four-slot install
# and throw the databases away, even when the partial expansion is rejected.
def probe_fleet(*args):
    path = work / 'bound-worker.json'
    path.write_text(json.dumps(nix_cfg('workerConfig', {
        'receiptA': receipt_a, 'claimant': qa['rule']['placements'][0]['claimant'],
        'cacheBucket': 'fixture', 'region': 'us-east-2', 'signingKeyPath': str(work / 'no-signing'),
        'serviceFile': service_file, 'host': '127.0.0.1', 'port': 20070, 'directory': str(work / 'never-started'),
    })))
    return run([*probe, psql, str(path), *args])


def reserve_without_grant():
    # Clone the real schema at the same history/roster, before ANY application
    # connection is running. A pending reservation is the entire difference.
    from static_operator import Operator, initial_progress, publish

    class Reader:
        inventory = {'hosts': {'controller': {'role': 'control'}}}

        def observe(self, phase='live'):
            return observe(phase, services=str(restricted))

        def describe(self, _):
            pass

        def run(self, name, command, params):
            assert command == 'hydra-fleet-plan installation', (name, command)
            return json.dumps(nix_cfg('installation', desired | dict(saved=params['saved'], live=params['live'])))

    state = work / 'recovery'
    state.mkdir(mode=0o700)
    op = Operator(Reader(), state)
    publish(op.started, record)
    publish(op.pending, record)
    publish(state / 'public.json', {})
    publish(op.completed, dict(record=record, roster=observe('roster')))
    # Even an empty database and matching roster cannot distinguish an
    # interrupted first install from accidental loss of the retained floor.
    try:
        op.apply('checkpoint')
    except SystemExit as exc:
        assert str(exc) == 'missing progress witness; restore the latest backup', exc
    else:
        raise AssertionError('initialized a missing witness from live state')
    assert not op.progress.exists()
    # Model the reservation normally made by finalize *before* issuing the
    # roster command. Only the test harness knows this installation is new.
    publish(op.progress, initial_progress(record))
    op.apply('checkpoint')
    run([psql, '-X', '-c', 'CREATE DATABASE pristine_managed TEMPLATE managed'])
    probe_fleet('reserve')
    assert read_rows('managed', 'SELECT request_id,generation,state FROM hydra_resource_reserved.recoverable_requests').strip() == '42|0|pending'
    assert not read_rows('managed', 'SELECT 1 FROM hydra_resource_reserved.slot_grants')
    op.apply('checkpoint')
    before = op.progress.read_bytes()
    assert len(json.loads(before)['facts']['managed']) == 1
    # Idempotent repeat; no new grant or changed digest.
    probe_fleet('reserve')
    op.apply('verify')
    op.apply('checkpoint')
    assert op.progress.read_bytes() == before
    run([psql, '-X', '-c', 'ALTER DATABASE managed RENAME TO only_reservation',
         '-c', 'ALTER DATABASE pristine_managed RENAME TO managed'])
    assert observe() == initial_state
    for action in ('verify', 'checkpoint'):
        try:
            op.apply(action)
        except SystemExit as e:
            assert str(e) == 'progress regressed: managed', e
        else:
            raise AssertionError(f'{action} accepted a lost reservation')
    assert op.progress.read_bytes() == before
    print('Earlier ledger, identical bindings and no grants: rejected loss of exactly one reservation.', flush=True)


def expansion_baseline(additions, evaluator):
    # Real selected children and real cold reservations. The actual installers
    # must reject a changed topology BEFORE any roster operation.
    live = observe()
    old = live['managed']['claimants']
    assert len(old) == len(additions) == 4 and not set(old).intersection(additions)
    assert nix_cfg('installation', dict(desired, saved=record, live=live)) == record
    before = observe('progress', services=str(restricted)) if restricted else None
    grants = read_evidence(read_rows)
    assert len(grants['builds']) == len(grants['children']) == len(burst)
    assert all(r[6] and r[5] == 0 for r in grants['builds'])

    def reject_eight(state):
        arg = work / 'migrate.json'
        arg.write_text(json.dumps(dict(desired, saved=record, live=state)))
        result = subprocess.run([evaluator, 'installation', str(arg)], text=True, capture_output=True, timeout=20)
        assert result.returncode and ('Live fleet' in result.stderr or 'Desired configuration' in result.stderr), result.stderr

    reject_eight(live)
    ids = sorted(old + additions, key=int)
    epoch_sql = 'SELECT epoch FROM hydra_resource_reserved.warm_fleet'
    epoch = int(read_rows('managed', epoch_sql))
    def gates():
        return dict(json.loads(read_rows('managed', '''
            SELECT json_agg(json_build_array(claimant::text, encode(instance,'hex')) ORDER BY claimant)
            FROM hydra_resource_reserved.warm_workers''')))

    original = gates()
    assert sorted(original, key=int) == old
    return live, before, grants, reject_eight, ids, epoch_sql, epoch, gates, original
