import json
import socket
import time
from urllib.request import Request, urlopen

from runner import SELECTION, DemoRun
from settlement import exact_evaluations, read_evidence

from .evaluation import require_fresh_evaluation
from .fleet import Fleet, Services
from .runtime import free_port, run, wait_for


# H2: read the original run, never .latest, over the real HTTP boundary
# while both lanes advance. The fixture producer only writes test reports;
# no builder or Kubernetes access. No HTTP error retries in this probe.
def historical_reads(fleet: Fleet, services: Services, gateway, transfer):
    install = fleet.install
    lab = fleet.lab
    from collections import Counter
    from concurrent.futures import ThreadPoolExecutor
    from copy import copy
    from threading import Barrier, Event, Lock
    from urllib.error import HTTPError

    observed = {}
    guard = Lock()

    # Real independent gateway processes, same immutable portfolio. Do not
    # discover a new epoch, submit or use .latest to switch a reader.
    peer_port = free_port()
    peer_proc = lab.spawn([lab.paths['gateway'], str(fleet.cfg_files['gateway.json']), str(peer_port)])

    def peer(path, payload):
        data = None if payload is None else json.dumps(payload).encode()
        req = Request(f'http://127.0.0.1:{peer_port}{path}', data=data,
                      headers={'Content-Type': 'application/json'})
        with urlopen(req, timeout=10) as resp:
            assert resp.status == (202 if data else 200)
            return json.load(resp)

    def peer_ready():
        assert peer_proc.poll() is None
        try:
            return peer('/api/v1/ready', None).get('ready') is True
        except OSError:
            return False

    wait_for(peer_ready, 'peer gateway not ready')

    def on_peer(r):
        other = copy(r)
        other.request = peer
        return other

    def path(r, number):
        return f'{r.base}/runs/{r.epoch}/{number}'

    def check_error(r, number, expected, code):
        try:
            r.request(path(r, number), None)
        except HTTPError as exc:
            with exc:
                assert exc.code == expected and json.load(exc)['code'] == code
            return
        raise AssertionError('accepted a different or malformed run')

    def sample(r, stage, ready, *, offline=None):
        start = time.monotonic()
        try:
            body = r.read()
        except HTTPError as exc:
            with exc:
                print('H2: GET', r.request.__name__, stage, path(r, r.run_id), exc.code,
                      len(exc.read()), 'response bytes', flush=True)
            raise
        end = time.monotonic()
        status = body['evaluation']['status']
        assert body['status'] == 'pending' and status in ('pending', 'succeeded'), (stage, body)
        if offline == 'settled':
            assert ready and body.get('message') == 'Evaluator journal offline; terminal status read from evaluator ledger'
        elif offline == 'unsettled':
            assert not ready and (status, len(body['builds'])) == ('pending', 1)
            assert body['evaluation']['message'].startswith('Cannot read evaluator journal:')
        if ready:
            assert status == 'succeeded' and len(body['builds']) == 1, (stage, body)
        assert len(body['builds']) <= 1
        for build in body['builds']:
            assert build['selection'] == SELECTION and build['derivationPath'].endswith(f'-fleet-{r.trigger_id}.drv')
            assert build['status'] == 'pending' and not build.get('reportedPath')
            with guard:
                observed.setdefault((r.request, r.run_id), set()).add(build['derivationPath'])
        return start, end, (status, len(body['builds']))

    def journal_outage():
        # The second pair's producers have sealed both journals, but **no**
        # further roster visit has accounted for those reports. Compare them
        # with the first pair's terminal ledger entries. No build has run.
        def sealed():
            return all(lab.read_rows(f'journal_{r.lane}', f"""SELECT count(*) FROM hydra_evaluation_journal.attempts
                       WHERE invocation={r.run_id} AND number=0 AND outcome IS NOT NULL""").strip() == '1'
                       for r in accepted)

        wait_for(sealed, 'second pair did not seal before outage')
        frozen = read_evidence(lab.read_rows)
        assert len(frozen['children']) == len(accepted) == 4
        for lane in 'ab':
            runs = [r.run_id for r in accepted if r.lane == lane]
            rows = frozen['lanes'][lane]['ledger']
            assert [(r[0], r[2], r[6], r[7]) for r in rows] == [
                (runs[0], 'succeeded', False, 2), (runs[1], 'pending', True, 2)]

        def check(live):
            for i, job in enumerate(accepted):
                online = job.lane in live
                settled = i < 2
                source = None if online else 'settled' if settled else 'unsettled'
                for reader in (job, on_peer(job)):
                    sample(reader, f'live journals: {live}', online or settled, offline=source)
            assert read_evidence(lab.read_rows) == frozen, 'GET or restart changed journal, delivery, grant or accounting'

        check('ab')
        for listener in (services.eval_a, services.eval_b):
            assert listener.poll() is None
            listener.terminate()
            listener.wait(timeout=10)
        check('')
        for i, port in enumerate(install.eval_ports):
            listener = lab.spawn([lab.paths['evaluator'], '--serve-postgres', str(install.eval_cfg_paths[i]), f'127.0.0.1:{port}'],
                                        env=lab.evaluator_env)

            def listening():
                assert listener.poll() is None
                with socket.socket() as sock:
                    return sock.connect_ex(('127.0.0.1', port)) == 0

            wait_for(listening, 'journal did not return')
            check('ab'[:i+1])
        print('H2: both journals offline then A and B back, 32 GETs: terminal ledger fallback, '
              'unsettled evaluations pending only on the unreachable lane, unchanged histories', flush=True)

    def observe(requests, count, ready, start, stop):
        start.wait(timeout=12)
        seen = []
        # Bounded samples through the phase, not a retry loop. Any single
        # incorrect response fails the experiment. Alternate old/new runs.
        for i in range(count):
            seen.append(sample(requests[i % len(requests)], 'overlap', ready))
            if stop.wait(0.05):
                break
        return seen

    def compare(pool, readers, count, action, stage, ready=False):
        # Both processes read the SAME identities on each lane, including
        # older runs while later reports and placements arrive.
        readers = readers + [[on_peer(r) for r in stream] for stream in readers]
        start = Barrier(len(readers) + 1)
        stop = Event()
        futures = [pool.submit(observe, stream, count, ready, start, stop) for stream in readers]
        start.wait(timeout=12)
        before = time.monotonic()
        try:
            action()
        finally:
            after = time.monotonic()
            stop.set()
        results = [future.result(timeout=90) for future in futures]
        for name, streams in [('primary', results[:2]), ('peer', results[2:])]:
            samples = [item for stream in streams for item in stream]
            overlap = sum(begin < after and end > before for begin, end, _ in samples)
            print('H2:', name, stage, len(samples), 'reads,', overlap, 'overlapped writer interval,',
                  dict(Counter(item for _, _, item in samples)), flush=True)
            assert overlap > 0

    accepted = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        for round_no in range(5):
            pair = []
            for lane in 'ab':
                trigger = f'read-{lane}-{round_no}'
                (lab.work / f'{lane}.nix').write_text(trigger)
                r = DemoRun(gateway, lane, trigger, force=True)
                assert r.run_id == (1 if lane == 'a' else 1001) + round_no
                pair.append(r)
                for reader in (r, on_peer(r)):
                    assert sample(reader, 'registered', False)[2] == ('pending', 0)
                    if not round_no:
                        check_error(reader, r.run_id + 99, 404, 'unknown_run')
                        check_error(reader, '0' + str(r.run_id), 400, 'invalid_run')
            accepted.extend(pair)

            def both_lanes(action):
                jobs = [pool.submit(action, r) for r in pair]
                for job in jobs:
                    job.result(timeout=70)

            # Hold the producer immediately *after* its selected line. The
            # registration, selection and terminal seal are separate facts.
            reads = [[r, first] for r, first in zip(pair, accepted[:2])]
            compare(pool, reads, 32, lambda: both_lanes(lambda r: transfer(r.lane, r.trigger_id)),
                    f'selection {round_no}')
            for r in pair:
                for reader in (r, on_peer(r)):
                    assert sample(reader, 'selected', False)[2] == ('pending', 1)
                (lab.work / f'{r.lane}.nix.done').touch()
            if round_no == 1:
                journal_outage()
            compare(pool, reads, 32, lambda: both_lanes(lambda job: require_fresh_evaluation(fleet, job)), f'seal {round_no}')
            for r in pair:
                (lab.work / f'{r.lane}.nix.done').unlink()
            for r in accepted:
                sample(r, 'quiescent', True)
                sample(on_peer(r), 'quiescent', True)
        schedule = [fleet.scheduler, 'schedule-managed-warm-shared-group', str(fleet.cfg_files['shared-schedule.json']), '--once']
        compare(pool, [accepted[::2], accepted[1::2]], 42,
                lambda: [run(schedule) for _ in range(3)], 'placements', True)
    settled = read_evidence(lab.read_rows)
    expected = {r.run_id: (r.lane, r.trigger_id) for r in accepted}
    selected, holds = exact_evaluations(settled, expected, None, prefixes='ab', prefix='prefix')
    assert not holds and len(selected) == 10
    held = [r for r in settled['builds'] if r[6]]
    assert len(held) == len({r[7] for r in held}) == 8
    assert all(r[2] == 'pending' and r[5] == 0 and r[8:12] == [None] * 4 for r in held)
    for r in accepted:
        r.replay()
        sample(r, 'replayed', True)
    assert read_evidence(lab.read_rows) == settled
    # Terminate the accepting process between requests. Read through the
    # survivor BEFORE submitting any replay, then verify both ledgers again.
    assert services.gateway.poll() is None and peer_proc.poll() is None
    services.gateway.kill()
    assert services.gateway.wait(timeout=10) == -9
    for r in accepted:
        sample(on_peer(r), 'primary down', True)
    assert read_evidence(lab.read_rows) == settled
    for r in accepted:
        other = on_peer(r)
        other.replay()
        sample(other, 'peer replay', True)
    assert read_evidence(lab.read_rows) == settled
    # Include every transient path sampled during writes, not just the
    # final reply or the human-readable derivation name.
    assert observed == {(reader, rid): {drv} for reader in (gateway, peer) for rid, drv in selected.items()}
    print('H2: two gateways, malformed 400 / missing 404 controls, ten identities and eight pending unclaimed '
          'placements unchanged after primary loss', flush=True)
