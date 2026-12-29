"""Exercise the deployer and standalone parsers without an operator or state."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import unittest

import cli


class Arguments(unittest.TestCase):
    def refuse(self, parse, args):
        with self.subTest(args=args), redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            with self.assertRaises(SystemExit) as raised:
                parse(args)
            self.assertEqual(raised.exception.code, 2)
            self.assertFalse(out.getvalue())
            self.assertTrue(err.getvalue())

    def help_text(self, parse, args):
        with redirect_stdout(StringIO()) as out, self.assertRaises(SystemExit) as raised:
            parse([*args, '--help'])
        self.assertEqual(raised.exception.code, 0)
        return out.getvalue()

    def test_operator_handoff(self):
        for action in (['install', 'worker1'], ['forward', 'control1'], ['replica', 'new replica'],
                       ['verify-settled'], ['first-start'], ['admissions']):
            args = ['operator state', *action]
            public = cli.parse_deploy(['managed-ec2', 'fleet', 'my deployment.json', *args])
            direct = cli.parse_operator(['ec2', *args])
            self.assertEqual(public.action, action[0])
            self.assertEqual(public.state, Path('operator state'))
            self.assertEqual(vars(public) | {'transport': 'ec2'},
                             vars(direct) | dict(profile='managed-ec2', command='fleet', file='my deployment.json'))

    def test_operator_help(self):
        for transport in ('ec2', 'fixture'):
            with self.subTest(transport=transport):
                text = self.help_text(cli.parse_operator, [transport])
                self.assertIn('state', text)
                self.assertNotIn('fixture', text)
                self.assertEqual('first-start' in text, transport == 'ec2')

    def test_no_static_fallback(self):
        for profile in ('managed-ec2', 'nixos-ha', *cli.CLOUD_PROFILES):
            for tail in (['--help'], ['verify'], ['bootstrap'], ['register-initial', '--worker', 'w1', '--invocation', 'a'*32]):
                self.refuse(cli.parse_deploy, [profile, 'static', 'file', 'state', *tail])

    def test_managed_capacity(self):
        self.assertCountEqual(cli.CAPACITY, ('track', 'capacity', 'scale', 'watch', 'audit', 'replica'))
        for action in cli.CAPACITY:
            with self.subTest(action=action):
                tail = ['fleet', 'file', 'state', action]
                text = self.help_text(cli.parse_deploy, ['managed-ec2', *tail])
                self.assertIn('managed-ec2 fleet', text)
                self.assertNotIn('nixos-ha', text)
                self.refuse(cli.parse_deploy, ['nixos-ha', *tail, '--help'])
                if action == 'replica':
                    tail.append('standby')
                self.assertEqual(cli.parse_deploy(['managed-ec2', *tail]).action, action)
                self.refuse(cli.parse_deploy, ['nixos-ha', *tail])

    def test_fixture(self):
        self.assertEqual(cli.parse_operator(['fixture', 'state', 'bootstrap']).transport, 'fixture')
        for check in cli.CHECKS:
            args = cli.parse_operator(['fixture', 'state', check, '--controller', 'peer'])
            self.assertEqual(args.controller, 'peer')
        for action in set(cli.FLEET) - set(cli.COMMON) - set(cli.CHECKS):
            self.refuse(cli.parse_operator, ['fixture', 'state', action])
        self.refuse(cli.parse_operator, ['ec2', 'fixture', 'state', 'bootstrap'])

    def test_profiles(self):
        self.assertCountEqual(cli.CLOUD_PROFILES, ('azure/managed', 'azure/nixos-ha', 'gcp/managed', 'gcp/nixos-ha'))
        for name in ('managed-ec2', 'nixos-ha', *cli.CLOUD_PROFILES):
            with self.subTest(profile=name):
                inventory = cli.parse_deploy([name, 'inventory', 'settings'])
                self.assertEqual((inventory.profile, inventory.file), (name, 'settings'))
                fleet = [name, 'fleet', 'file', 'state']
                self.assertEqual(cli.parse_deploy([*fleet, 'verify']).profile, name)
                loss = [*fleet, 'check-loss', 'original', 'event']
                if name not in cli.CLOUD_PROFILES:
                    self.refuse(cli.parse_deploy, loss)
                    continue
                parsed = cli.parse_deploy(loss)
                self.assertEqual((parsed.binding, parsed.evidence), (Path('original'), Path('event')))
                if name.endswith('nixos-ha'):
                    self.refuse(cli.parse_deploy, [*fleet, 'track'])
                else:
                    self.assertEqual(cli.parse_deploy([*fleet, 'track']).action, 'track')
        self.refuse(cli.parse_deploy, ['managed', 'inventory', 'settings'])
        self.refuse(cli.parse_deploy, ['managed-ec2', 'inventory', 'settings', 'extra'])
        self.refuse(cli.parse_deploy, ['gcp/kubernetes', 'inventory', 'file'])

    def test_fleet_operands(self):
        for tail in ([], ['forward'], ['install'], ['install', ''], ['install-nix-copy'], ['install-nix-copy', 'worker1'],
                     ['replica'], ['verify', 'extra'], ['verify', '--controller', 'peer'], ['verify', '--'],
                     ['smoke'], ['register-initial']):
            self.refuse(cli.parse_deploy, ['managed-ec2', 'fleet', 'file', 'state', *tail])
            self.refuse(cli.parse_operator, ['ec2', 'state', *tail])
        self.refuse(cli.parse_deploy, ['managed-ec2', 'fleet', '', 'state', 'verify'])
        self.refuse(cli.parse_deploy, ['managed-ec2', 'fleet', 'file', '', 'verify'])

    def test_guest_options(self):
        for tail in (['install', 'control1'], ['verify', '--cont', 'peer'], ['verify', '--controller='],
                     ['verify', '--controller=--peer'],
                     ['checkpoint', '--controller', 'one', '--controller=two'],
                     ['prepare', '--controller', 'peer'], ['verify', '--worker', 'worker1'],
                     ['admission', '--worker', 'a'], ['register-initial', '--worker', 'a', '--invocation', 'b'*32]):
            self.refuse(cli.parse_operator, ['fixture', 'state', *tail])
            if tail[0] != 'install':
                self.refuse(cli.parse_operator, ['ec2', 'state', *tail])


if __name__ == '__main__':
    unittest.main()
