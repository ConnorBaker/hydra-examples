import json
import os
import subprocess
import sys
from pathlib import Path

from settlement import _BUILDS, _CHILDREN, _REGISTRATIONS, read_evidence, unique_by

from .fleet import Fleet
from .runtime import free_port, run, wait_for


# Disposable two-slot PostgreSQL fixture. No Pod, Nix build or executor starts.
def observer_row(fleet: Fleet, db, view):
    lab = fleet.lab
    env = os.environ | {'PGSERVICEFILE': str(fleet.restricted), 'PGOPTIONS': '-c default_transaction_read_only=on'}
    return json.loads(run([lab.psql, '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-d', 'service=' + db, '-c',
                           f'SELECT row_to_json(b) FROM fleet_evidence.{view} b'], env=env))


def before_reconciliation(fleet: Fleet, burst: dict):
    lab = fleet.lab
    from hashlib import sha256

    # Real trigger receipts exist but neither reconciler has run yet.
    for lane in ('a', 'b'):
        rows = lab.read_rows('source_' + lane, _REGISTRATIONS).splitlines()
        assert len(rows) == 1 and json.loads(rows[0])[:2] == [burst[lane].run_id, 'burst-' + lane]
        expected = sha256(str(burst[lane].run_id).encode()).hexdigest()
        source = observer_row(fleet, 'source_' + lane, 'delivery')
        (identity, registration, selected, pages, trigger), = source['tokens']
        assert source['invalid'] == 0 and identity == expected and len(registration) == 64 and selected is None and pages is None and len(trigger) == 64
    for db in ('ledger_a', 'ledger_b', 'managed', 'journal_a', 'journal_b'):
        assert observer_row(fleet, db, 'delivery') == dict(format=7, invalid=0, tokens=[])
    balances = [observer_row(fleet, db, 'balances') for db in ('ledger_a', 'ledger_b', 'managed')]
    print('Accepted registrations 1 and 1001 before roster visits; balances:', balances, flush=True)
    assert balances == [dict(unfinished=0, held=0, unpaired=0)] * 3, balances


def inspect_command(fleet: Fleet, lane, trigger):
    return [fleet.scheduler, 'inspect-assignment-managed-warm-group',
            str(fleet.cfg_files[f'lane-{lane}-schedule.json']), trigger]


def inspect_assignment(fleet: Fleet, lookup, replan, lane, trigger):
    # Exercise the deployed reader and compare its unprojected result with
    # the independent scheduler on this valid fixture. No fallback on failure.
    snapshot = run(['bash', lookup, lane, trigger], env=os.environ | {'PGSERVICEFILE': fleet.lab.service_file})
    native = json.loads(run(inspect_command(fleet, lane, trigger)))
    assert json.loads(snapshot) == native
    diagnostic = subprocess.run([sys.executable, replan, 'inspect', 'inspect', lane, trigger, '', '', '', ''],
                                input=snapshot, text=True, capture_output=True, timeout=10, check=True)
    assert native.pop('project') == 'demo' and native.pop('jobset') == lane
    assert json.loads(diagnostic.stdout) == native | {'lane': lane}
    return snapshot


