import json
import subprocess

from settlement import read_evidence

from .fleet import Fleet
from .runtime import run


# A real v1 installation with five deliveries and a held transfer. Exercise
# the current installer as a read-only refusal. Never change old records,
# policies, cursors, or deployment flags to accommodate a new client.
def require_registration_refusal(visits):
    # Only this exact result is the supported incompatibility. An unexpected
    # success would also require an explicit review of migration semantics.
    expected = (1, '', 'uncaught exception: PostgreSQL query failed (SQLSTATE P0001): '
                       'missing bound scheduler roster')
    assert list(visits) == ['a', 'b'], 'both original lanes must be exercised'
    for lane, result in visits.items():
        actual = result.returncode, result.stdout, result.stderr.removesuffix('\n')
        assert actual == expected, (lane, 'expected read-only refusal of a v1 roster', actual)
    print('H8: confirmed exact P0001 refusal on both lanes after v1 release and delivery audit', flush=True)


def compare_registration(fleet: Fleet, snapshot, held_evaluations, evaluate, new_client):
    install = fleet.install
    lab = fleet.lab
    assert held_evaluations == [(2, 0, 3), (2, 1, 4)]

    def witness():
        assert read_evidence(lab.read_rows) == snapshot
        live = lab.observe()
        assert lab.nix_cfg('installation', dict(install.desired, saved=install.record, live=live)) == install.record
        return live, lab.observe('roster', services=str(fleet.restricted)), (None if lab.options.upgrading else
            lab.observe('progress', services=str(fleet.restricted)))

    original = witness()
    for lane in 'ab':
        policy = original[0]['lanes'][lane]['ledger']['policy'][1]
        assert policy[0]['stream'] == policy[1][0][0]['stream'] == 'registration-v1'
    for options in (dict(saved=install.record), dict(saved=install.legacy, adoptLegacy=True)):
        check = lab.work / 'check-v2.json'
        check.write_text(json.dumps(dict(install.desired, live=original[0]) | options))
        refused = subprocess.run([evaluate, 'installation', str(check)], text=True, capture_output=True, timeout=20)
        assert refused.returncode and not refused.stdout and 'Desired configuration' in refused.stderr, refused
        assert witness() == original
    print('v2 installer refused both adoption paths on genuine registration-v1 ledgers; no state change', flush=True)
    if not new_client:
        return {}
    assert new_client != fleet.reconciler

    def cursors():
        # The operator's roster witness pins scopes, not changing revisions
        # or markers. Original visits may advance them; refused ones may not.
        sql = """SELECT json_build_array(
            (SELECT row_to_json(t) FROM hydra_resource_reserved.trigger_cursor t),
            (SELECT row_to_json(h) FROM hydra_resource_reserved.held_cursor h))"""
        both = [json.loads(lab.read_rows('ledger_' + lane, sql)) for lane in 'ab']
        assert all(c and 'revision' in c and 'marker' in c for pair in both for c in pair)
        return both

    visits = {}
    for lane in 'ab':
        installed = fleet.cfg_files[f'reconcile-{lane}.json']
        run([fleet.reconciler, '--visit-roster', str(installed)])
        assert witness() == original
        policy = json.loads(installed.read_text())
        assert policy.pop('managedSuccessorPolling') == 'auto-select-group'
        policy['managedSuccessorPolicy'] = dict(autoSelect=True, repair=True, autoSettle=False)
        translated = lab.work / f'next-{lane}.json'
        translated.write_text(json.dumps(policy))
        before = cursors()
        result = subprocess.run([new_client, '--visit-roster', str(translated)], text=True,
                                capture_output=True, timeout=30)
        assert witness() == original
        assert cursors() == before, (lane, 'incompatible client advanced an installed cursor')
        print('H8 v1 -> v2:', lane, 'original 0, translated', result.returncode,
              result.stderr.strip(), 'five deliveries, holds, rosters and cursors unchanged', flush=True)
        visits[lane] = result
    for lane in 'ab':
        run([fleet.reconciler, '--visit-roster', str(fleet.cfg_files[f'reconcile-{lane}.json'])])
        assert witness() == original
    return visits
