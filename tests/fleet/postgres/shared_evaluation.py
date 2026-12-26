import json
import socket
import subprocess

from runner import SELECTION, DemoRun
from settlement import exact_evaluations, read_evidence

from .evaluator_retirement import retire_evaluation, stop_evaluator_group
from .fleet import Fleet, Installation, Services
from .runtime import run, wait_for
from .transfer_audit import check_transfer_audit

# Fresh shared-v1 only. The two jobsets still own separate invocation ranges
# and ledgers. Only the physical journal depends on the attempt number.
_OTHER_JOURNAL = 'hydra-journal-v1:' + 'f' * 64


def check_shared_installation(install: Installation):
    lab = install.lab
    from copy import deepcopy
    assert install.record['evaluationRouting'] == 'shared-v1' and install.record['successors'] == {'a': 'b', 'b': 'b'}
    assert install.record['authorities'] == install.authorities
    args = dict(receiptA=install.receipt_a, receiptB=install.receipt_b, authorities=install.authorities)
    assert lab.nix_cfg('installationFingerprint', args) == install.record['safety_fingerprint']
    assert _OTHER_JOURNAL not in install.authorities
    changed = args | {'authorities': [install.authorities[0], _OTHER_JOURNAL]}
    assert lab.nix_cfg('installationFingerprint', changed) != install.record['safety_fingerprint']
    assert lab.nix_cfg('installation', dict(install.desired, saved=install.record, live=install.initial_state)) == install.record
    install.refuse('No legacy adoption into shared evaluation', adoptLegacy=True)
    redirected = deepcopy(install.record)
    for lane in 'ab':
        redirected['receipt_' + lane]['port'] = install.eval_ports[1]
    install.refuse('Desired configuration', saved=redirected)
    paired = deepcopy(install.record)
    paired['receipt_b']['managedWarmQueue']['rule']['authority'] = install.authorities[1]
    install.refuse('Desired configuration', saved=paired)
    for key in ('evaluationRouting', 'successors'):
        install.refuse('Unsupported or changed installation', saved={k: v for k, v in install.record.items() if k != key})
    install.refuse('Unsupported or changed installation', saved=install.record | {'successors': {'a': 'b', 'b': 'a'}})


