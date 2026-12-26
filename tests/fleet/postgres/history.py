import json
import os
import subprocess
from hashlib import sha256
from pathlib import Path

from runner import DemoRun
from settlement import exact_evaluations, read_evidence

from .evaluation import require_fresh_evaluation
from .fleet import Fleet
from .runtime import run
from .synthetic_worker import finish_builds


# Private observer state for the disposable history and v1 retirement drills.
# Capture the original installation once. Only the progress floor can advance.
def history_state(fleet: Fleet, state):
    import static_operator as op

    install = fleet.install
    lab = fleet.lab
    state.mkdir(mode=0o700)
    # The service file identifies the right server even in the nested driver.
    services = state / 'observer.conf'
    services.write_text(''.join(f'[{db}]\ndbname={db}\nuser=hydra_observer\nhost={os.environ["PGHOST"]}\n'
                                f'port={os.environ["PGPORT"]}\n' for db in op.DATABASES))
    services.chmod(0o600)
    completed = dict(record=install.record, roster=lab.observe('roster', services=str(services)))
    op.publish(state / 'completed.json', completed)
    floor = state / 'progress.json'

    def checkpoint():
        facts = lab.observe('progress', services=str(services))
        op.publish(floor, dict(format=2, binding=sha256(op.canonical([completed, facts]).encode()).hexdigest(),
                               facts=facts), advance=floor.exists())

    return completed, checkpoint


