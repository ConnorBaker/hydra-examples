"""Capture the wire requests issued by the two production installers."""
import json
import os
import subprocess
import sys
from contextlib import redirect_stdout
from functools import reduce
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
from operator import getitem
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from expected import encode

COMMANDS = Path(__file__).with_name('commands.sh')


def prepare(directory, saved):
    subprocess.run(['bash', COMMANDS, '--prepare', directory], check=True)
    (directory / 'saved').write_text(json.dumps(saved))
    trace = directory / 'trace'
    trace.touch()
    return trace


def ec2_commands(install_role, case, shared):
    """Run the host installer and initializer, replacing systemd, login and DB clients."""
    module = spec_from_file_location('role', install_role)
    role = module_from_spec(module)
    module.loader.exec_module(role)
    saved, live = case['saved'], case['live']
    authorities = {}
    issued = []

    def plan(phase, request):
        if phase == 'files':
            assert request == {'saved': saved, 'live': live}
            return case['files']['control1']
        assert phase == 'setup'
        lane = request['lane']
        assert request == {'lane': lane, 'authority': authorities['a' if shared else lane],
                           'firstReceipt': None if lane == 'a' else saved['receipt_a']}
        return case['setup'][lane]

    scopes = [dict(lane=k, scope=k * 2) for k in 'ab']

    def issue(argv, **options):
        if argv == ['hydra-fleet-observe', 'roster']:
            assert options['env'] == dict(PATH=os.environ['PATH'], PGSERVICEFILE=str(directory / 'pg.conf'))
            assert issued[-1] == 'install-rosters' and not (role.STATE / 'roster').exists()
            issued.append('observe-roster')
            return role.canonical(scopes)
        command, stage, path = argv
        assert command == 'hydra-fleet-initialize'
        if stage.startswith('journal-'):
            assert path == str(role.JOURNAL)
        if stage == 'install-rosters':
            assert role.bundle(role.STATE / 'roster-started', receipt) == receipt
            configs = {lane: case['files']['control1'][f'reconcile-{lane}.json'] for lane in 'ab'}
            assert encode(json.loads(Path(path).read_bytes())) == encode(configs)
        issued.append(stage)
        return subprocess.check_output(argv, cwd=directory, env=env, timeout=10)

    spec = case['hosts']['control1']
    receipt = {'identity': spec['identity'].encode(), 'record.json': role.canonical(saved)}
    with TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
        directory = role.RUN = Path(tmp)
        env = dict(os.environ, PATH=f"{directory}/bin:{os.environ['PATH']}")
        replies = dict(saved, authorities=[live['lanes'][slot]['journal']['authority'] for slot in 'ab'])
        trace = prepare(directory, replies)
        role.plan = plan
        role.systemctl = lambda *args: None
        role.check_snapshot = lambda *args: None
        role.private = lambda *args, **kwargs: None  # not a root-owned host
        role.subprocess = SimpleNamespace(check_output=issue, PIPE=subprocess.PIPE)
        role.public_key = lambda _: saved['bindings']['keys']['staging']['control1']
        # Each physical evaluator provisions its own journal even when both
        # jobsets initially use A. Feed the actual replies to provision().
        for slot, name in [('a', 'evaluator1'), ('b', 'evaluator2')]:
            host = case['hosts'][name]
            role.STATE = directory / name
            role.STATE.mkdir()
            role.JOURNAL = role.STATE / 'journal.json'
            role.JOURNAL.write_bytes(role.canonical(host['journal']))
            with redirect_stdout(StringIO()) as reply:
                role.journal(host)
            authorities[slot] = reply.getvalue().strip()
        assert list(authorities.values()) == saved['authorities']
        role.STATE = directory / 'control1'
        role.STATE.mkdir()
        for lane in 'ab':
            with patch.object(sys, 'stdin', StringIO(json.dumps(authorities))):
                role.provision(spec, lane)
        role.checkpoint(role.STATE / 'credentials', {'input-key': b'fixture'})
        role.checkpoint(role.STATE / 'config', {**receipt, 'live.json': role.canonical(live)})

        def roster():
            with patch.object(sys, 'stdin', StringIO(json.dumps(live))), redirect_stdout(StringIO()) as out:
                role.roster(spec)
                assert encode(json.loads(out.getvalue())) == encode(dict(record=saved, roster=scopes))

        # Only controllers may send roster requests, even with valid inputs.
        for host in case['hosts'].values():
            if host['role'] != 'control':
                with TestCase().assertRaisesRegex(SystemExit, 'roster requires a controller'):
                    role.roster(host)
        # Even with valid config and credentials a restored controller with
        # no setup checkpoints must never issue a first roster write.
        before = trace.read_bytes()
        with patch.object(role, 'STATE', copytree(role.STATE, directory / 'replacement')):
            (role.STATE / 'setup-b/receipt').unlink()
            with TestCase().assertRaisesRegex(SystemExit, 'wrong installation file set'):
                roster()
            assert trace.read_bytes() == before and not (role.STATE / 'roster-started').exists()
        # A valid A must not be installed before B has been parsed.
        with patch.dict(case['files']['control1'], {'reconcile-b.json': None}), \
                TestCase().assertRaisesRegex(SystemExit, '^invalid roster configuration$'):
            roster()
        assert trace.read_bytes() == before and not (role.STATE / 'roster').exists()
        assert not (role.STATE / 'roster-started').exists()
        assert issued == ['journal-a', 'journal-b', 'setup-a', 'setup-b']
        # Keep a separate pristine installation. A lost selection reply may
        # not advance, checkpoint, or authorize another roster attempt.
        with patch.object(role, 'STATE', copytree(role.STATE, directory / 'interrupted')):
            flag = directory / 'interrupt'
            flag.touch()
            with TestCase().assertRaises(subprocess.CalledProcessError) as error:
                roster()
            assert error.exception.returncode == 42 and not (role.STATE / 'roster').exists()
            failed = trace.read_bytes()
            partial = failed[len(before):].splitlines()
            assert len(partial) == 2
            flag.unlink()
            with TestCase().assertRaisesRegex(SystemExit, 'uncertain roster'):
                roster()
            assert trace.read_bytes() == failed and not (role.STATE / 'roster').exists()
        trace.write_bytes(before)
        # On the clean host a second call with a receipt must not repeat DDL.
        roster()
        sealed = receipt | {'roster.json': role.canonical(scopes)}
        assert role.bundle(role.STATE / 'roster', sealed) == sealed
        roster()
        assert issued[4:] == ['install-rosters', 'install-rosters', 'observe-roster']
        assert trace.read_bytes()[len(before):].splitlines()[:2] == partial
        return [json.loads(line) for line in trace.read_text().splitlines()]