def shared_delivery(fleet: Fleet, services: Services, request):
    install = fleet.install
    lab = fleet.lab
    from concurrent.futures import ThreadPoolExecutor

    members = fleet.configs['gateway.json']['remote']['managedWarmQueues']
    assert [m['jobset'] for m in members] == ['a', 'b']
    for member, receipt in zip(members, (install.receipt_a, install.receipt_b)):
        lane = member['jobset']
        poll = fleet.configs[f'reconcile-{lane}.json']
        primary = member['remote']['evaluator']
        assert all((x['host'], x['port']) == ('localhost', install.eval_ports[0]) for x in (receipt, poll, primary))
        assert receipt['managedWarmQueue']['rule']['authority'] == primary['authority'] == install.authorities[0]
        peer = member['managedSuccessor']
        assert poll['managedSuccessor'] == peer
        assert (peer['host'], peer['port'], peer['authority']) == ('localhost', install.eval_ports[1], install.authorities[1])

    def together(action):
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(action, 'ab'))  # propagate both pollers' failures

    def visit(lane):
        return run([fleet.reconciler, '--visit-roster', str(fleet.cfg_files[f'reconcile-{lane}.json'])])

    def advance(stage, ready):
        def drive(lane):
            def step():
                visit(lane)
                return ready(lane)
            wait_for(step, f'{lane}: did not reach {stage}')
        together(drive)

    def start(label, first):
        pair = {}
        for lane, offset in [('a', 0), ('b', 1000)]:
            (lab.work / f'{lane}.nix.release').unlink()
            (lab.work / f'{lane}.nix.done').touch()
            token = f'{label}-{lane}'
            (lab.work / f'{lane}.nix').write_text(token)
            pair[lane] = DemoRun(request, lane, token, force=True)
            assert pair[lane].run_id == first + offset
        # Both producers must overlap. Only the unrelated ci.prefix has been
        # ingested; neither an abandoned Begin nor an already selected job.
        advance('primary prefix', lambda lane: lab.read_rows('ledger_' + lane,
                f'SELECT frontier,total FROM hydra_resource_reserved.report_cursor '
                f'WHERE request_id={pair[lane].run_id} AND operation=3').strip() == '1|')
        return pair

    def release():
        for lane in 'ab':
            (lab.work / f'{lane}.nix.release').touch()

    loss = start('loss', 1)
    rescued = tuple(r.run_id for r in loss.values())
    before = read_evidence(lab.read_rows)
    assert not before['children'] and not before['builds'] and not before['lanes']['b']['attempts']
    assert [row[:5] for row in before['lanes']['a']['attempts']] == [[rid, 0, False, 1, None] for rid in rescued]
    for lane, job in loss.items():
        ledger = before['lanes'][lane]
        [grant] = ledger['ledger']
        assert grant[:7] == [job.run_id, 0, 'pending', 3, 3, 0, True] and not ledger['successors']

    # A valid but different recovery identity cannot resume either installed
    # roster. Check the cursors too: a failed visit must not skip a trigger.
    for lane in 'ab':
        cursor = 'SELECT revision,marker FROM hydra_resource_reserved.trigger_cursor'
        prior = lab.read_rows('ledger_' + lane, cursor)
        changed = json.loads(fleet.cfg_files[f'reconcile-{lane}.json'].read_text())
        changed['managedSuccessor']['authority'] = _OTHER_JOURNAL
        path = lab.work / f'changed-{lane}.json'
        path.write_text(json.dumps(changed))
        reply = subprocess.run([fleet.reconciler, '--visit-roster', str(path)], text=True, capture_output=True, timeout=12)
        assert reply.returncode == 1 and not reply.stdout and 'missing or malformed cursor' in reply.stderr, reply
        assert prior and lab.read_rows('ledger_' + lane, cursor) == prior
    assert read_evidence(lab.read_rows) == before

    # One supervised process group, one termination observation, two grants.
    pid = stop_evaluator_group(fleet, services.eval_a, 'a')
    proof = ['--host-termination', 'local-group', f'local-a-{pid}', f'killed-group-{pid}']
    advance('recovery prefix', lambda lane: lab.read_rows('journal_b',
            f'SELECT next_ordinal FROM hydra_evaluation_journal.attempts '
            f'WHERE invocation={loss[lane].run_id} AND number=1 AND outcome IS NULL').strip() == '1')
    opened = read_evidence(lab.read_rows)
    assert not opened['children'] and opened['lanes']['a']['attempts'] == before['lanes']['a']['attempts']
    for lane, job in loss.items():
        [edge] = opened['lanes'][lane]['successors']
        assert edge[:4] == [job.run_id, 0, 3, 4] and edge[5:7] == [None, None]
    release()
    advance('ticket delivery', lambda lane: lab.read_rows('ledger_' + lane,
            'SELECT count(*) FROM hydra_resource_reserved.successor_delivery').strip() == '1')
    wait_for(lambda: lab.read_rows('journal_b', 'SELECT count(*) FROM hydra_evaluation_journal.attempts '
                               'WHERE outcome IS NOT NULL').strip() == '2', 'successors not sealed')

    def derivation(r):
        return '/nix/store/' + '1' * 32 + f'-fleet-{r.trigger_id}.drv'

    def check(jobs, held):
        snapshot = read_evidence(lab.read_rows)
        expected = {r.run_id: (r.lane, r.trigger_id) for r in jobs}
        chosen, charges = exact_evaluations(snapshot, expected, rescued, shared=True, prefixes='ab', prefix='prefix')
        assert charges == held and not snapshot['builds']
        assert chosen == {r.run_id: derivation(r) for r in jobs}
        return snapshot

    jobs = list(loss.values())
    delivered = check(jobs, [(rid, n, 3 + n) for rid in rescued for n in (0, 1)])
    for r in jobs:
        r.replay()
    assert read_evidence(lab.read_rows) == delivered
    for r in jobs:
        retire_evaluation(fleet, r.lane, r.run_id, r.trigger_id, (r.lane, r.run_id, 3, proof))
    settled = check(jobs, [])
    for r in jobs:
        check_transfer_audit(fleet, r.lane, r.run_id, 'external-termination', shared_primary=True)
    assert read_evidence(lab.read_rows) == settled

    returning = lab.spawn(services.eval_a.args, env=lab.evaluator_env)

    def listening():
        assert returning.poll() is None
        try:
            with socket.create_connection(('127.0.0.1', install.eval_ports[0]), timeout=1):
                return True
        except ConnectionRefusedError:
            return False

    wait_for(listening, 'primary did not return')
    together(visit)
    assert read_evidence(lab.read_rows) == settled
    fresh = start('ordinary', 2)
    release()
    advance('ordinary settlement', lambda lane: lab.read_rows('ledger_' + lane,
            f'SELECT state FROM hydra_resource_reserved.recoverable_requests '
            f'WHERE request_id={fresh[lane].run_id}').strip() == 'succeeded')
    jobs.extend(fresh.values())
    final = check(jobs, [])
    # Fresh ordinary work can add rows but cannot replace the prior evidence.
    for lane, tables in settled['lanes'].items():
        for name, rows in tables.items():
            assert all(row in final['lanes'][lane][name] for row in rows), (lane, name)
    assert all(row in final['children'] for row in settled['children'])
    for r in jobs:
        r.replay()
        state = r.read()
        [build] = state['builds']
        assert state['evaluation']['status'] == 'succeeded' and state['status'] == build['status'] == 'pending'
        assert build['selection'] == SELECTION and build['derivationPath'] == derivation(r) and not build.get('reportedPath')
    for _ in range(2):
        together(visit)
    assert read_evidence(lab.read_rows) == final
    live = lab.observe()
    assert live == install.initial_state and lab.nix_cfg('installation', dict(install.desired, live=live, saved=install.record)) == install.record
    print('Shared evaluation: both profiles on one primary, two authorized recoveries on one peer, '
          'four delivered children, exact replay and no remaining evaluator holds. No builds run.', flush=True)

    # Sharing the producer pool does NOT make the two four-unit admission
    # limits fungible. Hold four A producers, visit the fifth twice while B
    # is idle and prove B can still start on that very same primary process.
    def held(lane):
        rows = lab.read_rows('ledger_' + lane, 'SELECT request_id FROM hydra_resource_reserved.slot_grants '
                         'WHERE held ORDER BY request_id')
        return [int(r) for r in rows.splitlines()]

    def blocked(lane, count):
        (lab.work / f'{lane}.nix.release').unlink()
        (lab.work / f'{lane}.nix').write_text(f'burst-{lane}')
        return [DemoRun(request, lane, f'burst-{lane}-{i}', force=True) for i in range(count)]

    def wait_primary(lane, ids):
        def pending():
            visit(lane)
            return held(lane) == ids and lab.read_rows('journal_a',
                'SELECT count(*) FROM hydra_evaluation_journal.attempts WHERE number=0 AND next_ordinal=1 '
                'AND outcome IS NULL AND invocation IN (' + ','.join(map(str, ids)) + ')').strip() == str(len(ids))
        wait_for(pending, f'{lane}: concurrent primary producers not established')

    burst = blocked('a', 5)
    assert [r.run_id for r in burst] == list(range(3, 8))
    wait_primary('a', [3, 4, 5, 6])
    seen = [visit('a').splitlines()[0] for _ in range(14)]
    assert seen.count('invocation 7 advanced') == 2, seen
    assert held('a') == [3, 4, 5, 6] and not held('b')
    burst[-1].replay()
    burst.extend(blocked('b', 1))
    wait_primary('b', [1003])
    busy = read_evidence(lab.read_rows)
    assert held('a') == [3, 4, 5, 6] and held('b') == [1003] and returning.poll() is None
    assert [r[0] for r in busy['lanes']['a']['attempts'] if r[4] is None and r[0] not in rescued] == [3, 4, 5, 6, 1003]
    assert busy['lanes']['b']['attempts'] == final['lanes']['b']['attempts']
    assert not any(r[0] == 7 for r in busy['lanes']['a']['ledger'])
    assert busy['children'] == final['children']
    release()
    jobs.extend(burst)

    def delivered(lane):
        # A single held-round scan can mark *several* parents terminal.
        # Delivery, however, follows the roster one invocation at a time.
        # Keep visiting until the last parent has its own child too.
        ids = {r.run_id for r in jobs if r.lane == lane}
        if held(lane):
            return False
        settled_ids = lab.read_rows('ledger_' + lane,
            "SELECT request_id FROM hydra_resource_reserved.recoverable_requests WHERE state='succeeded'")
        children = lab.read_rows('managed', 'SELECT invocation FROM hydra_realization_registration.bindings')
        return ids == set(map(int, settled_ids.splitlines())) and ids <= set(map(int, children.splitlines()))

    advance('burst settlement and child delivery', delivered)
    # Report content comes from a single stable source per profile. Six
    # registrations, not six unique derivations. Never change source in flight.
    snapshot = read_evidence(lab.read_rows)
    chosen, charges = exact_evaluations(snapshot, {r.run_id: (r.lane, r.trigger_id) for r in jobs},
                                         rescued, shared=True, prefixes='ab', prefix='prefix')
    assert not charges and not snapshot['builds']
    assert chosen == {r.run_id: (derivation(r) if r not in burst else
                                '/nix/store/' + '1' * 32 + f'-fleet-burst-{r.lane}.drv') for r in jobs}
    for r in burst:
        r.replay()
    assert read_evidence(lab.read_rows) == snapshot
    print('Shared saturation: A held four and queued its fifth while B was idle; B started on the same '
          'primary. All six delivered and replayed with zero evaluator holds.', flush=True)
