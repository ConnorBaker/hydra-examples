# Genuine older histories. Only replace the maintenance / polling clients,
# never provision the ledgers, reissue setup or edit a saved receipt.
def retirement_table():
    return read_rows('ledger_a', "SELECT to_regclass('hydra_resource_reserved.predecessor_retirements') IS NOT NULL").strip() == 't'


def switch_controller(reconciler, scheduler):
    assert reconciler != reconciler_bin and scheduler != scheduler_bin
    assert held_evaluations == [(2, 0, 3), (2, 1, 4)] and not retirement_table()
    assert nix_cfg('installation', dict(desired, saved=record, live=observe())) == record
    run([reconciler, '--visit-roster', str(cfg_files['reconcile-a.json'])])
    assert read_evidence(read_rows) == snapshot and not retirement_table()
    print('H8 upgrade: previous five registrations, held transfer and no retirement table; new visit preserved all', flush=True)
    return reconciler, scheduler


def verify_transition():
    assert retirement_table()
    old = read_evidence(read_rows)
    run([scheduler_bin, 'schedule-managed-warm-shared-group', str(cfg_files['shared-schedule.json']), '--once'])
    for lane in 'ab':
        run([reconciler_bin, '--visit-roster', str(cfg_files[f'reconcile-{lane}.json'])])
        burst[lane].replay()
    assert read_evidence(read_rows) == old
    assert nix_cfg('installation', dict(desired, saved=record, live=observe())) == record
    assert read_rows('ledger_a', """SELECT count(*) FROM pg_trigger WHERE tgname='retain_predecessor_retirement'
        AND tgrelid = 'hydra_resource_reserved.predecessor_retirements'::regclass AND tgenabled='O'""").strip() == '1'
    print('H8 upgrade: on-demand retirement table + retention trigger; old installation, new schedule and both visits verified', flush=True)
    # No lane-B transfer, so no on-demand table. The new observer must
    # distinguish this from an empty history rather than silently skipping B.
    table = "SELECT to_regclass('hydra_resource_reserved.predecessor_retirements') IS NOT NULL"
    assert read_rows('ledger_b', table).strip() == 'f'
    saved = {db: read_rows(db, 'SET ROLE hydra_observer; SELECT digest FROM fleet_evidence.progress ORDER BY digest').splitlines()
             for db in ('ledger_a', 'ledger_b')}
    partial = subprocess.run([psql, '-X', '-f', retirement_sql], capture_output=True, text=True, timeout=15)
    assert partial.returncode and 'predecessor_retirements' in partial.stderr and 'does not exist' in partial.stderr, partial.stderr
    observe('progress', ok=False, services=str(restricted))
    for lane in 'bab':
        run([*install_retirement, psql, str(work / f'succ-{lane}.json')])
        assert read_evidence(read_rows) == old
    assert read_rows('ledger_b', table).strip() == 't'
    for name in ('ledger_a', 'ledger_b'):
        assert read_rows(name, """SELECT count(*) FROM pg_trigger WHERE tgname='retain_predecessor_retirement'
            AND tgrelid = 'hydra_resource_reserved.predecessor_retirements'::regclass AND tgenabled='O'""").strip() == '1'
    for _ in range(2):
        run([psql, '-X', '-f', retirement_sql])
        run([psql, '-X', '-f', delivery_sql])
    floor = observe('progress', services=str(restricted))
    assert floor['ledger_b'] == saved['ledger_b']
    assert len(floor['ledger_a']) == len(saved['ledger_a']) + 1 and set(saved['ledger_a']) < set(floor['ledger_a'])
    print('H8 upgrade: partial observer refused; public installRetirement twice, old digests preserved, one retirement', flush=True)
