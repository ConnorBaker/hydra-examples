import json
import os
import subprocess
from pathlib import Path

from runner import DemoRun
from settlement import exact_evaluations, read_evidence

from .evaluation import require_fresh_evaluation
from .expansion import expansion_baseline
from .fleet import Fleet, Services
from .provision import fleet_args, install_observer
from .runtime import run, wait_for


# Disposable --expand-group experiment. NEVER edit installed receipts or
# provision additional named slots this way in a deployment. The strict
# held-assignment probe remains red if the new scheduler cannot visit them.
def migrate(fleet: Fleet, services: Services, burst: dict, additions, evaluator):
    install = fleet.install
    lab = fleet.lab
    live, before, grants, reject_eight, ids, epoch_sql, epoch, gates, original = expansion_baseline(fleet, burst, additions, evaluator)
    fresh_roster = lab.options.migration == 'before-install'
    zero_limits = lab.options.migration in ('zero', 'revisit-zero')
    revisit = lab.options.migration in ('revisit', 'revisit-zero')
    assert (fleet.restricted is None) == fresh_roster
    assert len(burst) == (0 if fresh_roster or lab.options.migration == 'cold' else 2)
    old_policy = {lane: lab.read_rows('ledger_' + lane, 'SELECT encode(policy,\'hex\') FROM hydra_resource_reserved.report_policy').strip()
                  for lane in 'ab'}
    def cursor(lane):
        return json.loads(lab.read_rows('ledger_' + lane, """
          SELECT json_build_array(convert_from(scope,'UTF8')::json,revision,convert_from(marker,'UTF8')::json)
          FROM hydra_resource_reserved.trigger_cursor"""))

    def no_cursor():
        for lane in 'ab':
            assert lab.read_rows('ledger_' + lane, "SELECT to_regclass('hydra_resource_reserved.trigger_cursor') IS NULL").strip() == 't'

    def visits(stage, config, frozen):
        # A single selected job per cursor. No new request, reservation or
        # worker. An advanced cursor is not proof of a successful visit.
        assert len(burst) == 2
        results = []
        for lane, job in burst.items():
            [child] = [r for r in frozen['children'] if r[1] == job.run_id]
            assert json.loads(child[7])['managedEvaluation'] == [old_policy[lane], [str(job.run_id), '0']]
            [row] = frozen['lanes'][lane]['ledger']
            current = row[-2]['policy']
            assert (current == old_policy[lane]) == (stage == 'original')
            for _ in range(2):
                scope, revision, marker = cursor(lane)
                result = subprocess.run([fleet.reconciler, '--visit-roster', config(f'reconcile-{lane}.json')],
                                        text=True, capture_output=True, timeout=20)
                after_scope, advanced, after_marker = cursor(lane)
                assert read_evidence(lab.read_rows) == frozen, 'changed history, delivery or charge during revisit'
                print('H9 revisit:', stage, lane, revision, '->', advanced, result.returncode,
                      result.stdout.strip(), result.stderr.strip()[:200], flush=True)
                assert scope == after_scope and advanced == revision + 1
                assert marker == after_marker
                line = f'invocation {job.run_id} advanced'
                if result.returncode:
                    assert stage == 'expanded' and result.returncode == 1
                    assert result.stdout.splitlines() == [line]
                    assert result.stderr.strip() == 'uncaught exception: visit failed (advanced): changed grouped selection'
                else:
                    assert result.stdout.splitlines() == [line, 'transferred']
                results.append(result.returncode)
        return results

    if revisit:
        assert not any(visits('original', fleet.cfg_files.__getitem__, grants))
        assert lab.observe('progress', services=str(fleet.restricted)) == before
    if fresh_roster:
        no_cursor()
    else:
        previous_cursor = {lane: cursor(lane) for lane in 'ab'}

    def positions(key, target, path=()):
        if key == target:
            yield path
        if isinstance(key, list):
            for index, value in enumerate(key):
                yield from positions(value, target, path + (index,))

    def render(name, payload):
        config = lab.work / 'expanded.json'
        config.write_text(json.dumps(payload))
        return json.loads(run([evaluator, name, str(config)]))

    a = render('setupAConfig', dict(authorityA=install.authorities[0], serviceFile=lab.service_file))
    b = render('setupBConfig', dict(authorityB=install.authorities[1], receiptA=install.receipt_a, serviceFile=lab.service_file))
    args = dict(realizationResourceLimits=a['realizationResourceLimits'],
                lanes=[dict(receipt=install.receipt_a, rule=a['rule']), dict(receipt=install.receipt_b, rule=b['rule'])])
    path = lab.work / 'expand-group.json'
    expand = [lab.paths['setup'], '--expand-group', str(path)]
    # No pool-only mutation first: pass the old receipts and both new rules
    # to one supported command. Native and predeclared limits are distinct.
    import copy
    if lab.options.migration == 'native':
        assert args['realizationResourceLimits'] != install.qa['destination']['resourceLimits']
        path.write_text(json.dumps(args))
        bad = subprocess.run(expand, capture_output=True, text=True, timeout=20)
        assert bad.returncode and not bad.stdout and 'preserve the exact resource names' in bad.stderr, bad.stderr[-250:]
        assert lab.observe() == live and read_evidence(lab.read_rows) == grants and gates() == original
        assert int(lab.read_rows('managed', epoch_sql)) == epoch
        assert lab.observe('progress', services=str(fleet.restricted)) == before
        print('H9: new native slot limits refused before migration:', bad.stderr.strip(), flush=True)
        return
    limits = install.qa['destination']['resourceLimits']
    assert [v['name'] for v in limits] == [v['name'] for v in args['realizationResourceLimits']]
    assert sorted(v['maximum'] for v in limits) == ([0]*4 + [1]*4 if zero_limits else [1]*8)
    assert all(v['maximum'] == 1 for v in args['realizationResourceLimits'])
    altered = copy.deepcopy(args)
    altered['lanes'][1]['rule']['output'] = 'changed'
    path.write_text(json.dumps(altered))
    bad = subprocess.run(expand, capture_output=True, text=True, timeout=20)
    assert bad.returncode and 'cannot change' in bad.stderr and not bad.stdout, bad.stderr[-250:]
    assert lab.observe() == live and read_evidence(lab.read_rows) == grants and gates() == original
    path.write_text(json.dumps(args))
    result = json.loads(run(expand))
    def read_managed():
        return lab.read_rows('managed', """SELECT json_build_array(epoch,
          (SELECT count(*) FROM hydra_resource_reserved.group_migrations),
          (SELECT bool_and(from_binding=to_binding) FROM hydra_resource_reserved.group_migrations))
          FROM hydra_resource_reserved.warm_fleet""").strip()
    first = json.loads(read_managed())
    assert gates() == original | dict.fromkeys(additions) and first == [epoch+1, 1, not zero_limits], (epoch, first)
    print('H9: first expansion alone, migrations and matching binding', epoch, first, flush=True)
    assert lab.read_rows('managed', 'SELECT completed FROM hydra_resource_reserved.group_migrations').strip() == 't'
    ra, rb = result['lanes']
    for entry, updated in zip(args['lanes'], [ra, rb], strict=True):
        expected = copy.deepcopy(entry['receipt'])
        q = expected['managedWarmQueue']
        q['destination']['resourceLimits'] = args['realizationResourceLimits']
        q['rule'] = entry['rule']
        # Expansion serializes the typed queue, including absent options as
        # null. Fresh setup omits them. This fixture never pools evaluator limits.
        assert 'evaluationGroupBudget' not in q
        q['evaluationGroupBudget'] = None
        q['destination'] |= dict(admissionPolicy=None, invocationRange=None)
        q['evaluator']['admissionPolicy'] = None
        assert updated == expected, (entry['receipt']['jobset'], 'changed receipt')
    if lab.options.migration == 'retry':
        initial = lab.observe()
        assert result == json.loads(run(expand))
        second = json.loads(read_managed())
        print('H9: epoch before, after and repeated, migration count and binding equality', epoch, first, second, flush=True)
        assert initial == lab.observe() and gates() == original | dict.fromkeys(additions)
        assert second == first, 'identical expansion retry fenced the fleet again'
    print('H9: two exact receipts and all existing worker identities', flush=True)
    after = lab.observe()
    assert after['managed']['claimants'] == ids and after['managed']['workers'] == ids
    install.refuse('Live fleet', live=after)
    reject_eight(after)
    updated = dict(receipt_a=ra, receipt_b=rb, authorities=install.authorities)
    arg = lab.work / 'with-nulls.json'
    arg.write_text(json.dumps(install.desired | dict(boot=updated, live=after)))
    nulls = subprocess.run([evaluator, 'installation', str(arg)], capture_output=True, text=True, timeout=20)
    assert (nulls.returncode != 0 and not nulls.stdout and
            'Desired configuration, histories or setup receipts disagree' in nulls.stderr), nulls.stderr[-250:]
    print('H9: four explicit nulls rejected by original install check:', nulls.stderr[-200:], flush=True)
    for entry in (ra, rb):
        q = entry['managedWarmQueue']
        assert q.pop('evaluationGroupBudget') is None
        assert q['destination'].pop('admissionPolicy') is None
        assert q['destination'].pop('invocationRange') is None
        assert q['evaluator'].pop('admissionPolicy') is None
    valid = render('installation', install.desired | dict(boot=updated, live=after))
    assert render('installation', install.desired | dict(saved=valid, live=after)) == valid
    print('H9: new installation verified against live state; stale records rejected', flush=True)
    configs = render('fleetConfigs', fleet_args(install, fleet.highs_port, ra, rb))
    def save(name):
        path = lab.work / ('expanded-' + name)
        path.write_text(json.dumps(configs[name]))
        return str(path)
    if fresh_roster:
        no_cursor()
        for lane in 'ab':
            run([fleet.reconciler, '--install-roster', save(f'reconcile-{lane}.json')])
        observer = install_observer(lab)
        before = lab.observe('progress', services=str(observer))
        assert not any(before.values())
        print('H9: first cursor installed from the expanded configuration, no prior work or edits', flush=True)
    else:
        observer = fleet.restricted
    # report_policy is a join to the current policy, not part of a granted operation.
    now = read_evidence(lab.read_rows)
    expected = copy.deepcopy(grants)
    for lane in 'ab':
        [policy] = lab.read_rows('ledger_' + lane, "SELECT encode(policy,'hex') FROM hydra_resource_reserved.report_policy").splitlines()
        table = 'hydra_resource_reserved.report_policy_history'
        assert lab.read_rows('source_' + lane, f"SELECT to_regclass('{table}') IS NULL").strip() == 't'
        assert lab.read_rows('ledger_' + lane, f"SELECT encode(policy,'hex') FROM {table}").strip() == old_policy[lane]
        current, revision, new_marker = cursor(lane)
        if fresh_roster:
            assert not expected['lanes'][lane]['ledger'] and revision == 0 and new_marker is None
            assert not list(positions(current, old_policy[lane])) and len(list(positions(current, policy))) == 1
            continue
        prior, rev, marker = previous_cursor[lane]
        assert rev == revision and (marker is None) == (new_marker is None)
        if marker:
            assert marker[1] == new_marker[1]
        before_pos = list(positions(prior, old_policy[lane]))
        print('H9: cursor', lane, prior[0], rev, 'old policy path', before_pos,
              'post-migration old and new paths', list(positions(current, old_policy[lane])),
              list(positions(current, policy)), 'unchanged', prior == current, flush=True)
        assert len(before_pos) == 1
        for row in expected['lanes'][lane]['ledger']:
            assert row[-2]['policy'] != policy
            row[-2]['policy'] = policy
    assert now == expected, 'old registrations, grants, attempts or delivered child changed'
    progress = lab.observe('progress', services=str(observer))
    if zero_limits:
        # Verify every enrolled proposal, not just the winning grants. A
        # different resource binding uses a distinct admission journal.
        enrolled = lab.read_rows('managed', """SELECT json_build_array(
          convert_from(s.name,'UTF8') = m.old_caller_scope,
          convert_from(s.name,'UTF8') = m.new_caller_scope,
          request_id, generation, operation,
          encode(sha256(convert_to(jsonb_build_array('enrollment',scope,request_id,
            generation,operation,encode(evidence,'hex'))::text, 'UTF8')), 'hex'))
          FROM hydra_resource_reserved.proposal_enrollment e
          JOIN hydra_grant_proposals.scopes s ON s.id=e.scope
          CROSS JOIN hydra_resource_reserved.group_migrations m""")
        old, new = {}, {}
        for line in enrolled.splitlines():
            was, is_new, request, generation, op, digest = json.loads(line)
            assert was != is_new and generation == 0
            side = old if was else new
            assert (request, op) not in side
            side[request, op] = digest
        print('H9: proposal enrollments old/new', len(old), len(new), flush=True)
        assert old.keys() == new.keys() and {r[0] for r in grants['builds']} == {r for r, _ in old}
        assert set(old.values()) <= set(before['managed'])
        assert len(set(new.values())) == len(new) and not set(new.values()).intersection(before['managed'])
        assert progress == before | {'managed': sorted(before['managed'] + list(new.values()))}
    else:
        assert progress == before
    print('H9: history present on both ledgers, absent on both sources; unchanged grants:', len(grants['builds']), flush=True)
    if revisit:
        # No scheduler, assignment inspector, gateway replay or second
        # expansion before the first visit. Exercise both lanes even on
        # the old selection refusal, then fail the test, not just the client.
        outcomes = visits('expanded', save, expected)
        assert lab.observe('progress', services=str(observer)) == progress
        assert not any(outcomes), 'unchanged selected work must survive expansion'
        # The long-running poller can log a failed visit and still exit zero.
        # Require the transfer line AND the very same inspected assignment.
        for lane, job in burst.items():
            [child] = [c for c in expected['children'] if c[1] == job.run_id]
            [grant] = [g for g in expected['builds'] if g[0] == child[0]]
            inspect = [fleet.scheduler, 'inspect-assignment-managed-warm-group',
                       save(f'lane-{lane}-schedule.json'), job.trigger_id]
            original = json.loads(run(inspect))
            assert original['request'] == str(child[0]) and original['invocation'] == str(job.run_id)
            [assignment] = original['assignments']
            assert assignment['held'] is True and original['winning'] == str(grant[4])
            assert read_evidence(lab.read_rows) == expected

            # Allow one real pass, then stop during the long inter-pass delay.
            config = lab.work / f'expanded-{lane}-slow.json'
            config.write_text(json.dumps(configs[f'reconcile-{lane}.json'] | dict(interval=60000)))
            scope, prior, mark = cursor(lane)
            assert prior == 5
            proc = lab.spawn([fleet.reconciler, '--poll-roster', str(config)], text=True,
                                    stderr=subprocess.PIPE, stdout=subprocess.PIPE)
            try:
                wait_for(lambda: proc.poll() is not None or cursor(lane)[1] > prior, 'one expanded poll', seconds=12)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                out, err = proc.communicate(timeout=12)
            assert not proc.returncode and not err.strip(), (proc.returncode, out, err)
            assert out.splitlines() == [f'invocation {job.run_id} advanced', 'transferred'], out
            assert cursor(lane) == [scope, prior + 1, mark]
            assert json.loads(run(inspect)) == original and read_evidence(lab.read_rows) == expected
            assert lab.observe('progress', services=str(observer)) == progress
            print('H9 same child:', lane, original['request'], 'transferred, cursor 5 -> 6;',
                  'unchanged assignment, grant, journal and progress', flush=True)
        return
    stale = subprocess.run([fleet.scheduler, 'schedule-managed-warm-shared-group',
                            str(fleet.cfg_files['shared-schedule.json']), '--once'], text=True, capture_output=True, timeout=25)
    assert stale.returncode and not stale.stdout, stale.stderr[-140:]
    assert expected == read_evidence(lab.read_rows)
    print('H9: stale scheduler refused:', stale.stderr[-210:], flush=True)
    schedule = [fleet.scheduler, 'schedule-managed-warm-shared-group', save('shared-schedule.json'), '--once']
    live_pass = subprocess.run(schedule, text=True, capture_output=True, timeout=40)
    assert read_evidence(lab.read_rows) == expected
    print('H9: new scheduler', live_pass.returncode, live_pass.stderr[-360:], flush=True)
    for job in burst.values():
        job.replay()
    assert read_evidence(lab.read_rows) == expected
    if lab.options.migration == 'installed':
        # Check the expansion operation itself, including the old scheduler
        # fence. roster-held runs the additional historical inspector gate.
        assert len(burst) == 2 and not live_pass.returncode, live_pass.stderr[-260:]
        assert 'missing, changed or superseded warm fleet' in stale.stderr
        print('H9: 4 -> 8 with predeclared limits; two exact replays, held assignments, old scheduler fenced; '
              'not a cursor, inspection or retry test', flush=True)
        return
    inspected = 0
    for lane, job in burst.items():
        inspect = [fleet.scheduler, 'inspect-assignment-managed-warm-group', save(f'lane-{lane}-schedule.json')]
        inspect_reply = subprocess.run(inspect + [job.trigger_id], capture_output=True, text=True, timeout=20)
        print('H9: inspect', lane, inspect_reply.returncode, inspect_reply.stderr[-160:], flush=True)
        if inspect_reply.returncode:
            log = (Path(os.environ['TMPDIR']) / 'pg.log').read_text()
            failures = [r.split(' ', 1)[0] for r in log.splitlines() if ' sqlstate=42P01 ERROR:' in r and
                        'report_policy_history' in r and 'does not exist' in r]
            print('H9: independent server missing relation errors by database:', failures, flush=True)
            assert 'db=source_' + lane in failures, failures
            continue
        orig = json.loads(inspect_reply.stdout)
        [old] = [r for r in grants['builds'] if str(r[0]) == orig['request']]
        assert orig['invocation'] == str(job.run_id) and orig['assignments'][0]['held']
        assert orig['winning'] == str(old[4])
        inspected += 1
    assert not live_pass.returncode, live_pass.stderr[-260:]
    assert inspected == len(burst)
    assert read_evidence(lab.read_rows) == expected
    if lab.options.migration != 'cold' and not fresh_roster:
        return
    # No historical grants. Can the larger installation **actually**
    # place fresh requests from both lanes on each of the new slots?
    services.gateway.terminate()
    services.gateway.wait(timeout=15)
    for lane, entry in zip('ab', (ra, rb), strict=True):
        (lab.work / f'receipt-{lane}.json').write_text(json.dumps(entry))
        name = f'reconcile-{lane}.json'
        fleet.cfg_files[name] = Path(save(name))
    lab.spawn([lab.paths['gateway'], save('gateway.json'), str(fleet.gw_port)])
    wait_for(fleet.gw_ready, 'expanded gateway did not become ready')
    fresh = {}
    for i in range(8):
        lane, trigger = 'ab'[i % 2], f'expanded-{i}'
        (lab.work / f'{lane}.nix').write_text(trigger)
        job = DemoRun(fleet.gateway, lane, trigger, force=True)
        fleet.wait_transferred(lane, trigger)
        require_fresh_evaluation(fleet, job)
        fresh[job.run_id] = job
    assert len(fresh) == 8
    for _ in range(2):
        run(schedule)
    placed = read_evidence(lab.read_rows)
    assert len(placed['builds']) == len(placed['children']) == 8
    assert sorted([str(row[7]) for row in placed['builds']], key=int) == ids
    assert all(row[6] and row[5] == 0 and row[8] is None for row in placed['builds'])
    assert {row[0] for row in placed['builds']} == {row[0] for row in placed['children']}
    selected, pending = exact_evaluations(placed, {rid: (j.lane, j.trigger_id) for rid, j in fresh.items()},
                                          None, prefixes='ab', prefix='prefix')
    assert not pending and len(selected) == len(fresh)
    for rid, job in fresh.items():
        job.replay()
        assert selected[rid].endswith('-fleet-' + job.trigger_id + '.drv')
    run(schedule)
    assert placed == read_evidence(lab.read_rows)
    print('H9: both fresh histories evaluated and eight placements verified; four new slots used, no dispatch', flush=True)