def refuse_inspections(fleet: Fleet, lookup, lane):
    lab = fleet.lab
    other = 'b' if lane == 'a' else 'a'
    trigger = f'burst-{lane}'

    def refused(command, **kwargs):
        failure = subprocess.run(command, capture_output=True, text=True, timeout=15, **kwargs)
        assert failure.returncode and not failure.stdout, failure
        return failure.stderr

    for wrong in ([other, trigger], [lane, "no such ' trigger"]):
        error = refused(['bash', lookup, *wrong], env=os.environ | {'PGSERVICEFILE': lab.service_file})
        assert 'Expected one registered trigger' in error, error
        refused(inspect_command(fleet, *wrong))

    # The single-selection operator must refuse ambiguity even when a
    # scoped lookup or an already-selected generation still looks valid.
    reader = ['bash', lookup, lane, trigger]
    env = os.environ | {'PGSERVICEFILE': lab.service_file}
    snapshot = run(reader, env=env)
    row = json.loads(snapshot)
    request, invocation = int(row['request']), int(row['invocation'])

    def inconsistent(db, change, restore, reason):
        assert lab.read_rows(db, change + ' RETURNING 1').strip() == '1'
        try:
            assert reason in refused(reader, env=env)
        finally:
            assert lab.read_rows(db, restore + ' RETURNING 1').strip() == '1'
        assert run(reader, env=env) == snapshot

    runs = 'hydra_jobset_run_registry.runs'
    source = 'source_' + lane
    wrong_scope = "convert_to('[\"demo\",\"other\"]','UTF8')"
    inconsistent(source, f"UPDATE {runs} SET scope={wrong_scope} WHERE invocation={invocation}",
                 f"UPDATE {runs} SET scope=convert_to('[\"demo\",\"{lane}\"]','UTF8') WHERE invocation={invocation}",
                 'Expected one registered trigger')
    inconsistent(source, f"INSERT INTO {runs} (invocation,scope,trigger_id,submission,binding,allocated) "
                 f"SELECT invocation+1,{wrong_scope},trigger_id,submission,binding,allocated "
                 f"FROM {runs} WHERE invocation={invocation}",
                 f"DELETE FROM {runs} WHERE invocation={invocation + 1}", 'Expected one registered trigger')
    bindings = 'hydra_realization_registration.bindings'
    inconsistent('managed', f"INSERT INTO {bindings} (request_id,invocation,attempt,name,selection,ordinal,evidence) "
                 f"SELECT request_id+2,invocation,attempt+1,name,selection,ordinal,evidence "
                 f"FROM {bindings} WHERE request_id={request}",
                 f"DELETE FROM {bindings} WHERE request_id={request + 2}", 'Expected one bound realization')
    requests = 'hydra_resource_reserved.recoverable_requests'
    inconsistent('managed', f"INSERT INTO {requests} (request_id,generation,state) VALUES ({request},1,'pending')",
                 f"DELETE FROM {requests} WHERE request_id={request} AND generation=1", 'Expected one bound realization')

    # The scheduler isolates its connections from PGOPTIONS. Change the
    # *configured* services instead and verify a positive control first.
    original = fleet.cfg_files[f'lane-{lane}-schedule.json']
    profile = lab.work / 'inspect.pg'
    profile.touch(mode=0o600)
    cfg = lab.work / 'inspect.json'
    cfg.write_text(original.read_text().replace(lab.service_file, str(profile)))
    command = [fleet.scheduler, 'inspect-assignment-managed-warm-group', str(cfg), trigger]
    services = Path(lab.service_file).read_text()
    profile.write_text(services)
    assert run(command) == run(inspect_command(fleet, lane, trigger))
    for db in (f'source_{lane}', f'ledger_{lane}', 'managed'):
        header = f'[{db}]\n'
        assert services.count(header) == 1
        profile.write_text(services.replace(header, header + 'options=-c default_transaction_read_only=on\n'))
        assert run([lab.psql, '-XqAtw', '-d', 'service=' + db, '-c', 'SHOW default_transaction_read_only'],
                   env=os.environ | {'PGSERVICEFILE': str(profile)}).strip() == 'on'
        # A read-only observer on the primary remains eligible.
        assert run(command) == run(inspect_command(fleet, lane, trigger))
    for db, crossed in ((f'source_{lane}', f'source_{other}'), (f'ledger_{lane}', f'ledger_{other}'),
                        ('managed', f'ledger_{lane}')):
        profile.write_text(services.replace(f'dbname={db}\n', f'dbname={crossed}\n'))
        refused(command)
    profile.unlink()
    refused(command, env=os.environ | {'PGSERVICEFILE': lab.service_file})


