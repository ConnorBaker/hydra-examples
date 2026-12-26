import json
import subprocess

from settlement import read_evidence

from .fleet import Fleet
from .history import history_state
from .runtime import wait_for


# Original v1 client only. A sealed evaluation without the requested job
# cannot settle, even after its dead predecessor has been retired.
def v1_disposition(fleet: Fleet, scenario, loss, proof, frozen, advance):
    import static_operator as op

    lab = fleet.lab
    from copy import deepcopy
    expected = deepcopy(frozen)
    retire, settle = 'retire-grouped-predecessor', 'settle-grouped-successor'
    missing = 'selection ticket is required before settlement'

    def unchanged():
        assert read_evidence(lab.read_rows) == expected
        assert not lab.read_rows('ledger_b', 'SELECT 1 FROM hydra_resource_reserved.successor_selection')
        assert not expected['builds'] and not expected['children']

    def call(action, *args, refuse=None):
        reply = subprocess.run([fleet.reconciler, '--' + action, str(lab.work / 'succ-b.json'), loss.trigger_id, *args],
                               text=True, capture_output=True, timeout=15)
        if refuse:
            assert reply.returncode == 1 and not reply.stdout and refuse in reply.stderr, reply
            unchanged()
            return
        assert reply.returncode == 0 and not reply.stderr, reply
        return json.loads(reply.stdout)

    def failed_without_admission():
        # The gateway checks retained reports asynchronously. Its terminal
        # verdict is not a settlement of the successor on the ledger.
        result = loss.read()
        assert result['evaluation']['status'] == 'succeeded' and result['builds'] == [], result
        if result['status'] == 'pending':
            assert result['message'] == 'Checking the retained evaluator reports', result
            return False
        assert result['status'] == 'failed' and result['message'] == 'Some selected outputs have no accepted admission', result
        return True

    def balances(count):
        rows = {db: json.loads(lab.read_rows(db, 'SET ROLE hydra_observer; SELECT row_to_json(b) '
                                             'FROM fleet_evidence.balances b')) for db in op.LEDGERS}
        clear = dict(unfinished=0, held=0, unpaired=0)
        assert rows == dict(ledger_a=clear, ledger_b=dict(clear, unfinished=1, held=count), managed=clear), rows
        return rows

    def retirements():
        return lab.read_rows('ledger_b', '''SELECT request_id,generation,predecessor,successor,mode,convert_from(evidence,'UTF8')
                                       FROM hydra_resource_reserved.predecessor_retirements''').splitlines()

    live = lab.observe()
    for lane in 'ab':
        policy = live['lanes'][lane]['ledger']['policy'][1]
        assert policy[0]['stream'] == policy[1][0][0]['stream'] == 'registration-v1'
    assert proof[:2] == ['--host-termination', 'local-group']
    assert not retirements()
    initial = balances(2)
    call(settle, refuse=missing)
    call(retire, *proof[:-1], 'timeout', refuse='invalid termination proof')
    call(retire, '--predecessor-quiescent', refuse='predecessor journal')
    assert not retirements() and balances(2) == initial

    for first in (True, False):
        reply = call(retire, *proof)
        assert reply == dict(request='1001', generation='0', mode='external-termination',
                             status='retired', operation='3', released=first), reply
        if first:
            # Only assignment 0 may change, and only its held bit.
            expected['lanes']['b']['ledger'][0][6] = False
            [saved] = retirements()
            assert saved.startswith('1001|0|3|4|external-termination|')
            tag, provider, instance, actor, token = saved.split('|')[-1].split(':')
            assert tag == 'host-terminated' and actor.startswith('eval-') and [provider, instance, token] == proof[1:]
        assert retirements() == [saved]
        unchanged()
        held = balances(1)
        call(settle, refuse=missing)
        call(retire, *proof[:-1], proof[-1] + '-different', refuse='conflicting predecessor retirement evidence')
        assert advance()
        loss.replay()
        wait_for(failed_without_admission, 'v1 retained report accounting did not finish', seconds=12)
        assert retirements() == [saved] and balances(1) == held
        unchanged()

    # Real packaged verifier: reject the source *before* looking for a
    # target. Missing output is not a receipt and the old slot is not free.
    state = lab.work / 'retiring'
    _, checkpoint = history_state(fleet, state)
    checkpoint()
    archive = state / 'handover.json'
    result = subprocess.run([lab.paths['history_client'], 'seal', archive, state, lab.work / 'absent-target', str(fleet.gw_port)],
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 1 and not result.stdout and not archive.exists(), result
    assert result.stderr.strip() == 'outstanding ledger obligations: ' + json.dumps(held, sort_keys=True), result.stderr
    assert retirements() == [saved] and balances(1) == held
    unchanged()
    print('H8 v1:', scenario, 'retired 3 once; successor 4 pending, two holds -> one;',
          'no ticket, child or realization hold; archive refused', flush=True)