def eks_commands(entry, case, shared):
    with TemporaryDirectory() as tmp:
        directory = Path(tmp)
        trace = prepare(directory, case['saved'])
        log = directory / 'termination-log'
        log.touch()

        def run(*args, payload, refused=False):
            before = trace.read_bytes()
            result = subprocess.run(['bash', COMMANDS, entry, *args], check=False, cwd=tmp, input=payload,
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

        def reject_bootstrap(config, diagnostic):
            data = (json.dumps(config) + '\n').encode()
            result = run('bootstrap-fleet-a-v1', sha256(data).hexdigest(), payload=data, refused=True)
            assert diagnostic in result.stderr, result.stderr

        # The initializer validates B even before provisioning A's journal.
        ungrouped = dict(boot, setup_b=dict(boot['setup_b'], groupedManaged=False))
        reject_bootstrap(ungrouped, b'Invalid grouped setup')
        for invalid in (None, 'paired'):
            reject_bootstrap(dict(boot, evaluationRouting=invalid), b'Invalid evaluation routing')
        if shared:
            assert boot.get('evaluationRouting') == 'shared-v1'
            for change in ({'host': 'foreign'}, {'port': 1}):
                split = dict(boot, setup_b=dict(boot['setup_b'], **change))
                reject_bootstrap(split, b'Shared evaluation requires one primary endpoint')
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
                assert encode(case['attach']) == encode(projected)
            else:
                assert reply == saved['receipt_b']
                assert len(trace.read_bytes().splitlines()) == 4
        configs = {l: case['configs'][f'reconcile-{l}.json'] for l in 'ab'}
        payload = (encode(configs) + '\n').encode()
        digest = sha256(payload).hexdigest()
        run('install-rosters', digest, payload=payload[:-1], refused=True)
        log.unlink()
        run('install-rosters', digest, payload=payload, refused=True)
        assert not log.exists()
        log.touch()
        # An object without a policy is also invalid, before any A writes.
        no_policy = {k: v for k, v in configs['b'].items() if k != 'managedSuccessorPolicy'}
        for invalid in (payload + payload, json.dumps(dict(configs, b=None)).encode(),
                        json.dumps(dict(configs, b=no_policy)).encode()):
            run('install-rosters', sha256(invalid).hexdigest(), payload=invalid, refused=True)
        assert not log.read_bytes()
        before = trace.read_bytes()
        flag = directory / 'interrupt'
        flag.touch()
        result = subprocess.run(['bash', COMMANDS, entry, 'install-rosters', digest], check=False, cwd=tmp,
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
