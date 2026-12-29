"""Capture the wire requests issued by the two production installers."""
import json
import os
import subprocess
import sys
from contextlib import redirect_stdout
from functools import reduce
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
from operator import getitem
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from expected import AUTH, encode


def ec2_commands(install_role, case, shared):
    """Exercise the host installer up to the public initializer and observer."""
    module = spec_from_file_location('role', install_role)
    role = module_from_spec(module)
    module.loader.exec_module(role)
    saved, live = case['saved'], case['live']
    authorities = {}
    issued = []
    replies = case['replies']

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
            assert issued[-1][0] == 'install-rosters' and not (role.STATE / 'roster').exists()
            issued.append(['observe-roster', None])
            return role.canonical(scopes)
        command, stage, path = argv
        assert command == 'hydra-fleet-initialize'
        issued.append([stage, role.decode(Path(path).read_bytes())])
        if stage == 'install-rosters':
            assert role.bundle(role.STATE / 'roster-started', receipt) == receipt
            if role.STATE.name == 'interrupted':
                raise subprocess.CalledProcessError(42, argv)
            return b''
        if stage.startswith('journal-'):
            assert path == str(role.JOURNAL)
            return replies['authorities']['ab'.index(stage[-1])].encode()
        assert stage in ('setup-a', 'setup-b')
        return role.canonical(replies['receipt_' + stage[-1]])

    spec = case['hosts']['control1']
    receipt = {'identity': spec['identity'].encode(), 'record.json': role.canonical(saved)}
    with TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
        directory = role.RUN = Path(tmp)
        role.plan = plan
        role.systemctl = lambda *args: None
        role.check_snapshot = lambda *args: None
        role.private = lambda *args, **kwargs: None  # not a root-owned host
        role.subprocess = SimpleNamespace(check_output=issue, PIPE=subprocess.PIPE)
        role.public_key = lambda _: saved['bindings']['keys']['staging']['control1']
        # Each physical evaluator provisions its own journal even when both
        # jobsets initially use A. Feed the journal replies to provision().
        for slot, name in [('a', 'evaluator1'), ('b', 'evaluator2')]:
            host = case['hosts'][name]
            role.STATE = directory / name
            role.STATE.mkdir()
            role.JOURNAL = role.STATE / 'journal.json'
            role.JOURNAL.write_bytes(role.canonical(host['journal']))
            with redirect_stdout(StringIO()) as reply:
                role.journal(host)
            authorities[slot] = reply.getvalue().strip()
        observed = [live['lanes'][slot]['journal']['authority'] for slot in 'ab']
        assert observed == list(authorities.values()) == saved['authorities']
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
        before = issued.copy()
        with patch.object(role, 'STATE', copytree(role.STATE, directory / 'replacement')):
            (role.STATE / 'setup-b/receipt').unlink()
            with TestCase().assertRaisesRegex(SystemExit, 'wrong installation file set'):
                roster()
            assert issued == before and not (role.STATE / 'roster-started').exists()
        # A valid A must not be installed before B has been parsed.
        with patch.dict(case['files']['control1'], {'reconcile-b.json': None}), \
                TestCase().assertRaisesRegex(SystemExit, '^invalid roster configuration$'):
            roster()
        assert issued == before and not (role.STATE / 'roster').exists()
        assert not (role.STATE / 'roster-started').exists()
        # The transport may not advance or issue another command after exit 42.
        with patch.object(role, 'STATE', copytree(role.STATE, directory / 'interrupted')):
            with TestCase().assertRaises(subprocess.CalledProcessError) as error:
                roster()
            assert error.exception.returncode == 42 and not (role.STATE / 'roster').exists()
            failed = issued.copy()
            with TestCase().assertRaisesRegex(SystemExit, 'uncertain roster'):
                roster()
            assert issued == failed and not (role.STATE / 'roster').exists()
        # A separate clean host must preserve the exact request and seal only once.
        issued[:] = before
        roster()
        sealed = receipt | {'roster.json': role.canonical(scopes)}
        assert role.bundle(role.STATE / 'roster', sealed) == sealed
        roster()
        assert encode(issued) == encode(failed + [['observe-roster', None]])
        return issued[:-1]


def eks_commands(shared, receipt):
    """Normalize the captured image requests to the same five logical VM stages."""
    def read(name):
        raw = Path(f'{str(shared).lower()}-{name}').read_bytes()
        value = json.loads(raw)
        # Both the digest and the payload include the final newline. A
        # repeated key is never equal to the canonical bytes of one object.
        assert raw == (encode(value) + '\n').encode(), f'noncanonical {name} request'
        return value

    boot, attach = read('a'), read('b')
    routing = {'evaluationRouting': 'shared-v1'} if shared else {}
    assert set(boot) == {'eval_a', 'eval_b', 'setup_a', 'setup_b', *routing}
    assert all(boot[k] == v for k, v in routing.items())
    first, template = boot['setup_a'], boot['setup_b']
    assert first['rule']['authority'] is template['rule']['authority'] is None
    # The two stage templates carry unresolved authority and A-receipt paths.
    # Verify the template against the independently observed reply, not a
    # second reconstruction of Hydra's setup or child command sequence.
    first['rule']['authority'] = AUTH['a']
    template['rule']['authority'] = AUTH['a' if shared else 'b']
    paths = template['existingManaged']
    template['existingManaged'] = {k: reduce(getitem, path, receipt) for k, path in paths.items()}
    assert encode(template) == encode(attach)
    return [['journal-a', boot['eval_a']], ['journal-b', boot['eval_b']],
            ['setup-a', first], ['setup-b', attach], ['install-rosters', read('roster')]]
