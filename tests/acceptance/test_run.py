"""Local negative controls. No Nix, database, guest or provider is started."""
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

import local
import run


class Receipts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.job = Path(tmp.name) / 'job'
        self.identity = {'examples': 'one', 'phase': 'public', 'name': 'job'}
        self.enterContext(patch.object(local, 'registered'))
        self.enterContext(patch.object(local, 'revision', return_value='one'))
        self.guard = self.enterContext(patch.object(local, 'capacity'))

    def test_lock_excludes_another_owner_and_releases(self):
        with local.scheduled(self.job), self.assertRaises(local.Deferred), local.scheduled(self.job):
            self.fail('second owner entered')
        with local.scheduled(self.job):
            pass

    def test_no_retry_after_nonpass_or_checkout_change(self):
        action = Mock(side_effect=RuntimeError('interrupted'))
        with self.assertRaises(RuntimeError):
            local.step(self.job, self.identity, action)
        with self.assertRaisesRegex(ValueError, 'no pass'):
            local.step(self.job, self.identity, action)
        action.assert_called_once()
        with self.assertRaisesRegex(ValueError, 'checkout changed'):
            local.step(self.job.parent / 'other', dict(self.identity, examples='other'), lambda _: {})

    def test_deferral_is_not_a_failure_or_a_pass(self):
        self.guard.side_effect = local.Deferred('busy')
        action = Mock(side_effect=local.Deferred('busy again'))
        with self.assertRaises(local.Deferred):
            local.step(self.job, self.identity, action)
        action.assert_not_called()
        self.assertFalse(self.job.exists())
        self.guard.side_effect = None
        with self.assertRaises(local.Deferred):
            local.step(self.job, self.identity, action)
        self.assertFalse(self.job.exists())
        identity = dict(self.identity, phase='cli', programs={})

        def dispatch(directory):
            (directory / 'cli.log').touch()
            return {'status': 'executed'}
        local.step(self.job, identity, dispatch)

    def test_prior_result_rechecks_logs_and_registered_output(self):
        target = {'drv': 'case.drv', 'out': 'output'}
        identity = dict(self.identity, target=target)

        def test(directory):
            (directory / 'build.log').write_text('complete')
            (directory / 'dry-run').touch()
            return {'status': 'newly registered', 'target': target}
        action = Mock(side_effect=test)
        local.step(self.job, identity, action)
        with patch.object(local, 'registered') as check:
            local.step(self.job, identity, action)
            check.assert_called_once_with(target)
        for key in ('examples', 'phase', 'name', 'target'):
            with self.assertRaisesRegex(ValueError, 'stale'):
                local.step(self.job, identity | {key: 'other'}, action)
        receipt = self.job / 'passed.json'
        data = json.loads(receipt.read_text())
        for change in ({'status': 'failed'}, {'target': None}, {'target': dict(target, out='other')}):
            receipt.write_text(json.dumps(data | change))
            with self.assertRaisesRegex(ValueError, 'incomplete'):
                local.step(self.job, identity, action)
        receipt.write_text(json.dumps(data))
        (self.job / 'build.log').write_text('truncated')
        with self.assertRaisesRegex(ValueError, 'changed'):
            local.step(self.job, identity, action)
        action.assert_called_once()


