"""Exercise the deployer and standalone parsers without an operator or state."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import unittest

import cli


class Arguments(unittest.TestCase):
    def refuse(self, parse, *args):
        with self.subTest(args=args), redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            with self.assertRaises(SystemExit) as raised:
                parse(*args)
            self.assertEqual(raised.exception.code, 2)
            self.assertFalse(out.getvalue())
            self.assertTrue(err.getvalue())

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
            with self.subTest(transport=transport), redirect_stdout(StringIO()) as out:
                with self.assertRaises(SystemExit) as raised:
                    cli.parse_operator([transport, '--help'])
                self.assertEqual(raised.exception.code, 0)
                text = out.getvalue()
                self.assertIn('state', text)
                self.assertNotIn('fixture', text)
                self.assertEqual('first-start' in text, transport == 'ec2')

    def test_no_static_fallback(self):
        for profile in ('managed-ec2', 'nixos-ha', *cli.CLOUD_PROFILES):
            for tail in (['--help'], ['verify'], ['bootstrap'], ['register-initial', '--worker', 'w1', '--invocation', 'a'*32]):
                self.refuse(cli.parse_deploy, [profile, 'static', 'file', 'state', *tail])

    def test_capacity_help_only_on_managed_fleets(self):
        for command in cli.CAPACITY:
            tail = ['fleet', 'file', 'state', command, '--help']
            with self.subTest(command=command), redirect_stdout(StringIO()) as out:
                with self.assertRaises(SystemExit) as raised:
                    cli.parse_deploy(['managed-ec2', *tail])
                self.assertEqual(raised.exception.code, 0)
                self.assertIn('managed-ec2 fleet', out.getvalue())
                self.assertNotIn('nixos-ha', out.getvalue())
                self.refuse(cli.parse_deploy, ['nixos-ha', *tail])

    def test_fixture(self):
        self.assertEqual(cli.parse_operator(['fixture', 'state', 'bootstrap']).transport, 'fixture')
        for check in cli.CHECKS:
            args = cli.parse_operator(['fixture', 'state', check, '--controller', 'peer'])
            self.assertEqual(args.controller, 'peer')
        for action in set(cli.FLEET) - set(cli.COMMON) - set(cli.CHECKS):
            self.refuse(cli.parse_operator, ['fixture', 'state', action])
        self.refuse(cli.parse_operator, ['ec2', 'fixture', 'state', 'bootstrap'])

    def test_profile(self):
        for profile in ('managed-ec2', 'nixos-ha'):
            self.assertEqual(cli.parse_deploy([profile, 'inventory', 'settings']).file, 'settings')
            self.assertEqual(cli.parse_deploy([profile, 'fleet', 'f', 's', 'verify']).profile, profile)
        self.refuse(cli.parse_deploy, ['managed-ec2', 'static', 'file', 'state', 'bootstrap'])
        self.refuse(cli.parse_deploy, ['managed', 'inventory', 'settings'])
        self.refuse(cli.parse_deploy, ['managed-ec2', 'inventory', 'settings', 'extra'])
        for action in ('track', 'capacity', 'scale', 'watch', 'audit', 'replica'):
            args = ['fleet', 'file', 'state', action]
            if action == 'replica':
                args.append('standby')
            self.assertEqual(cli.parse_deploy(['managed-ec2', *args]).action, action)
            self.refuse(cli.parse_deploy, ['nixos-ha', *args])

    def test_provider_qualified_vm_profiles(self):
        for provider in ('azure', 'gcp'):
            for profile in ('managed', 'nixos-ha'):
                name = provider + '/' + profile
                self.assertEqual(cli.parse_deploy([name, 'inventory', 'file']).profile, name)
                self.refuse(cli.parse_deploy, [name, 'static', 'file', 'state', 'verify'])
                parsed = cli.parse_deploy([name, 'fleet', 'file', 'state', 'check-loss', 'original', 'event'])
                self.assertEqual((parsed.binding, parsed.evidence), (Path('original'), Path('event')))
                tail = [name, 'fleet', 'file', 'state', 'track']
                if profile == 'managed':
                    self.assertEqual(cli.parse_deploy(tail).action, 'track')
                else:
                    self.refuse(cli.parse_deploy, tail)
        self.refuse(cli.parse_deploy, ['nixos-ha', 'fleet', 'file', 'state', 'check-loss', 'original', 'event'])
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
                     ['checkpoint', '--controller', 'one', '--controller=two'],
                     ['prepare', '--controller', 'peer'], ['verify', '--worker', 'worker1'],
                     ['admission', '--worker', 'a'], ['register-initial', '--worker', 'a', '--invocation', 'b'*32]):
            self.refuse(cli.parse_operator, ['fixture', 'state', *tail])
            if tail[0] != 'install':
                self.refuse(cli.parse_operator, ['ec2', 'state', *tail])


if __name__ == '__main__':
    unittest.main()