# Two-cluster history drill. The v1 driver remains
# alive with its gateway listening while a separate v2 installation runs.
def handover_test(fleet: Fleet, gateway, client, worker, next_cluster, *, shared):
    import static_operator as op

    install = fleet.install
    lab = fleet.lab
    assert not (lab.options.old_stream and shared)
    assert op.journal_routes(install.record) == {'a': ('a', 'b'), 'b': ('a', 'b') if shared else ('b', 'a')}
    root = Path(os.environ['HANDOVER_ROOT'])
    old, new = root / 'v1', root / 'v2'
    state = old if lab.options.old_stream else new
    completed, checkpoint = history_state(fleet, state)
    checkpoint()
    manifest = root / 'handover.json'
    old_port = str(fleet.gw_port) if lab.options.old_stream else os.environ['OLD_GATEWAY']
    pair = [str(old), str(new), old_port]

    def command(*args, refuse=None, path=manifest):
        result = subprocess.run([client, args[0], str(path), *args[1:]], text=True, capture_output=True, timeout=90)
        if refuse:
            assert result.returncode and not result.stdout and refuse in result.stderr, (args[0], result)
        else:
            assert result.returncode == 0 and not result.stderr, (args[0], result)
        return result.stdout.strip()

    def witnessed_eks(src):
        # Reproduce EKS v2 *file* witnesses for each registration stream,
        # using jq just as the actual roster observer does. No cluster calls.
        dest = src.with_name('eks-' + src.name)
        dest.mkdir(mode=0o700)
        saved = json.loads((src / 'completed.json').read_text())
        (dest / 'observer.conf').write_bytes((src / 'observer.conf').read_bytes())
        (dest / 'observer.conf').chmod(0o600)
        op.publish(dest / 'fleet-receipts.json', saved['record'] | {'version': 2})
        intent = 'd' * 64
        checksum = sha256((dest / 'fleet-receipts.json').read_bytes()).hexdigest()
        roster = subprocess.check_output(['jq', '-c', '.'], input=json.dumps(saved['roster']).encode())
        for name, val in [('started', intent), ('complete', f'{checksum}:{intent}:{sha256(roster).hexdigest()}')]:
            f = dest / ('fleet-roster.' + name)
            f.write_text(val + '\n')
            f.chmod(0o600)
        return dest

    def route(lane, trigger, force, **kw):
        reply = command('route', seal, lane, '--', trigger, json.dumps(force), **kw)
        if reply:
            return json.loads(reply)

    # A minimal ingress consumer: use only the CLI decision to decide
    # whether and where to POST. This is not the production ingress.
    sent = []

    def deliver(lane, trigger, force):
        decision = route(lane, trigger, force)
        if decision['stream'] == 'registration-v1':
            return decision
        assert decision == dict(stream='registration-v2', wireHistory=install.qa['wireHistory'],
                                path=f'/api/v1/jobsets/demo/{lane}/trigger', payload=dict(triggerId=trigger, force=force))
        sent.append(decision)
        return gateway(decision['path'], decision['payload'])

    def routed(path, payload):
        if payload is None:
            return gateway(path, None)
        [lane] = [lane for lane in 'ab' if path == f'/api/v1/jobsets/demo/{lane}/trigger']
        return deliver(lane, payload['triggerId'], payload['force'])

    runs = {}
    old_trigger = '--help'  # opaque input, not a command-line option
    if not lab.options.old_stream:
        seal = command('seal', *pair)
        assert seal == sha256(manifest.read_bytes()).hexdigest()
        wire = command('verify', seal, *pair)
        assert wire == install.qa['wireHistory']
        e1 = root / 'eks-v1'  # retry the same state directory after drain
        e2 = witnessed_eks(new)
        for dest, stream in [(e1, 'registration-v1'), (e2, 'registration-v2')]:
            command('checkpoint-eks', stream, path=dest)
            command('checkpoint-eks', stream, path=dest, refuse='File exists')
        eks = root / 'eks.json'
        digest = command('seal', e1, e2, old_port, path=eks)
        assert command('verify', digest, e1, e2, old_port, path=eks) == wire
        assert json.loads(eks.read_text())['archive'] == json.loads(manifest.read_text())['archive']
        # Never pick one source of truth when both checkpoint styles or a
        # pending installation are present. Inject files only in the fixture.
        for src, dst, name, args in [(new, e2, 'progress.json', (digest, e1, e2, old_port)),
                                      (e1, old, 'eks-floor.json', (seal, *pair)),
                                      (e2, new, 'fleet-receipts.pending.json', (seal, *pair))]:
            mixed = dst / name
            op.publish(mixed, {} if name.endswith('pending.json') else json.loads((src / name).read_text()))
            command('verify', *args, path=eks if dst == e2 else manifest, refuse='mixed or incomplete installation records')
            mixed.unlink()
        with (e1 / 'fleet-receipts.json').open('a') as f:
            f.write(' ')
        command('verify', digest, e1, e2, old_port, path=eks, refuse='mismatched EKS receipt')
        print('History: EKS witnesses verified on both streams, mixed state, changed receipt and repeated checkpoint refused', flush=True)
        command('seal', *pair, refuse='File exists')
        command('verify', seal, new, old, old_port, refuse='wrong stream')
        # Supply a genuine terminal GET with only its path changed. The
        # archive must compare the winning result, not just terminal status.
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from threading import Thread

        class Changed(BaseHTTPRequestHandler):
            def do_GET(self):
                value = json.loads((root / 'old-a').read_text())
                value['run']['builds'][0]['reportedPath'] += '-wrong'
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(value).encode())

        with HTTPServer(('127.0.0.1', 0), Changed) as server:
            server.timeout = 45
            serving = Thread(target=server.handle_request, daemon=True)
            serving.start()
            altered = root / 'wrong-path'
            command('seal', old, new, str(server.server_port), path=altered,
                    refuse='historical GET differs from the winning result')
            serving.join(timeout=3)
            assert not serving.is_alive() and not altered.exists()
        print('History: wrong reported output on otherwise correct historical GET rejected before publication', flush=True)
        command('verify', seal, *pair, refuse='changed handover', path=op_copy(root, manifest))
        for lane in 'ab':
            expected = json.loads((root / f'old-{lane}').read_text())
            # Only an exact retry can get a v1 response, never a POST.
            replay = deliver(lane, old_trigger, lane == 'a')
            assert replay == dict(stream='registration-v1', epoch=expected['epoch'], receipt=dict(
                accepted=True, durable=True, replayed=True, runId=expected['run']['id']))
            route(lane, old_trigger, lane != 'a', refuse='conflicting old submission')
            for trigger in ('delayed-old-id', 'v2-' + '0' * 64 + '-other'):
                route(lane, trigger, True, refuse='unknown or unqualified')
        unused = read_evidence(lab.read_rows)
        assert not sent and not unused['children'] and all(not lane['runs'] for lane in unused['lanes'].values())
        print('History: sealed exact v1 archive; refused changed force, unknown IDs, wrong group, duplicate and damaged seal', flush=True)

    for lane in 'ab':
        (lab.work / f'{lane}.nix.done').touch()
        force = lane == 'a'
        if lab.options.old_stream:
            runs[lane] = DemoRun(gateway, lane, old_trigger, force)
        else:
            trigger = 'v2-' + wire + '-new-' + lane
            # Lose the first successful acknowledgement before constructing
            # the client. Replay must resolve the same registration and body.
            lost = deliver(lane, trigger, force)
            runs[lane] = DemoRun(routed, lane, trigger, force, expect_replay=True)
            assert lost == dict(accepted=True, durable=True, replayed=False, runId=runs[lane].run_id)
            assert sent[-2] == sent[-1]
    assert [r.run_id for r in runs.values()] == [1, 1001]
    if lab.options.old_stream:
        checkpoint()
        dest = witnessed_eks(old)
        command('checkpoint-eks', 'registration-v1', path=dest,
                refuse='accepted triggers and successful evaluations differ: a')
        assert not (dest / 'eks-floor.json').exists()
        print('History: refused undelivered EKS checkpoint with zero balances before publication', flush=True)
        command('seal', *pair, refuse='accepted triggers and successful evaluations differ')
        assert not manifest.exists()
    else:
        command('verify', seal, *pair, refuse='accepted triggers and successful evaluations differ')
    for r in runs.values():
        require_fresh_evaluation(fleet, r, shared=shared)
    run([fleet.scheduler, 'schedule-managed-warm-shared-group', str(fleet.cfg_files['shared-schedule.json']), '--once'])
    if lab.options.old_stream:
        checkpoint()
        command('seal', *pair, refuse='outstanding ledger obligations')
        assert not manifest.exists()
    snapshot = read_evidence(lab.read_rows)
    selected, held = exact_evaluations(snapshot, {r.run_id: (r.lane, r.trigger_id) for r in runs.values()},
                                       None, prefixes='ab', prefix='prefix', shared=shared)
    assert not held and len(snapshot['builds']) == len(selected) == 2
    if shared:
        assert not snapshot['lanes']['b']['attempts']
        assert [a[:2] for a in snapshot['lanes']['a']['attempts']] == [[1, 0], [1001, 0]]
        print('History: paired v1 archive, both new registrations on the shared v2 primary', flush=True)
    finish_builds(fleet, worker, snapshot, selected)
    for lane, r in runs.items():
        r.wait(12)
        r.replay()
        if lab.options.old_stream:
            saved = gateway(f'{r.base}/runs/{r.epoch}/{r.run_id}', None)
            (root / f'old-{lane}').write_text(json.dumps(saved))
        else:
            old_run = json.loads((root / f'old-{lane}').read_text())
            assert r.run_id == old_run['run']['id'] and r.epoch != old_run['epoch']
            assert r.output != old_run['run']['builds'][0]['reportedPath']
            assert json.loads(command('read', seal, lane, old_run['epoch'], str(r.run_id))) == old_run
            command('read', seal, lane, r.epoch, str(r.run_id), refuse='handover refused')
            before = len(sent)
            assert deliver(lane, old_trigger, lane == 'a')['epoch'] == old_run['epoch']
            assert len(sent) == before
    end = read_evidence(lab.read_rows)
    assert len(end['children']) == len(end['builds']) == 2
    assert all(row[2] == 'succeeded' and row[6] is False for row in end['builds'])
    if lab.options.old_stream:
        command('seal', *pair, refuse='checkpoint must cover the entire drain')
        assert not manifest.exists()
        checkpoint()
        print('History: refused registrations before work, held build grants and stale final checkpoint', flush=True)
        subprocess.run([next_cluster], cwd=root, env=os.environ | {'OLD_GATEWAY': old_port}, check=True, timeout=230)
        assert end == read_evidence(lab.read_rows)
        assert completed['roster'] == lab.observe('roster', services=str(state / 'observer.conf'))
        for r in runs.values():
            r.replay()
        assert end == read_evidence(lab.read_rows)
        print('History: both v1 registrations, journals, claims, receipts and releases unchanged after v2 traffic', flush=True)
    else:
        assert len(sent) == 6 and sent[-2:] == [sent[0], sent[2]]
        print('History: lost both v2 replies; six routed POSTs, two registrations, no v1 forwarding; reused IDs 1/1001, distinct epochs and outputs', flush=True)


def op_copy(root, manifest):
    damaged = root / 'damaged'
    damaged.write_bytes(manifest.read_bytes() + b' ')
    damaged.chmod(0o600)
    return damaged