def pre_entry(fleet: Fleet, burst: dict, probe, lookup, replan):
    install = fleet.install
    lab = fleet.lab
    def rows(sql):
        return lab.read_rows('managed', sql).strip()

    def grants():
        held = unique_by([json.loads(line) for line in rows(_BUILDS).splitlines()], lambda row: row[7])
        assert set(held) == {19, 20}
        for g in held.values():
            assert g[1:4] == [0, 'pending', g[4]] and g[5:7] == [0, True] and g[10:12] == [None, None], g[:12]
        return held

    def balance(held):
        # The operator must not call a pending, unheld grant "released".
        actual = observer_row(fleet, 'managed', 'balances')
        assert actual == dict(unfinished=2, held=held, unpaired=0), actual

    balance(2)
    audit = observer_row(fleet, 'managed', 'delivery')
    assert audit['invalid'] == 2 and len(audit['tokens']) == 2, audit
    for lane in ('a', 'b'):
        # Both barrier producers transferred a report without sealing yet.
        source = observer_row(fleet, 'source_' + lane, 'delivery')
        observed = observer_row(fleet, 'ledger_' + lane, 'delivery')
        parent, = observed['tokens']
        assert observed['invalid'] == 1 and parent[:2] == source['tokens'][0][:2], (lane, observed, source)
        assert len(parent[2]) == 64 and [parent[0], None, parent[2], None, None] in audit['tokens'], (parent, audit)
        assert lab.read_rows('ledger_' + lane, 'SELECT state FROM hydra_resource_reserved.recoverable_requests').strip() == 'pending'
    children = {r[0]: r[1] for r in map(json.loads, rows(_CHILDREN).splitlines())}
    before = grants()
    cmds = {}
    for claimant, g in before.items():
        assert g[8:10] == [None, None]
        cfg = lab.nix_cfg('workerConfig', {
            'receiptA': install.receipt_a, 'claimant': str(claimant), 'cacheBucket': 'fixture', 'region': 'us-east-2',
            'signingKeyPath': str(lab.work / 'no-signing'), 'serviceFile': lab.service_file, 'host': '127.0.0.1',
            'port': free_port(), 'directory': str(lab.work / f'entry-{claimant}'),
        })
        spec = lab.work / f'worker-{claimant}.json'
        spec.write_text(json.dumps(cfg))
        descriptor = rows(f"SELECT convert_from(descriptor,'UTF8') FROM hydra_resource_reserved.recoverable_grants "
                          f"WHERE request_id={g[0]} AND generation=0 AND operation={g[4]}")
        cmds[claimant] = [*probe, lab.psql, str(spec), str(g[0]), str(g[4]), descriptor]
        run([*cmds[claimant], 'admit'])

    # Positive control for this very admission path. Only the other slot
    # will be retired. Recheck the control *after* the race as well.
    run([*cmds[19], 'claim'])
    run([*cmds[19], 'open'])
    before[19][8:10] = ['claimed', b'fixture-19'.hex()]
    assert before == grants()
    lane = {1: 'a', 1001: 'b'}[children[before[20][0]]]
    def observe_claim():
        tid = f'burst-{lane}'
        snapshot = inspect_assignment(fleet, lookup, replan, lane, tid)
        g = before[20]
        actor = bytes.fromhex(g[9]).decode() if g[9] else None
        quiet = bytes.fromhex(g[10]).decode() if g[10] else None
        assert json.loads(snapshot) == dict(
            project='demo', jobset=lane, trigger=tid, invocation=str(children[g[0]]), request=str(g[0]), generation='0',
            state='pending', winning=str(g[3]), occupied=['19', '20'] if g[6] else ['19'],
            assignments=[dict(assignment=0, operation=str(g[4]),
                claimant='20', held=g[6], launch=g[8], actor=actor, quiet=quiet)]), snapshot
        for action in ('unused', 'lost'):
            valid = g[6] and ((actor is None) == (action == 'unused'))
            proc = subprocess.run([sys.executable, replan, 'inspect', action, lane, tid, '20', str(g[4]),
                                   'fixture-20' if action == 'lost' else '', ''], input=snapshot,
                                  capture_output=True, text=True, timeout=10)
            assert (not proc.returncode and proc.stdout.strip() == '1') if valid else (
                proc.returncode and not proc.stdout), proc

    refuse_inspections(fleet, lookup, lane)
    observe_claim()
    tagged = lab.work / 'contender.pg'
    tagged.write_text(Path(lab.service_file).read_text().replace('[managed]\n', '[managed]\napplication_name=contender\n'))
    tagged.chmod(0o600)
    cfg = lab.work / 'contender.json'
    cfg.write_text(fleet.cfg_files[f'lane-{lane}-schedule.json'].read_text().replace(lab.service_file, str(tagged)))
    retire = [fleet.scheduler, 'replan-unused-managed-warm-group', str(cfg), f'burst-{lane}', '20']

    def start(args):
        proc = lab.spawn(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return proc

    def blocked(proc, sql):
        def check():
            if proc.poll() is not None:
                raise AssertionError(('operation ended before lock observation', proc.returncode, proc.communicate()))
            return rows(sql)
        backend = wait_for(check, 'missing lock wait', seconds=15)
        assert backend.isdecimal()
        return int(backend)

    # The operator connection itself must time out on a blocked read. A
    # timeout on kubectl or a probe of a different session cannot prove it.
    gate = start([lab.psql, '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-d', 'managed', '-c',
                  "BEGIN; SET application_name='block-read'; LOCK TABLE hydra_resource_reserved.launches "
                  "IN ACCESS EXCLUSIVE MODE; SELECT pg_sleep(60); ROLLBACK"])
    pid = blocked(gate, "SELECT pid FROM pg_stat_activity WHERE application_name='block-read' AND wait_event='PgSleep'")
    reader = lab.spawn(['bash', lookup, lane, f'burst-{lane}'], env=os.environ | {'PGSERVICEFILE': lab.service_file},
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    blocked(reader, f"""SELECT pid FROM pg_locks WHERE NOT granted AND mode='AccessShareLock'
        AND relation='hydra_resource_reserved.launches'::regclass AND {pid}=ANY(pg_blocking_pids(pid))""")
    out, err = reader.communicate(timeout=15)
    assert reader.returncode and not out, (out, err)
    assert rows(f"SELECT pg_cancel_backend(pid) FROM pg_stat_activity WHERE pid={pid} AND wait_event='PgSleep'") == 't'
    assert gate.wait(timeout=5) != 0
    assert before == grants()
    print('H11: read-only services checked; ambiguous registrations, generations, crossed registry, missing profile and blocked read refused', flush=True)

    # SHARE queues INSERT but not independent readback. No changes to Hydra
    # tables or functions. An overlap at pool reopen is not a simultaneous
    # commit or proof the contender reached the journal retirement itself.
    gate = start([lab.psql, '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-d', 'managed', '-c',
                  "BEGIN; SET application_name='gate'; LOCK TABLE hydra_resource_reserved.launches IN SHARE MODE; "
                  "SELECT pg_sleep(60); ROLLBACK"])
    pid = blocked(gate, "SELECT pid FROM pg_stat_activity WHERE application_name='gate' AND wait_event='PgSleep'")
    claim = start([*cmds[20], 'claim'])
    worker = blocked(claim, f"""SELECT pid FROM pg_stat_activity JOIN pg_locks USING(pid)
        WHERE datname='managed' AND NOT granted AND mode='RowExclusiveLock'
        AND relation='hydra_resource_reserved.launches'::regclass AND {pid}=ANY(pg_blocking_pids(pid))
        AND query LIKE '%INSERT INTO hydra_resource_reserved.launches %'""")
    competing = start(retire)
    cli = blocked(competing, f"""WITH RECURSIVE blocked(pid) AS (
        VALUES ({worker}) UNION SELECT a.pid FROM pg_stat_activity a JOIN blocked b ON b.pid=ANY(pg_blocking_pids(a.pid)))
        SELECT pid FROM pg_stat_activity JOIN blocked USING(pid) WHERE datname='managed'
        AND application_name='contender' AND wait_event_type='Lock'""")
    assert before == grants()
    assert rows(f"SELECT pg_cancel_backend(pid) FROM pg_stat_activity WHERE pid={pid} AND wait_event='PgSleep'") == 't'
    assert gate.wait(timeout=5) != 0
    assert claim.wait(timeout=15) == 0, claim.communicate()
    out, err = competing.communicate(timeout=15)
    assert competing.returncode == 0 and out.strip() == 'claimed', (out, err)
    before[20][8:10] = ['claimed', b'fixture-20'.hex()]
    assert grants() == before
    run([*cmds[20], 'open'])
    assert run(retire).strip() == 'claimed' and grants() == before
    print('H11: claim won; guarded refusal left the exact occurrence launchable', flush=True)
    # A stale unused decision cannot create this state anymore. Fence
    # only this known test occurrence through the managed journal API.
    run([*cmds[20], 'fence-fixture', 'fixture-20'])
    before[20][8] = 'retired-claimed'
    assert grants() == before
    observe_claim()
    run([*cmds[20], 'fenced'])
    run([*cmds[19], 'open'])
    assert run(retire).strip() == 'claimed' and grants() == before
    print(f'H11: blocked backends {cli} -> {worker} -> {pid}. Fresh claim, retired before entry; no readmission. '
          'Control launchable, same two grants held, no quiet evidence or completion.', flush=True)

    # Model the *other* end of the K3s timing window, using the store
    # operations only on this isolated, executor-free occurrence. The live
    # worker can join after an unused retirement and drop its own hold.
    run([*cmds[20], 'joined-fixture'])
    before[20][6] = False
    before[20][10] = b'whole-action-joined'.hex()

    def released():
        assert unique_by([json.loads(line) for line in rows(_BUILDS).splitlines()], lambda r: r[7]) == before

    released()
    balance(1)
    observe_claim()
    print('H11: inspection matched before claim, while fenced and after join; both preflights refused after release')
    lost = [fleet.scheduler, 'replan-lost-managed-warm-group', str(cfg), f'burst-{lane}', '20', 'fixture-20']
    for command in (retire, lost):
        refusal = subprocess.run([*command, '19'], text=True, capture_output=True, timeout=20)
        assert refusal.returncode != 0 and 'grant is not a pending held assignment' in refusal.stderr, refusal
        released()
    quiesced = [fleet.scheduler, 'replan-quiesced-managed-warm-group', str(cfg), f'burst-{lane}', '20', '19']
    response = run(quiesced).strip()
    live = [json.loads(line)[:12] for line in rows(_BUILDS).splitlines()]
    print('H11: quiesced with unadvertised fallback:', response, 'grants:', live, flush=True)
    assert response == 'fallback-unavailable', response
    released()
    # The control is still launchable. Remove this second synthetic
    # occurrence before repeating placement: with no executor behind its
    # admitted route, leaving it charged causes 'unconfirmed group actor'.
    run([*cmds[19], 'open'])
    other = 'a' if lane == 'b' else 'b'
    # Contrast the joined fixture with retirement *without* a fallback
    # on the other real claim. This is an executor-free fixture identity,
    # not a demonstration of provider termination or permission to infer it.
    cfg19 = str(fleet.cfg_files[f'lane-{other}-schedule.json'])
    tid19 = f'burst-{other}'
    end = [fleet.scheduler, 'replan-lost-managed-warm-group', cfg19, tid19, '19']
    denied = subprocess.run([*end, 'fixture-20'], text=True, capture_output=True, timeout=15)
    assert denied.returncode and not denied.stdout and 'different worker instance' in denied.stderr, denied
    released()
    assert run([*end, 'fixture-19']).strip() == 'retired-claimed'
    before[19][6] = False
    before[19][8] = 'retired-claimed'
    before[19][10] = b'pod-terminated:fixture-19'.hex()
    released()
    balance(0)
    for _ in range(2):
        run([fleet.scheduler, 'schedule-managed-warm-shared-group', str(fleet.cfg_files['shared-schedule.json']), '--once'])
        for request in burst.values():
            request.replay()
            status = request.read()
            [build] = status['builds']
            assert status['status'] == build['status'] == 'pending' and not build.get('reportedPath')
        released()
    balance(0)
    print('H11: observer unfinished=2 throughout held=2,1,0')
    print('H11: simulated join and release; both replans refused. Still pending without a hold after two passes.',
          flush=True)

    # Now distinguish one terminal evaluation, the remaining unsealed
    # producer and two unsuccessful builds without modifying any grant.
    (lab.work / 'a.nix.done').touch()

    def sealed():
        run([fleet.reconciler, str((lab.work / 'receipt-a.json')), 'burst-a'])
        return lab.read_rows('ledger_a', 'SELECT state FROM hydra_resource_reserved.recoverable_requests').strip() == 'succeeded'

    wait_for(sealed, 'burst-a did not seal', seconds=20)
    original = observer_row(fleet, 'ledger_a', 'delivery')
    pending = observer_row(fleet, 'ledger_b', 'delivery')
    assert original['invalid'] == 0 and pending['invalid'] == 1
    assert original['tokens'][0][:2] == observer_row(fleet, 'source_a', 'delivery')['tokens'][0][:2]
    assert observer_row(fleet, 'managed', 'delivery')['invalid'] == 2
    journal = observer_row(fleet, 'journal_a', 'delivery')
    assert journal['invalid'] == 0 and observer_row(fleet, 'journal_b', 'delivery')['invalid'] == 1
    assert journal['tokens'][0][:4] == [original['tokens'][0][0], None, None, original['tokens'][0][3]]
    assert journal['tokens'][0][4][:3] == [0, True, 2]
    denied = subprocess.run([lab.psql, '-X', '-U', 'hydra_observer', '-d', 'journal_a', '-c',
                             'SELECT * FROM hydra_evaluation_journal.reports LIMIT 0'], text=True, capture_output=True)
    assert denied.returncode and 'permission denied' in denied.stderr
    released()
    print('Delivery observer: only sealed A matched, unsealed B and both pending builds refused', flush=True)

    # Synthetic inconsistent reads on this private database only, after all
    # real claims and releases. Each transaction is rolled back. An ID-only
    # audit accepted both a changed submission and an incomplete checkpoint.
    def contrast(db, sql):
        before = observer_row(fleet, db, 'delivery')
        after = json.loads(lab.read_rows(db, f'BEGIN; {sql}; SET LOCAL ROLE hydra_observer; '
                                          'SELECT row_to_json(v) FROM fleet_evidence.delivery v; ROLLBACK'))
        assert before == observer_row(fleet, db, 'delivery')
        assert sorted(t[0] for t in before['tokens']) == sorted(t[0] for t in after['tokens'])
        assert before['invalid'] != after['invalid'] or sorted(before['tokens']) != sorted(after['tokens']), db
        return after

    changed = contrast('source_a', "UPDATE hydra_jobset_run_registry.runs SET submission=submission||'1'::bytea")
    assert changed['tokens'][0][1] != original['tokens'][0][1]
    partial = contrast('ledger_a', "UPDATE hydra_resource_reserved.report_cursor SET pending='1'::bytea")
    assert partial == (original | {'invalid': 1})
    revised = contrast('ledger_a', "UPDATE hydra_resource_reserved.report_rows SET report=report||' '::bytea WHERE ordinal=1")
    assert revised['tokens'][0][2] != original['tokens'][0][2]
    print('Same-ID changed submission, pending selection and changed report distinguished; all rolled back', flush=True)

    # In particular, a matching last page doesn't prove the preceding bytes
    # or the seal survived a journal-only restore. Keep the selected job.
    prefix = contrast('journal_a', "UPDATE hydra_evaluation_journal.reports SET report=report||' '::bytea WHERE ordinal=0")
    assert prefix['invalid'] == 0 and prefix['tokens'][0][3] != original['tokens'][0][3]
    incomplete = contrast('journal_a', 'DELETE FROM hydra_evaluation_journal.reports WHERE ordinal=0')
    assert incomplete['invalid'] == 1
    unsealed = contrast('journal_a', 'UPDATE hydra_evaluation_journal.attempts SET outcome=NULL')
    assert unsealed['invalid'] == 1 and unsealed['tokens'][0][4][1] is False
    assert observer_row(fleet, 'ledger_a', 'delivery') == original
    print('Journal comparison: changed prefix, lost page and missing seal distinguished; all rolled back', flush=True)

    # Same pages, same seal, different producer inputs. A cross-database
    # comparison must include the attributed source, not just report bytes.
    other_input = contrast('journal_a', "UPDATE hydra_evaluation_journal.attempts SET source=source||'1'::bytea")
    assert other_input['tokens'][0][3] != original['tokens'][0][3]
    # Both builds are still pending, so their invalid counts are unchanged.
    # Independently check the selection tokens against the charged evaluator.
    for field in ('authority', 'binding'):
        altered = contrast('managed', f"""
            UPDATE hydra_realization_registration.bindings
               SET evidence = convert_to(jsonb_set(convert_from(evidence,'UTF8')::jsonb,
                 '{{headlessReport,{field}}}', to_jsonb('changed'::text))::text,'UTF8')
             WHERE invocation=1""")
        identity, _, selected, _, _ = original['tokens'][0]
        assert altered['invalid'] == 2 and [identity, None, selected, None, None] not in altered['tokens']
    print('Producer comparison: changed journal input, cited authority and binding distinguished; all rolled back',
          flush=True)

    # The unadvertised fixture identity still occupies the admission gate
    # even after its grant was released. Capacity alone is not eligibility.
    assert run(quiesced).strip() == 'fallback-unavailable'
    released()
    run([*cmds[19], 'cold'])
    released()
    moved = json.loads(run(quiesced))
    assert moved == dict(action='replanned', assignment=1, claimant='19', operation='81'), moved
    before[20][3] = 81
    now = unique_by([json.loads(line) for line in rows(_BUILDS).splitlines()], lambda r: (r[0], r[5]))
    for prev in before.values():
        assert prev == now.pop((prev[0], 0))
    [new] = now.values()
    assert new[:12] == [before[20][0], 0, 'pending', 81, 81, 1, True, 19, None, None, None, None]
    assert new[12:] == before[20][12:]
    unchanged = read_evidence(lab.read_rows)
    result = subprocess.run(quiesced, capture_output=True, text=True, timeout=20)
    assert result.returncode != 0 and not result.stdout, result.stdout
    assert read_evidence(lab.read_rows) == unchanged
    balance(1)
    print('H11: released pending occurrence recovered once, exact initial grant preserved; repeated replan refused')

    # The earlier replan-lost deliberately supplied *no* fallback. A new
    # operator decision can use that exact retirement, not an invented
    # join, disappearance, a different UID or a second loss assertion.
    def after_loss():
        return inspect_assignment(fleet, lookup, replan, other, tid19)

    def can_move(snapshot, actor):
        proc = subprocess.run([sys.executable, replan, 'inspect', 'quiesced', other, tid19, '19', '81', actor, '20'],
                              input=snapshot, text=True, capture_output=True, timeout=10)
        if proc.returncode:
            assert proc.returncode == 1 and not proc.stdout, proc
            return False
        assert proc.stdout.strip() == '1'
        return True

    snapshot = after_loss()
    [closed] = json.loads(snapshot)['assignments']
    assert closed == dict(assignment=0, operation='81', claimant='19', held=False,
                          launch='retired-claimed', actor='fixture-19', quiet='pod-terminated:fixture-19')
    assert not can_move(snapshot, '') and not can_move(snapshot, 'fixture-20')
    assert can_move(snapshot, 'fixture-19'), 'exact recorded termination cannot request a new placement'
    delayed = [fleet.scheduler, 'replan-quiesced-managed-warm-group', cfg19, tid19, '19', '20']
    assert run(delayed).strip() == 'fallback-unavailable'
    assert unchanged == read_evidence(lab.read_rows)
    run([*cmds[20], 'cold'])
    assert after_loss() == snapshot
    raw = run(delayed)
    proc = subprocess.run([sys.executable, replan, 'check', 'quiesced', '20', '82', '1'], input=raw,
                          text=True, capture_output=True, timeout=10, check=True)
    assert json.loads(proc.stdout) == dict(action='replanned', claimant='20', operation='82', assignment=1)
    final = read_evidence(lab.read_rows)
    assert final['children'] == unchanged['children'] and final['lanes'] == unchanged['lanes']
    actual = unique_by(final['builds'], lambda r: (r[0], r[5]))
    for old in unchanged['builds']:
        expected = list(old)
        if expected[0] == before[19][0]:
            expected[3] = 82
        assert actual.pop((expected[0], expected[5])) == expected
    [new] = actual.values()
    assert new == [before[19][0], 0, 'pending', 82, 82, 1, True, 20, None, None, None, None, before[19][12]]
    assert not can_move(after_loss(), 'fixture-19')
    refused = subprocess.run(delayed, text=True, capture_output=True, timeout=20)
    assert refused.returncode and not refused.stdout
    for request in burst.values():
        request.replay()
    assert final == read_evidence(lab.read_rows)
    balance(2)
    print('H11: after recorded Pod loss without fallback, exact UID required; unadvertised refusal then one replacement, both requests unchanged')
