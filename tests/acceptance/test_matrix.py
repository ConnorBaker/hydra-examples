"""The inventory contract uses synthetic paths, never the operator's store."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from run import matrix

HOST = matrix.HOST
ARM = 'aarch64-linux'
PIN = {'rev': '1' * 40, 'narHash': 'sha256-' + 'a' * 43 + '='}


def path(name):
    return '/nix/store/' + 'a' * 32 + '-' + name


def target(name):
    return {'drv': path(name) + '.drv', 'out': path(name)}


def app(system, name):
    command = name if name == 'check-ec2-termination' else 'hydra-' + name
    root = path(system + '-' + command)
    return {'inputs': [root + '.drv'], 'program': root + '/bin/' + command, 'type': 'app'}


def outputs(cases):
    current = {
        'hydra': PIN,
        'optIn': {'postgres-linkage': target('postgres-linkage')},
        'checks': {s: {k: target(s + '-' + k) for k in matrix.PORTABLE} for s in matrix.SYSTEMS},
        'packages': {s: {} for s in matrix.SYSTEMS},
        'apps': {s: {k: app(s, k) for k in matrix.APPS} for s in matrix.SYSTEMS},
        'devShells': {s: {'default': target(s + '-shell')} for s in matrix.SYSTEMS},
        'formatter': {s: target(s + '-formatter') for s in matrix.SYSTEMS},
    }
    for kind, names in [('checks', matrix.HOST_ONLY), ('packages', matrix.PRODUCTS)]:
        current[kind][HOST].update({k: target(k) for k in names})
    for name, case in cases.items():
        items = current['checks'][HOST] if case['target'] == 'checks' else current['optIn']
        items[name] = target(name)
    advertised = {k: {s: sorted(v) for s, v in current[k].items()}
                  for k in ('checks', 'packages', 'apps', 'devShells')}
    current['interface'] = {
        'targets': advertised, 'top': list(advertised),
        'library': {'mkStaticEc2': {}, 'mkEc2Receiver': {}, 'eksFleet': 'set'}, 'configurations': [],
        'renderer': {'pgSecretControl': 'string', 'installationFingerprint': {},
                     'setupAConfig': {}, 'setupBConfig': {}, 'fleetConfigs': {}, 'scalerConfig': {}},
    }
    return current


class Inventory(unittest.TestCase):
    def setUp(self):
        self.cases = matrix.read_scenarios()
        self.current = outputs(self.cases)

    def test_exact_products_checks_and_opt_ins(self):
        actual = matrix.inventory(self.current, self.cases, PIN)
        checks, packages, opt_in = self.current['checks'][HOST], self.current['packages'][HOST], self.current['optIn']
        self.assertEqual(packages.keys(), {'eks-fleet-image', 'eks-fleet-worker-image'})
        self.assertEqual((len(checks), len(opt_in), len(actual)), (49, 26, 77))
        self.assertEqual(actual, checks | packages | opt_in)
        self.assertIn('roster-held', checks)
        self.assertIn('charged-stop', opt_in)
        self.assertIn('postgres-linkage', opt_in)
        for key in ('rev', 'narHash'):
            with self.assertRaisesRegex(ValueError, 'wrong Hydra pin'):
                matrix.inventory(self.current, self.cases, PIN | {key: 'other'})

    def test_registry_rejects_aliases_wrong_drivers_and_unsafe_or_overlapping_names(self):
        for case in ({'alias': False}, {'alias': True}, {'driver': 'systemd'}, {'target': 'packages'}):
            changed = self.cases | {'roster-held': self.cases['roster-held'] | case}
            with self.assertRaises(ValueError):
                matrix.inventory(self.current, changed, PIN)
        for name in ('../case', '.', '-x', 'case/new', 'bad name', 'gateway', 'ha-roster', 'postgres-linkage',
                     'eks-fleet-image', 'nix-lint', 'deploy-ec2'):
            cases = self.cases.copy()
            cases[name] = cases.pop('roster-held')
            with self.subTest(name=name), self.assertRaises(ValueError):
                matrix.host_targets(cases)
        for name in matrix.INVENTORY_GUESTS.keys() - {'grouped-patroni'}:
            changed = self.cases | {name: self.cases[name] | {'driver': 'postgres'}}
            with self.subTest(name=name), self.assertRaises(ValueError):
                matrix.host_targets(changed)
        changed = deepcopy(self.cases)
        changed['eks-fleet-k3s']['target'] = 'optIn'
        changed['eks-fleet-k3s-load']['target'] = 'checks'
        with self.assertRaises(ValueError):
            matrix.host_targets(changed)

    def test_shared_evaluation_cannot_lose_its_required_log_by_renaming(self):
        # Rename in both the registry and the evaluated outputs, keeping the
        # derivation, driver and overall counts unchanged.
        name = 'shared-evaluation'
        cases = self.cases.copy()
        cases[name + 's'] = cases.pop(name)
        changed = outputs(cases)
        changed['checks'][HOST][name + 's'] = self.current['checks'][HOST][name]
        with self.assertRaisesRegex(ValueError, name):
            matrix.inventory(changed, cases, PIN)
        for options in ({}, {'sharedEvaluation': False}, {'sharedEvaluation': 1}):
            cases = self.cases | {name: self.cases[name] | {'options': options}}
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, name):
                matrix.inventory(self.current, cases, PIN)

    def test_inventory_must_cover_every_build(self):
        # Simultaneously change the advertised names AND the evaluated attrs.
        # An unknown VM must not be routed through the ordinary build phase.
        for kind in ('checks', 'packages', 'optIn'):
            names = self.current[kind] if kind == 'optIn' else self.current[kind][HOST]
            for name in (*names, 'eks-fleet-k3s-unclassified'):
                changed = deepcopy(self.current)
                items = changed[kind] if kind == 'optIn' else changed[kind][HOST]
                if name in items:
                    del items[name]
                else:
                    items[name] = target(name)
                if kind != 'optIn':
                    changed['interface']['targets'][kind][HOST] = sorted(items)
                with self.subTest(kind=kind, name=name), self.assertRaises(ValueError):
                    matrix.inventory(changed, self.cases, PIN)

    def test_opt_in_cannot_alias_any_other_build_or_public_output(self):
        current = self.current
        alias = deepcopy(current)
        alias['packages'][HOST]['roster-held'] = current['checks'][HOST]['roster-held']
        alias['interface']['targets']['packages'][HOST] = sorted(alias['packages'][HOST])
        with self.assertRaises(ValueError):
            matrix.inventory(alias, self.cases, PIN)
        exported = current['apps'][ARM]['deploy-ec2']
        app_id = {'drv': exported['inputs'][0], 'out': exported['program'].split('/bin/')[0]}
        for other in (current['checks'][HOST]['roster-held'], current['packages'][HOST]['eks-fleet-image'],
                      current['optIn']['charged-stop'], current['checks'][ARM]['treefmt'], app_id,
                      current['devShells'][ARM]['default'], current['formatter'][HOST]):
            for field in ('drv', 'out'):
                changed = deepcopy(current)
                changed['optIn']['postgres-linkage'][field] = other[field]
                with self.subTest(alias=other[field]), self.assertRaisesRegex(ValueError, 'duplicate'):
                    matrix.inventory(changed, self.cases, PIN)

    def test_library_and_fixed_renderer_routes(self):
        for name in self.current['interface']['library']:
            changed = deepcopy(self.current)
            del changed['interface']['library'][name]
            with self.subTest(name=name), self.assertRaises(ValueError):
                matrix.inventory(changed, self.cases, PIN)
        for name in ('mkStaticInventory', 'mkHydraFleet', 'mkEc2Fleet', 'extra'):
            changed = deepcopy(self.current)
            changed['interface']['library'][name] = {}
            with self.subTest(name=name), self.assertRaises(ValueError):
                matrix.inventory(changed, self.cases, PIN)
        for name in ('setupAConfig', 'setupBConfig', 'fleetConfigs', 'scalerConfig'):
            for arg in (None, 'serviceFile', 'evalHostA', 'evalHostB', 'port', 'workerPorts', 'plannerHost'):
                changed = deepcopy(self.current)
                functions = changed['interface']['renderer']
                if arg is None:
                    del functions[name]
                else:
                    functions[name][arg] = True
                with self.subTest(fn=name, arg=arg), self.assertRaises(ValueError):
                    matrix.inventory(changed, self.cases, PIN)

    def test_names_and_build_identity(self):
        changes = [
            lambda m: m['checks'].pop(ARM),
            lambda m: m['checks'][ARM].pop('lambda-trigger'),
            lambda m: m['checks'][ARM]['nix-lint'].update(out=path(ARM + '-lambda-trigger')),
            lambda m: m.pop('optIn'),
            lambda m: m.update(unclassified={}),
            lambda m: m['optIn'].update({'roster-held': m['checks'][HOST]['roster-held']}),
            lambda m: m['optIn']['charged-stop'].update(drv=None),
            lambda m: m.update(optIn={HOST: m['optIn']}),
            lambda m: m['interface']['top'].append('optIn'),
            lambda m: m['optIn']['postgres-linkage'].update(out=path('bad/path')),
            lambda m: m['checks'][HOST]['roster-held'].update(out=path('evaluator-prestart')),
            lambda m: m['checks'][HOST]['nix-lint'].update(drv=path(HOST + '-lambda-trigger') + '.drv'),
            lambda m: m['formatter'].pop(ARM),
            lambda m: m['formatter'].update({ARM: m['formatter'][HOST]}),
            lambda m: m['formatter'][ARM].update(drv=''),
            lambda m: m['apps'][ARM]['deploy-ec2'].update(inputs=[]),
            lambda m: m['apps'][ARM]['deploy-ec2'].update(program=path('wrong') + '/bin/wrong'),
            lambda m: m['interface']['configurations'].append('old'),
            lambda m: m['interface']['renderer'].update(pgSecret='string'),
            lambda m: m['interface']['renderer'].pop('pgSecretControl'),
            lambda m: m['interface']['targets']['checks'][HOST].append('lint'),
            lambda m: m['interface']['targets']['packages'].update(extra=[]),
        ]
        for index, change in enumerate(changes):
            modified = deepcopy(self.current)
            change(modified)
            with self.subTest(index=index), self.assertRaises(ValueError):
                matrix.inventory(modified, self.cases, PIN)


class Applications(unittest.TestCase):
    def test_export_must_belong_to_the_selected_derivation(self):
        program = '/store/app/bin/deploy'
        exported = {'program': program, 'inputs': ['app.drv']}
        with patch.object(matrix, 'output') as query:
            query.return_value = '/store/app'
            self.assertEqual(matrix.app_target('deploy', exported), (program, {'drv': 'app.drv', 'out': '/store/app'}))
            query.assert_called_once_with('nix-store', '-q', '--outputs', 'app.drv')
            for path in ('/store/other', '/store/app/extra', '/store/app\n/store/other'):
                query.return_value = path
                with self.subTest(path=path), self.assertRaises(ValueError):
                    matrix.app_target('deploy', exported)

    def test_provider_selection_is_bound_to_root_version_and_content(self):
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
