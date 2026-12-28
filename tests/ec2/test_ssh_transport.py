"""Offline policy checks: ssh -G only parses options, never opens a session."""
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, call, patch

import coordination
import distributed
from ssh_transport import SSH


TARGET = 'i-' + '1' * 17
REGION = 'us-east-2'
PROXY = ('ProxyCommand=aws --region us-east-2 ssm start-session --target %h '
         '--document-name AWS-StartSSHSession --parameters portNumber=%p')


class Policy(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'operator state'
        self.state.mkdir()
        (self.state / 'identity').touch()
        (self.state / 'known_hosts').touch()
        self.ssh = SSH(self.state, region=REGION)

    def effective(self, args):
        self.assertEqual(args[0], 'ssh')
        return subprocess.check_output(['ssh', '-G', *args[1:]], cwd=self.state, stdin=subprocess.DEVNULL,
                                       env=dict(PATH=os.environ['PATH'], HOME=str(self.state)), text=True).splitlines()

    def baseline(self, *, extended):
        # Independent reference for the two original command-line policies.
        args = ['ssh', '-F', '/dev/null', '-T', '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes',
                '-o', 'IdentityAgent=none', '-o', 'StrictHostKeyChecking=yes', '-o', 'UpdateHostKeys=no',
                '-o', 'GlobalKnownHostsFile=/dev/null', '-o', 'UserKnownHostsFile="known_hosts"',
                '-i', 'identity', '-o', PROXY]
        args += ['-o', 'ConnectTimeout=20', '-o', 'ServerAliveInterval=30'] if extended else ['-o', 'ConnectTimeout=15']
        return self.effective([*args, 'root@' + TARGET])

    def test_commands_match_original_effective_options(self):
        fresh = {'ControlMaster=no', 'ControlPath=none', 'ControlPersist=no'}
        for transfer in (False, True):
            args = self.ssh.command(TARGET, 'true', transfer=transfer)
            self.assertEqual(args[:3], ['ssh', '-F', '/dev/null'])
            self.assertTrue(fresh.issubset(args))
            self.assertEqual(args[-2:], ['root@' + TARGET, 'true'])
            self.assertEqual(self.effective(args), self.baseline(extended=transfer))

    def test_no_ssm_for_fixture(self):
        direct = SSH(self.state, fixture=True, region=None)
        self.assertFalse(any(arg.startswith('ProxyCommand') for arg in direct.command('control', 'true')))

    def test_forward_refuses_expansion_in_credential_paths(self):
        for path in ('%h', '${HOME}'):
            client = SSH(self.state / path, region=REGION)
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'unsafe SSH configuration path'):
                client.postgres_forward(TARGET, 'writer.test', '15432', signal_ready=True)

    def fleet(self, managed=True):
        return SimpleNamespace(state=self.state, ssh=self.ssh, managed=managed, inventory={}, targets={'controller': TARGET},
                               operator=SimpleNamespace(controls=['controller']), control='controller', port='15432',
                               database_env=lambda: dict(PGHOST='writer.test'))

    def test_foreground_forward_is_controller_only_and_loopback_bound(self):
        for managed, route in [(True, 'writer.test'), (False, '127.0.0.1')]:
            io = self.fleet(managed)
            with patch.object(distributed.subprocess, 'run') as run:
                with self.assertRaisesRegex(SystemExit, 'not a controller'):
                    distributed.Fleet.forward(io, 'worker')
                run.assert_not_called()
                distributed.Fleet.forward(io, io.control)
            args = run.call_args.args[0]
            self.assertEqual(run.call_args.kwargs, dict(cwd=self.state, check=True))
            self.assertIn('ExitOnForwardFailure=yes', args)
            self.assertEqual(args[-3:], ['-L', f'127.0.0.1:15432:{route}:5432', 'root@' + TARGET])
            self.assertNotIn('LocalCommand=touch ./ready', args)
            self.assertIn('ConnectTimeout=20', args)
            self.assertIn('ServerAliveInterval=30', args)

    def test_native_forward_requires_live_pinned_private_address(self):
        io = self.fleet()
        io.ssh = SSH(self.state, region='eastus2', direct=True)
        io.targets[io.control] = '10.11.0.42'
        io.instance = MagicMock(side_effect=['stopped', 'running'])
        io.inventory.update(provider='azure')
        with patch.object(distributed.subprocess, 'run') as run:
            with self.assertRaisesRegex(SystemExit, 'VM unavailable'):
                distributed.Fleet.forward(io, io.control)
            run.assert_not_called()
            distributed.Fleet.forward(io, io.control)
            args = run.call_args.args[0]
        self.assertEqual(args[-3:], ['-L', '127.0.0.1:15432:writer.test:5432', 'root@10.11.0.42'])
        effective = self.effective(args)
        self.assertIn('userknownhostsfile known_hosts', effective)
        self.assertIn('identityfile identity', effective)
        self.assertIn('StrictHostKeyChecking=yes', args)
        self.assertFalse(any(line.startswith('proxycommand') for line in effective))

    def test_selected_controllers_each_prove_their_running_policy(self):
        io = self.fleet()
        io.controls = ['controller', 'peer']
        io.inventory = {'hosts': {name: {'role': 'control'} for name in [*io.controls, 'offline']}}
        io.operator = distributed.Operator(io, self.state)
        io.describe = MagicMock()
        io.operator.verified = MagicMock(return_value=({}, {}))
        policy = '{"allowReopen":false,"allowDrain":true,"members":[{"drainRequested":false}]}'
        files = '{"host-group.json":' + policy + '}'
        guard = 'test "$(cat /etc/hydra-fleet/gate-interlock)" = 71564373:inspect-v1'
        running = 'cat /run/hydra-fleet/host-group.json'
        for managed in (True, False):
            io.managed = managed
            io.describe.reset_mock()
            replies = [files]
            calls = [call('controller', 'hydra-fleet-plan files', dict(saved={}, live={}))]
            for name in io.controls:
                if managed:
                    replies.append('')
                    calls.append(call(name, guard))
                replies.append(policy)
                calls.append(call(name, running))
            io.run = MagicMock(side_effect=replies)
            self.assertEqual(distributed.Fleet.checked(io), distributed.decode(policy))
            self.assertEqual(io.describe.call_args_list, [call('controller'), call('peer')])
            self.assertEqual(io.run.call_args_list, calls)
            replies[-1] = policy.replace('false', '0')
            io.run = MagicMock(side_effect=replies)
            with self.assertRaisesRegex(SystemExit, 'controller policy differs: peer'):
                distributed.Fleet.checked(io)

    def test_capacity_config_on_stdin_for_selected_controller_only(self):
        io = self.fleet()
        io.run = MagicMock(side_effect=TimeoutError())
        args = 'reconcile-managed-host-group "$cfg" --once'
        with self.assertRaises(TimeoutError):
            distributed.one_shot(io, {'test': 'only-stdin'}, args)
        io.run.assert_called_once()
        target, command, payload = io.run.call_args.args
        self.assertEqual((target, payload), ('controller', {'test': 'only-stdin'}))
        self.assertNotIn('only-stdin', command)
        self.assertIn('umask 077; cfg=$(mktemp /run/hydra-capacity.XXXXXXXX)', command)
        self.assertIn('trap', command)
        self.assertTrue(command.endswith('cat > "$cfg" && hydra-scheduler-postgres ' + args))

    def test_election_needs_its_own_authenticated_forward(self):
        io = self.fleet()
        socket = self.enterContext(patch.object(coordination, 'socket'))
        reserve = socket.socket.return_value.__enter__.return_value
        reserve.getsockname.return_value = ('127.0.0.1', 55221)
        connect = self.enterContext(patch.object(coordination, 'connect'))
        # A stale ready marker, an open port, and a marker left by a dead
        # child are all insufficient to proceed to the database.
        (self.state / 'ready').touch()
        for ready, alive in [(False, True), (True, False), (True, True)]:
            with self.subTest(ready=ready, alive=alive), patch.object(coordination, 'time') as clock:
                clock.monotonic.side_effect = [0, 36]
                child = MagicMock()
                child.__enter__.return_value = child
                child.poll.return_value = None if alive else 1

                def spawn(args, *, cwd, **kwargs):
                    marker = Path(cwd) / 'ready'
                    self.assertFalse(marker.exists())
                    effective = self.effective(args)
                    self.assertIn(f'identityfile {self.state}/identity', effective)
                    self.assertIn(f'userknownhostsfile {self.state}/known_hosts', effective)
                    self.assertIn('ControlPath=none', args)
                    self.assertIn('LocalCommand=touch ./ready', args)
                    self.assertIn('PermitLocalCommand=yes', args)
                    self.assertIn('ExitOnForwardFailure=yes', args)
                    self.assertEqual(args[-3:], ['-L', '127.0.0.1:55221:writer.test:5432', 'root@' + TARGET])
                    if ready:
                        marker.touch()
                    return child

                with patch.object(coordination, 'subprocess') as sp:
                    sp.Popen.side_effect = spawn
                    if ready and alive:
                        with coordination.forward(io):
                            self.assertEqual(io.port, '55221')
                    else:
                        with self.assertRaisesRegex(SystemExit, 'controller forward'), coordination.elected(io):
                            self.fail('unauthenticated writer')
                        connect.assert_not_called()
                self.assertEqual(io.port, '15432')
                child.terminate.assert_called_once_with()
                child.wait.assert_called_once_with(timeout=5)


if __name__ == '__main__':
    unittest.main()
