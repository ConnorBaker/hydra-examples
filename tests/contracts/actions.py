"""Capture the wire requests issued by the two production installers."""
import json
import subprocess
import sys
from contextlib import redirect_stdout
from functools import reduce
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
from operator import getitem
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch


def ec2_commands(install_role, case, shared):
    """Use real journal/provision/staged/roster, replacing host and process boundaries."""
    module = spec_from_file_location('role', install_role)
    role = module_from_spec(module)
    module.loader.exec_module(role)
    saved, live = case['saved'], case['live']
    authorities = {}
    trace = []

    def plan(phase, request):
        if phase == 'files':
            assert request == {'saved': saved, 'live': live}
            return case['files']['control1']
        assert phase == 'setup'
        lane = request['lane']
        assert request == {'lane': lane, 'authority': authorities['a' if shared else lane],
                           'firstReceipt': None if lane == 'a' else saved['receipt_a']}
        return case['setup'][lane]

    def issue(argv):
        if argv[0] == 'hydra-evaluator-worker':
            assert argv[1:] == ['--provision-journal', str(role.JOURNAL)]
            trace.append([argv[1], json.loads(role.JOURNAL.read_text())])
            return live['lanes'][slot]['journal']['authority'].encode()

        assert argv[0] == 'hydra-managed-warm-setup-postgres'
        assert argv[1:-1] in ([], ['--attach-group'])
        trace.append([argv[1] if len(argv) == 3 else 'setup', json.loads(Path(argv[-1]).read_text())])
        return role.canonical(saved['receipt_b' if len(argv) == 3 else 'receipt_a'])

    def reconciler(argv, *, stdout, check):
        assert len(argv) == 3 and argv[0] == 'hydra-evaluation-reconciler-postgres' and check
        trace.append([argv[1], json.loads(Path(argv[2]).read_text())])
        if interrupt and argv[1] == '--install-managed-successor-selection':
            raise subprocess.CalledProcessError(42, argv)

    spec = case['hosts']['control1']
    with TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
        role.STATE = role.RUN = Path(tmp)
        role.plan = plan
        role.systemctl = lambda *args: None
        role.check_snapshot = lambda *args: None
        role.private = lambda *args, **kwargs: None  # not a root-owned host
        role.subprocess = SimpleNamespace(check_output=issue, run=reconciler, DEVNULL=subprocess.DEVNULL)
        role.public_key = lambda _: saved['bindings']['keys']['staging']['control1']
        # Each physical evaluator provisions its own journal even when both
        # jobsets initially use A. Feed the actual replies to provision().
        for slot, name in [('a', 'evaluator1'), ('b', 'evaluator2')]:
            host = case['hosts'][name]
            role.STATE = Path(tmp) / name
            role.STATE.mkdir()
            role.JOURNAL = role.STATE / 'journal.json'
            role.JOURNAL.write_bytes(role.canonical(host['journal']))
            with redirect_stdout(StringIO()) as reply:
                role.journal(host)
            authorities[slot] = reply.getvalue().strip()
        assert list(authorities.values()) == saved['authorities']
        role.STATE = Path(tmp)
        for lane in 'ab':
            with patch.object(sys, 'stdin', StringIO(json.dumps(authorities))):
                role.provision(spec, lane)
        role.checkpoint(role.STATE / 'credentials', {'input-key': b'fixture'})
        role.checkpoint(role.STATE / 'config', {'record.json': role.canonical(saved),
                        'live.json': role.canonical(live), 'identity': spec['identity'].encode()})
        # A valid A must not be installed before B has been parsed.
        start = len(trace)
        with patch.dict(case['files']['control1'], {'reconcile-b.json': None}), \
                patch.object(sys, 'stdin', StringIO(json.dumps(live))):
            try:
                role.roster(spec)
            except SystemExit as exc:
                assert str(exc) == 'invalid roster configuration'
            else:
                raise AssertionError('accepted malformed B')
        assert len(trace) == start and not (role.STATE / 'roster').exists()
        # Losing the first selection reply must not issue the next step or
        # checkpoint the whole plan. Exercise this separately from replay.
        interrupt = True
        with patch.object(sys, 'stdin', StringIO(json.dumps(live))):
            try:
                role.roster(spec)
            except subprocess.CalledProcessError as exc:
                assert exc.returncode == 42
            else:
                raise AssertionError('interrupted EC2 roster reported success')
        assert not (role.STATE / 'roster').exists()
        partial = trace[start:]
        del trace[start:]
        interrupt = False
        # A second call with the original checkpoint must not do DDL again.
        for _ in range(2):
            with patch.object(sys, 'stdin', StringIO(json.dumps(live))):
                role.roster(spec)
        assert len(partial) == 2 and trace[start:start + 2] == partial
    return trace


