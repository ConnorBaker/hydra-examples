import subprocess

from settlement import read_evidence

from .fleet import Fleet
from .runtime import Lab, run


# Genuine older histories. Only replace the maintenance / polling clients,
# never provision the ledgers, reissue setup or edit a saved receipt.
def retirement_table(lab: Lab):
    return lab.read_rows('ledger_a', "SELECT to_regclass('hydra_resource_reserved.predecessor_retirements') IS NOT NULL").strip() == 't'


def switch_controller(fleet: Fleet, snapshot, held_evaluations, reconciler, scheduler):
    install = fleet.install
    lab = fleet.lab
    assert reconciler != fleet.reconciler and scheduler != fleet.scheduler
    assert held_evaluations == [(2, 0, 3), (2, 1, 4)] and not retirement_table(lab)
    assert lab.nix_cfg('installation', dict(install.desired, saved=install.record, live=lab.observe())) == install.record
    run([reconciler, '--visit-roster', str(fleet.cfg_files['reconcile-a.json'])])
    assert read_evidence(lab.read_rows) == snapshot and not retirement_table(lab)
    print('H8 upgrade: previous five registrations, held transfer and no retirement table; new visit preserved all', flush=True)
    return reconciler, scheduler


def verify_transition(fleet: Fleet, burst: dict):
    install = fleet.install
    lab = fleet.lab
    assert retirement_table(lab)
    old = read_evidence(lab.read_rows)
    run([fleet.scheduler, 'schedule-managed-warm-shared-group', str(fleet.cfg_files['shared-schedule.json']), '--once'])
    for lane in 'ab':
        run([fleet.reconciler, '--visit-roster', str(fleet.cfg_files[f'reconcile-{lane}.json'])])
        burst[lane].replay()
    assert read_evidence(lab.read_rows) == old
    assert lab.nix_cfg('installation', dict(install.desired, saved=install.record, live=lab.observe())) == install.record
    assert lab.read_rows('ledger_a', """SELECT count(*) FROM pg_trigger WHERE tgname='retain_predecessor_retirement'
        AND tgrelid = 'hydra_resource_reserved.predecessor_retirements'::regclass AND tgenabled='O'""").strip() == '1'
    print('H8 upgrade: on-demand retirement table + retention trigger; old installation, new schedule and both visits verified', flush=True)
    # No lane-B transfer, so no on-demand table. The new observer must
    # distinguish this from an empty history rather than silently skipping B.
    table = "SELECT to_regclass('hydra_resource_reserved.predecessor_retirements') IS NOT NULL"
    assert lab.read_rows('ledger_b', table).strip() == 'f'
    saved = {db: lab.read_rows(db, 'SET ROLE hydra_observer; SELECT digest FROM fleet_evidence.progress ORDER BY digest').splitlines()
             for db in ('ledger_a', 'ledger_b')}
    partial = subprocess.run([lab.psql, '-X', '-f', lab.paths['retirement_sql']], capture_output=True, text=True, timeout=15)
    assert partial.returncode and 'predecessor_retirements' in partial.stderr and 'does not exist' in partial.stderr, partial.stderr
    lab.observe('progress', ok=False, services=str(fleet.restricted))
    for lane in 'bab':
        run([lab.paths['upgrade_lean'], '--run', lab.paths['install_retirement'], lab.psql, str(lab.work / f'succ-{lane}.json')])
        assert read_evidence(lab.read_rows) == old
    assert lab.read_rows('ledger_b', table).strip() == 't'
    for name in ('ledger_a', 'ledger_b'):
        assert lab.read_rows(name, """SELECT count(*) FROM pg_trigger WHERE tgname='retain_predecessor_retirement'
            AND tgrelid = 'hydra_resource_reserved.predecessor_retirements'::regclass AND tgenabled='O'""").strip() == '1'
    for _ in range(2):
        run([lab.psql, '-X', '-f', lab.paths['retirement_sql']])
        run([lab.psql, '-X', '-f', lab.paths['delivery_sql']])
    floor = lab.observe('progress', services=str(fleet.restricted))
    assert floor['ledger_b'] == saved['ledger_b']
    assert len(floor['ledger_a']) == len(saved['ledger_a']) + 1 and set(saved['ledger_a']) < set(floor['ledger_a'])
    print('H8 upgrade: partial observer refused; public installRetirement twice, old digests preserved, one retirement', flush=True)
