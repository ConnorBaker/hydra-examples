import json
import subprocess

from settlement import read_evidence

from .fleet import Fleet
from .runtime import run


# Isolated PostgreSQL fixture only. Execute against a fresh four-slot install
# and throw the databases away, even when the partial expansion is rejected.
def probe_fleet(fleet: Fleet, *args):
    install = fleet.install
    lab = fleet.lab
    path = lab.work / 'bound-worker.json'
    path.write_text(json.dumps(lab.nix_cfg('workerConfig', {
        'receiptA': install.receipt_a, 'claimant': install.qa['rule']['placements'][0]['claimant'],
        'cacheBucket': 'fixture', 'region': 'us-east-2', 'signingKeyPath': str(lab.work / 'no-signing'),
        'serviceFile': lab.service_file, 'host': '127.0.0.1', 'port': 20070, 'directory': str(lab.work / 'never-started'),
    })))
    return run([*lab.lean('expansion_probe'), lab.psql, str(path), *args])


def reserve_without_grant(fleet: Fleet):
    install = fleet.install
    lab = fleet.lab
    # Clone the real schema at the same history/roster, before ANY application
    # connection is running. A pending reservation is the entire difference.
    from static_operator import Operator, initial_progress, publish

    class Reader:
        inventory = {'hosts': {'controller': {'role': 'control'}}}

        def observe(self, phase='live'):
            return lab.observe(phase, services=str(fleet.restricted))

        def describe(self, _):
            pass

        def run(self, name, command, params):
            assert command == 'hydra-fleet-plan installation', (name, command)
            return json.dumps(lab.nix_cfg('installation', install.desired | dict(saved=params['saved'], live=params['live'])))

    state = lab.work / 'recovery'
    state.mkdir(mode=0o700)
    op = Operator(Reader(), state)
    publish(op.started, install.record)
    publish(op.pending, install.record)
    publish(state / 'public.json', {})
    publish(op.completed, dict(record=install.record, roster=lab.observe('roster')))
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
    publish(op.progress, initial_progress(install.record))
    op.apply('checkpoint')
    run([lab.psql, '-X', '-c', 'CREATE DATABASE pristine_managed TEMPLATE managed'])
    probe_fleet(fleet, 'reserve')
    assert lab.read_rows('managed', 'SELECT request_id,generation,state FROM hydra_resource_reserved.recoverable_requests').strip() == '42|0|pending'
    assert not lab.read_rows('managed', 'SELECT 1 FROM hydra_resource_reserved.slot_grants')
    op.apply('checkpoint')
    before = op.progress.read_bytes()
    assert len(json.loads(before)['facts']['managed']) == 1
    # Idempotent repeat; no new grant or changed digest.
    probe_fleet(fleet, 'reserve')
    op.apply('verify')
    op.apply('checkpoint')
    assert op.progress.read_bytes() == before
    run([lab.psql, '-X', '-c', 'ALTER DATABASE managed RENAME TO only_reservation',
         '-c', 'ALTER DATABASE pristine_managed RENAME TO managed'])
    assert lab.observe() == install.initial_state
    for action in ('verify', 'checkpoint'):
        try:
            op.apply(action)
        except SystemExit as e:
            assert str(e) == 'progress regressed: managed', e
        else:
            raise AssertionError(f'{action} accepted a lost reservation')
    assert op.progress.read_bytes() == before
    print('Earlier ledger, identical bindings and no grants: rejected loss of exactly one reservation.', flush=True)


def expansion_baseline(fleet: Fleet, burst: dict, additions, evaluator):
    install = fleet.install
    lab = fleet.lab
    # Real selected children and real cold reservations. The actual installers
    # must reject a changed topology BEFORE any roster operation.
    live = lab.observe()
    old = live['managed']['claimants']
    assert len(old) == len(additions) == 4 and not set(old).intersection(additions)
    assert lab.nix_cfg('installation', dict(install.desired, saved=install.record, live=live)) == install.record
    before = lab.observe('progress', services=str(fleet.restricted)) if fleet.restricted else None
    grants = read_evidence(lab.read_rows)
    assert len(grants['builds']) == len(grants['children']) == len(burst)
    assert all(r[6] and r[5] == 0 for r in grants['builds'])

    def reject_eight(state):
        arg = lab.work / 'migrate.json'
        arg.write_text(json.dumps(dict(install.desired, saved=install.record, live=state)))
        result = subprocess.run([evaluator, 'installation', str(arg)], text=True, capture_output=True, timeout=20)
        assert result.returncode and ('Live fleet' in result.stderr or 'Desired configuration' in result.stderr), result.stderr

    reject_eight(live)
    ids = sorted(old + additions, key=int)
    epoch_sql = 'SELECT epoch FROM hydra_resource_reserved.warm_fleet'
    epoch = int(lab.read_rows('managed', epoch_sql))
    def gates():
        return dict(json.loads(lab.read_rows('managed', '''
            SELECT json_agg(json_build_array(claimant::text, encode(instance,'hex')) ORDER BY claimant)
            FROM hydra_resource_reserved.warm_workers''')))

    original = gates()
    assert sorted(original, key=int) == old
    return live, before, grants, reject_eight, ids, epoch_sql, epoch, gates, original