def eks_commands(entry, case, shared):
    wrapper = Path(__file__).with_name('commands.sh')
    with TemporaryDirectory() as tmp:
        directory = Path(tmp)
        (directory / 'saved').write_text(json.dumps(case['saved']))
        trace = directory / 'trace'
        trace.touch()
        log = directory / 'termination-log'
        log.touch()

        def run(*args, payload, refused=False):
            before = trace.read_bytes()
            result = subprocess.run(['bash', wrapper, entry, *args], check=False, cwd=tmp, input=payload,
                                    capture_output=True, timeout=10)
            if refused:
                assert result.returncode > 0 and not result.stdout and trace.read_bytes() == before, args
            elif result.returncode != 0:
                raise AssertionError((args, result.returncode, result.stderr.decode()))
            return result

        boot, saved = case['bootstrap'], case['saved']
        # Removed writers must hit usage even with a complete request, before
        # creating the scratch directory or invoking either journal.
        for action in ('bootstrap-fleet', 'bootstrap-fleet-shared-v1'):
            result = run(action, payload=json.dumps(boot).encode(), refused=True)
            assert result.returncode == 2 and result.stderr.startswith(b'usage: hydra-fleet ')
            assert action.encode() not in result.stderr.split(b'|')
            assert not (directory / 'bootstrap').exists()
        capability = run('sources-v2', 'bootstrap-staged-v1', payload=b'')
        assert json.loads(capability.stdout) == {'bootstrap': 'staged-v1'} and not trace.read_bytes()

        def reject_routing(config, diagnostic):
            data = (json.dumps(config) + '\n').encode()
            result = run('bootstrap-fleet-a-v1', sha256(data).hexdigest(), payload=data, refused=True)
            assert diagnostic in result.stderr, result.stderr

        for invalid in (None, 'paired'):
            reject_routing(dict(boot, evaluationRouting=invalid), b'Invalid evaluation routing')
        if shared:
            assert boot.get('evaluationRouting') == 'shared-v1'
            for change in ({'host': 'foreign'}, {'port': 1}):
                split = dict(boot, setup_b=dict(boot['setup_b'], **change))
                reject_routing(split, b'Shared evaluation requires one primary endpoint')
        else:
            assert 'evaluationRouting' not in boot

        for lane, config in [('a', boot), ('b', case['attach'])]:
            step = f'bootstrap-fleet-{lane}-v1'
            data = (json.dumps(config) + '\n').encode()
            digest = sha256(data).hexdigest()
            run(step, digest, payload=data[:-1], refused=True)
            run(step, sha256(data * 2).hexdigest(), payload=data * 2, refused=True)
            repeated = b'{"setup_b":false,' + data[1:] if lane == 'a' else b'{"host":"wrong",' + data[1:]
            run(step, sha256(repeated).hexdigest(), payload=repeated, refused=True)
            reply = json.loads(run(step, digest, payload=data).stdout)
            if lane == 'a':
                assert reply == {k: saved[k] for k in ('authorities', 'receipt_a')}
                assert len(trace.read_bytes().splitlines()) == 3
                # Check all seven paths from the template against A's actual
                # reply. verify.py independently checks every emitted action.
                template = boot['setup_b']
                bindings = {k: reduce(getitem, path, reply['receipt_a'])
                            for k, path in template['existingManaged'].items()}
                authority = reply['authorities'][0 if shared else 1]
                projected = dict(template, existingManaged=bindings,
                                 rule=dict(template['rule'], authority=authority))
                # Python equality alone would silently equate true with 1.
                assert json.dumps(case['attach'], sort_keys=True) == json.dumps(projected, sort_keys=True)
            else:
                assert reply == saved['receipt_b']
                assert len(trace.read_bytes().splitlines()) == 4
        configs = {l: case['configs'][f'reconcile-{l}.json'] for l in 'ab'}
        payload = (json.dumps(configs, sort_keys=True, separators=(',', ':')) + '\n').encode()
        digest = sha256(payload).hexdigest()
        run('install-rosters', digest, payload=payload[:-1], refused=True)
        log.unlink()
        run('install-rosters', digest, payload=payload, refused=True)
        assert not log.exists()
        log.touch()
        for invalid in (payload + payload, json.dumps(dict(configs, b=None)).encode()):
            run('install-rosters', sha256(invalid).hexdigest(), payload=invalid, refused=True)
        assert not log.read_bytes()
        before = trace.read_bytes()
        flag = directory / 'interrupt'
        flag.touch()
        result = subprocess.run(['bash', wrapper, entry, 'install-rosters', digest], check=False, cwd=tmp,
                                input=payload, capture_output=True, timeout=10)
        assert result.returncode == 42 and not result.stdout and not log.read_bytes()
        partial = trace.read_bytes()[len(before):].splitlines()
        assert len(partial) == 2
        # Independent clean run for the full trace; this is not authorization
        # for an operator to retry a Kubernetes Job with an uncertain outcome.
        flag.unlink()
        trace.write_bytes(before)
        run('install-rosters', digest, payload=payload)
        assert trace.read_bytes()[len(before):].splitlines()[:2] == partial
        scopes = b'[{"lane":"a","scope":"aa"},{"lane":"b","scope":"bb"}]\n'
        assert log.read_text() == digest + ':' + sha256(scopes).hexdigest()
        return [json.loads(line) for line in trace.read_text().splitlines()]
