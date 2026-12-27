import json
import subprocess

from runner import DemoRun
from settlement import exact_citation, exact_evaluations, exact_producer, read_evidence

from .evaluation import refused_original, require_fresh_evaluation
from .evaluator_retirement import stop_evaluator_group, terminate_evaluator
from .fleet import Fleet, Services
from .runtime import run, wait_for, wait_listener
from .synthetic_worker import finish_builds


# H12: evidence at the two edges of the supported unrelated-prefix case.
# This tests containment, NOT liveness. No SQL writes or fabricated seals.
def evaluator_outage(fleet: Fleet, services: Services, gateway, worker):
    install = fleet.install
    lab = fleet.lab
    polling = fleet.cfg_files['reconcile-b.json']
    operator = lab.work / 'succ-b.json'
    original = lab.work / 'original-b.json'
    original.write_text(json.dumps({k: v for k, v in json.loads(operator.read_text()).items()
                                    if k != 'managedSuccessor'}))
    before_first = lab.work / 'b.nix.before-first'
    done = lab.work / 'b.nix.done'

    def snapshot():
        return read_evidence(lab.read_rows)

    def restart():
        proc = lab.spawn(services.eval_b.args, env=lab.evaluator_env)
        wait_listener(proc, install.eval_ports[1], 'B did not restart')
        return proc

    def call(action, config, *args):
        return subprocess.run([fleet.reconciler, '--' + action, str(config), *args],
                              text=True, capture_output=True, timeout=12)

    def offline(r, prior):
        # A settled selection replays from the ledger even with B offline.
        # Only the first run has settled; the other originals must stay held.
        expected = {f'invocation {rid} advanced': rid for rid in range(fresh.run_id, r.run_id + 1)}
        settled = {fresh.run_id} if r.run_id != fresh.run_id else set()
        # Both open originals fit in one held page. Never count a connection
        # error from another invocation, generation or operation as evidence.
        failures = sorted(refused_original(rid) for rid in expected.values() if rid not in settled)
        visited = set()
        for _ in range(4):
            p = call('visit-roster', polling)
            head, *rest = p.stdout.splitlines()
            rid = expected[head]
            if rid in settled:
                assert p.returncode == 0 and not p.stderr and rest == ['transferred'], p
            else:
                lines = p.stderr.splitlines()
                assert (p.returncode == 1 and not rest and len(lines) >= 2 and lines[-1] ==
                        'uncaught exception: visit failed (advanced): the evaluation pass had unavailable observations'
                        and sorted(lines[:-1]) == failures), p
            visited.add(rid)
            if prior is None:
                prior = snapshot()
            assert snapshot() == prior
        assert visited == set(expected.values()), visited
        assert [(row[0], row[2], row[6]) for row in prior['lanes']['b']['ledger']] == [
            (rid, 'succeeded' if rid in settled else 'pending', rid not in settled) for rid in expected.values()]
        r.replay()
        assert r.read()['evaluation']['status'] == 'pending' and prior == snapshot()
        return prior

    def controls(r, prior, dead=None):
        def check(command, answer, *extra, refusal=False):
            cfg = original if command == 'recover-selection' else operator
            p = call(command, cfg, r.trigger_id, *extra)
            expected = (1, '', 'uncaught exception: ' + answer) if refusal else (0, answer, '')
            assert (p.returncode, p.stdout.strip(), p.stderr.strip()) == expected, (command, p)
            assert prior == snapshot(), command

        check('auto-route-successor', 'ineligible')
        check('resume-grouped-successor', 'missing')
        selected = r.trigger_id == 'selected'
        check('recover-selection', 'recovered' if selected else 'missing selection cursor (bytes=0)',
              refusal=not selected)
        check('settle-grouped-successor', 'missing grouped successor transfer', refusal=True)
        if dead is not None:
            # Local supervisor proof, only where a producer actually existed.
            assert dead[:3] == ('b', r.run_id, 3)
            check('retire-grouped-predecessor', 'missing grouped successor transfer', *dead[3], refusal=True)

    def verify_open(r, prior, n):
        b = prior['lanes']['b']
        assert not b['successors']
        [row] = [g for g in b['ledger'] if g[0] == r.run_id]
        assert row[:11] == [r.run_id, 0, 'pending', 3, 3, 0, True, n or None, None, None, False], row[:11]
        attempts = [a for a in b['attempts'] if a[0] == r.run_id]
        children = [c for c in prior['children'] if c[1] == r.run_id]
        assert not any(a[0] == r.run_id for a in prior['lanes']['a']['attempts'])
        if n is None:
            assert not attempts and not children and not row[12]
            return
        [attempt] = attempts
        assert attempt[:5] == [r.run_id, 0, False, n, None]
        [registration] = [s for s in b['runs'] if s[0] == r.run_id]
        assert registration[1] == r.trigger_id
        exact_producer(row, registration, *attempt[6:])
        assert [[i, raw] for i, _, raw in row[12]] == attempt[5]
        if not n:
            assert not children
            return
        [child] = children
        assert child[2:6] == [0, 1, ['ci', 'job'], 'out']
        raw = bytes.fromhex(attempt[5][1][1])
        exact_citation(child, row, row, raw, *attempt[6:])
        return json.loads(raw)['drvPath']

    def finish(selected):
        run([fleet.scheduler, 'schedule-managed-warm-shared-group', str(fleet.cfg_files['shared-schedule.json']), '--once'])
        finish_builds(fleet, worker, snapshot(), selected)
        assert all(g[2] == 'succeeded' and g[6] is False and g[8] == 'retired-claimed' and g[10]
                   for g in snapshot()['builds'])

    # No producer ever began. A remains usable, but never inherits B's ID.
    stop_evaluator_group(fleet, services.eval_b, 'b')
    fresh = DemoRun(gateway, 'b', 'fresh', force=True)
    assert fresh.run_id == 1001
    before = offline(fresh, None)
    verify_open(fresh, before, None)
    controls(fresh, before)
    (lab.work / 'a.nix.done').touch()
    a = DemoRun(gateway, 'a', 'healthy', force=True)
    require_fresh_evaluation(fleet, a)
    assert snapshot()['lanes']['b'] == before['lanes']['b']
    done.touch()
    primary = restart()
    require_fresh_evaluation(fleet, fresh)
    selected, held = exact_evaluations(snapshot(), {1: ('a', 'healthy'), 1001: ('b', 'fresh')},
                                       None, prefixes='ab', prefix='prefix')
    assert not held
    finish(selected)
    for r in (a, fresh):
        r.wait(12)
        r.replay()
    print('H12 fresh: no B attempt, cursor or takeover; A progressed; B settled on restart', flush=True)

    # First lose a selected original while its producer waits to seal. Then
    # lose another after durable Begin but before it can emit a single row.
    for case, n in [('selected', 2), ('begun', 0)]:
        done.unlink()
        if not n:
            before_first.touch()
        (lab.work / 'b.nix').write_text(case)
        r = DemoRun(gateway, 'b', case, force=True)
        assert r.run_id == (1002 if n else 1003)

        def ready():
            run([fleet.reconciler, '--visit-roster', str(polling)])
            evidence = snapshot()
            if n:
                return any(c[1] == r.run_id for c in evidence['children'])
            return any(a[0] == r.run_id for a in evidence['lanes']['b']['attempts'])

        wait_for(ready, 'did not reach ' + case)
        prior = snapshot()
        drv = verify_open(r, prior, n)
        dead = terminate_evaluator(fleet, primary, 'b', r.run_id, reports=n)
        before_first.unlink(missing_ok=True)
        done.touch()
        offline(r, prior)
        controls(r, prior, dead)
        if n:
            finish({r.run_id: drv})
            after = snapshot()
            assert after['lanes'] == prior['lanes'] and after['children'] == prior['children']
            assert after['builds'][:-1] == prior['builds'] and len(after['builds']) == 3
            prior = after
        primary = restart()
        visits = []
        for _ in range(12):
            reply = call('visit-roster', polling)
            assert not reply.returncode and not reply.stderr, reply
            entry, result = reply.stdout.splitlines()
            if entry == f'invocation {r.run_id} advanced':
                visits.append(result)
            assert prior == snapshot(), (case, entry, result)
        controls(r, prior, dead)
        r.replay()
        visible = r.read()
        assert visible['evaluation'] == {'status': 'pending', 'message': 'The evaluator journal remains open'}, visible
        if n:
            [build] = visible['builds']
            assert build['status'] == 'succeeded' and build['reportedPath'] == drv.removesuffix('.drv')
        else:
            assert not visible['builds']
        assert visits == (['transferred'] * 6 if n else ['pending'] * 4), visits
        print('H12', case, 'NOT recovered after 12 visits:', visits, 'open journal, original still charged;',
              'single successful joined child' if n else 'no child', flush=True)
    assert [g[0] for g in snapshot()['lanes']['b']['ledger'] if g[6]] == [1002, 1003]