class Selection(unittest.TestCase):
    def test_cases_require_exact_names(self):
        for bad in [['..'], ['strict', 'strict'], ['missing']]:
            with self.assertRaises(ValueError):
                run.select(['strict'], bad)
        self.assertEqual(run.select(['strict'], []), ['strict'])

    def test_public_inventory_and_alias_controls(self):
        matrix = run.matrix
        scenarios = json.loads((run.HERE.parent / 'fleet/scenarios.json').read_text())
        guests = set(run.PUBLIC_GUESTS) - set(scenarios)
        added = {'architecture', 'documentation', 'bootstrap-contract', 'fixture-bridge', 'fleet-contracts'}
        names = set(scenarios) | guests | added
        names.update(f'unit-{i}' for i in range(99 - len(names)))
        targets = {k: {'drv': k + '.drv', 'out': k} for k in names}
        packages = {k: targets[k] for k, c in scenarios.items() if c['target'] == 'packages'}
        checks = {k: t for k, t in targets.items() if k not in packages or scenarios[k].get('alias')}
        interfaces = {'checks': {'x86_64-linux': sorted(checks)}, 'packages': {'x86_64-linux': sorted(packages)}}
        renderer = {
            'evaluatorConfig': {'sources': False, 'journalService': False, 'psql': True,
                                'iets': True, 'epoch': True, 'authority': True},
            'pgSecretControl': 'string', 'installationFingerprint': {'receiptA': False},
            'setupAConfig': {'authorityA': False}, 'setupBConfig': {'receiptA': False},
            'fleetConfigs': {'sources': False}, 'scalerConfig': {'deploymentUids': False},
        }
        current: dict = {'checks': checks, 'packages': packages, 'programs': dict.fromkeys(matrix.APPS),
                         'managed': {}, 'fixed': dict.fromkeys(range(9)), 'interface': {'targets': interfaces, 'renderer': renderer}}
        before = deepcopy(current)
        old = before['interface']['renderer']
        old.update(pgSecret='string', safetyFingerprint={}, evaluatorConfig={})
        old['setupAConfig'].update(serviceFile=True, evalHostA=True, port=True)
        old['setupBConfig'].update(serviceFile=True, evalHostB=True, port=True)
        old['fleetConfigs'].update(serviceFile=True, evalHosts=True, evalPorts=True, workerHosts=True,
                                   workerPorts=True, plannerHost=True, plannerPort=True)
        old['scalerConfig'].update(serviceFile=True)
        for name in added:
            del before['checks'][name]
            before['interface']['targets']['checks']['x86_64-linux'].remove(name)
        alias = next(iter(checks.keys() & packages.keys()))
        with patch('builtins.print'):
            self.assertEqual(matrix.inventory(before, current, scenarios), targets)
            for change in (lambda m: m['checks'].pop('unit-1'),
                           lambda m: m['checks'].update({'unit-1': targets['unit-0']}),
                           lambda m: m['checks'].update({alias: targets['unit-1']}),
                           lambda m: m['fixed'].pop(0),
                           lambda m: m['interface']['renderer'].update(pgSecret='string'),
                           lambda m: m['interface']['renderer'].pop('pgSecretControl'),
                           lambda m: m['interface']['renderer']['fleetConfigs'].update(workerPorts=True),
                           lambda m: m['interface']['targets']['checks']['x86_64-linux'].append('unit-1'),
                           lambda m: m['interface']['targets']['packages'].update(extra=[])):
                modified = deepcopy(current)
                change(modified)
                with self.assertRaises(ValueError):
                    matrix.inventory(before, modified, scenarios)


class Applications(unittest.TestCase):
    def test_export_must_belong_to_the_selected_derivation(self):
        matrix = run.matrix
        program = '/store/app/bin/deploy'
        exported = {'program': program, 'inputs': ['app.drv']}
        with patch.object(matrix, 'evaluate', return_value=exported), patch.object(matrix, 'output') as query:
            query.return_value = '/store/app'
            self.assertEqual(matrix.app_target('deploy'), (program, {'drv': 'app.drv', 'out': '/store/app'}))
            query.assert_called_once_with('nix-store', '-q', '--outputs', 'app.drv')
            query.return_value = '/store/other'
            with self.assertRaises(ValueError):
                matrix.app_target('deploy')

    def test_provider_selection_is_bound_to_root_version_and_content(self):
        matrix = run.matrix
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        mirror = work / 'mirror'
        with self.assertRaises(ValueError):
            matrix.providers(mirror)
        for name in ('aws', 'archive'):
            folder = Path('registry.terraform.io/hashicorp') / name / '1.0/linux_amd64'
            (mirror / folder).mkdir(parents=True)
            (mirror / folder / f'terraform-provider-{name}').write_text(name)
            for root in matrix.ROOTS:
                if name == 'aws' or root == 'examples/managed-ec2':
                    dest = work / root / '.terraform/providers' / folder
                    dest.parent.mkdir(parents=True)
                    dest.symlink_to(mirror / folder)
        approved = matrix.providers(mirror)
        matrix.verify_providers(work, work, approved)
        for path in approved:
            for wrong in ({path: 'changed'}, {path.replace('/1.0/', '/2.0/'): approved[path]}):
                with self.assertRaises(ValueError):
                    matrix.verify_providers(work, work, {k: v for k, v in approved.items() if k != path} | wrong)
        dest.unlink()
        with self.assertRaises(ValueError):
            matrix.verify_providers(work, work, approved)
