"""Interrupt local file checkpoints. The VM test covers root ownership and real Hydra."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import ANY, DEFAULT, call, patch

import install_role as role


class Checkpoints(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = root / 'state'
        self.state.mkdir(mode=0o700)
        # The Nix build user isn't root. Stub only ownership and the system
        # interfaces, not the file set, contents, checkpoints or JSON codec.
        self.journal_config = root / 'journal.json'
        self.journal_config.write_text('{"target":"a"}')
        self.enterContext(patch.multiple(role, STATE=self.state, RUN=root, JOURNAL=self.journal_config,
                                         private=DEFAULT, systemctl=DEFAULT, plan=lambda _, request: request))
        self.command = self.enterContext(patch.object(role.subprocess, 'check_output', side_effect=self.setup_call))
        self.authorities = {k: 'hydra-journal-v1:' + k * 64 for k in 'ab'}
        self.live = {'lanes': {k: {'journal': {'authority': v}} for k, v in self.authorities.items()}}
        self.scopes = [dict(lane=k, scope=k * 2) for k in 'ab']
        self.creds = {'password': 'fixture', 'ca.pem': '-----BEGIN CERTIFICATE-----'}
        self.data = {k: v.encode() for k, v in self.creds.items()}
        self.inputs = dict(credentials=list(self.creds), config=['record.json', 'live.json'], pg='user=test')
        self.controller = dict(role='control', identity='control1')
        self.evaluator = dict(role='evaluator', identity='evaluator1', databases=['journal_a'])

    def assert_idle(self, login):
        login.assert_not_called()
        role.systemctl.assert_not_called()

    def save_credentials(self, spec):
        role.checkpoint(self.state / 'credentials', dict(self.data, identity=spec['identity'].encode()))

    def setup_call(self, command):
        request = json.loads(Path(command[-1]).read_bytes())
        self.assertEqual(command[:-1], ['hydra-fleet-initialize', 'setup-' + request['lane']])
        if request['lane'] == 'a':
            self.assertIsNone(request['firstReceipt'])
            return b'{"group":"original"}'
        self.assertEqual(request['firstReceipt'], {'group': 'original'})
        return b'{"attached":"original"}'

    def assert_setup_calls(self, *lanes):
        expected = [call(['hydra-fleet-initialize', 'setup-' + lane, ANY]) for lane in lanes]
        self.assertEqual(self.command.call_args_list, expected)

    def provision(self, lane, readonly=False, **edits):
        output = StringIO()
        with patch('sys.stdin', StringIO(json.dumps(self.authorities | edits))), redirect_stdout(output):
            role.provision(self.controller, lane, readonly=readonly)
        return json.loads(output.getvalue())

    def interrupt_after_a(self):
        self.assertEqual(self.provision('a'), {'group': 'original'})
        self.assertTrue((self.state / 'setup-a/receipt').is_file())
        self.assertFalse((self.state / 'setup-b-started').exists())

    def test_resume_after_first_lane(self):
        self.assertRaisesRegex(SystemExit, 'missing or changed intent', self.provision, 'b')
        self.interrupt_after_a()
        with self.assertRaisesRegex(SystemExit, 'missing or changed intent'):
            self.provision('b', b='hydra-journal-v1:' + 'c' * 64)
        first = self.provision('a', readonly=True)
        second = self.provision('b')
        self.assertEqual(self.provision('b'), second)
        self.assertEqual(self.provision('b', readonly=True), second)
        self.assert_setup_calls('a', 'b')
        self.assertEqual(second['attached'], first['group'])
        for lane in 'ab':
            intent = self.state / f'setup-{lane}-started'
            self.assertEqual(json.loads((intent / 'request').read_bytes())['authority'], self.authorities[lane])

    def test_shared_setup_binds_primary_and_pins_unused_standby(self):
        paired = self.controller
        self.controller = dict(paired, descriptor={'shared_evaluation': True}, identity='shared-control1')
        self.interrupt_after_a()
        self.assertRaisesRegex(SystemExit, 'changed intent', self.provision, 'b', b='hydra-journal-v1:' + 'c' * 64)
        with patch.object(self, 'controller', paired), self.assertRaisesRegex(SystemExit, 'changed intent'):
            self.provision('b')
        self.assertEqual(self.provision('b'), {'attached': 'original'})
        self.assertEqual(self.provision('b', readonly=True), {'attached': 'original'})
        self.assert_setup_calls('a', 'b')
        for lane in 'ab':
            intent = self.state / f'setup-{lane}-started'
            self.assertEqual(json.loads((intent / 'lanes').read_bytes()), self.authorities)
            self.assertEqual(json.loads((intent / 'request').read_bytes())['authority'], self.authorities['a'])

    def test_incomplete_checkpoint_does_not_reprovision(self):
        self.interrupt_after_a()
        (self.state / 'setup-a/receipt').unlink()
        self.assertRaisesRegex(SystemExit, 'file set', self.provision, 'b')
        self.command.assert_called_once()

    def test_ambiguous_setup_receipt_never_attaches(self):
        self.interrupt_after_a()
        receipt = self.state / 'setup-a/receipt'
        original = receipt.read_bytes()
        receipt.write_bytes(b'{"group":"other","group":"original"}')
        self.assertRaisesRegex(ValueError, 'ambiguous JSON key', self.provision, 'a', readonly=True)
        self.assertRaisesRegex(ValueError, 'ambiguous JSON key', self.provision, 'b')
        self.assert_setup_calls('a')
        self.assertFalse((self.state / 'setup-b-started').exists())
        receipt.write_bytes(original)
        self.assertEqual(self.provision('b'), {'attached': 'original'})
        self.assert_setup_calls('a', 'b')

    def reject_setup(self, result, failure):
        self.command.side_effect = [result]
        with failure:
            self.provision('a')
        for lane in 'ab':
            self.assertRaisesRegex(SystemExit, 'uncertain commit', self.provision, lane)
        self.command.assert_called_once()
        self.assertFalse((self.state / 'setup-a').exists())
        self.assertFalse((self.state / 'setup-b-started').exists())

    def test_invalid_setup_response_stays_unconfirmed(self):
        failure = self.assertRaisesRegex(ValueError, 'ambiguous JSON key')
        self.reject_setup(b'{"nested":{"ok":false,"ok":true}}', failure)

    def test_first_setup_malformed_reply_stops_before_attach(self):
        self.reject_setup(b'{', self.assertRaises(json.JSONDecodeError))

    def test_changed_setup_does_not_attach(self):
        self.interrupt_after_a()
        with patch.object(role, 'plan', return_value={'different': True}):
            self.assertRaisesRegex(SystemExit, 'changed intent', self.provision, 'b')
        self.command.assert_called_once()

    def test_attachment_committed_before_output_lost(self):
        self.interrupt_after_a()

        def committed(command):
            self.setup_call(command)
            raise InterruptedError('lost client output')

        self.command.side_effect = committed
        self.assertRaises(InterruptedError, self.provision, 'b')
        for readonly in (True, False):
            self.assertRaisesRegex(SystemExit, 'uncertain commit', self.provision, 'b', readonly=readonly)
        self.assert_setup_calls('a', 'b')
        self.assertFalse((self.state / 'setup-b').exists())

    def test_committed_journal_no_receipt_after_sync_failure(self):
        # Both intent syncs succeed. PostgreSQL returns an authority, but
        # syncing the staged response fails before publication.
        self.command.side_effect = [self.authorities['a'].encode()]
        with patch.object(role, 'sync', side_effect=[None, None, OSError]), self.assertRaises(OSError):
            role.journal(self.evaluator)
        for readonly in (True, False):
            self.assertRaisesRegex(SystemExit, 'uncertain commit', role.journal, self.evaluator, readonly=readonly)
        self.command.assert_called_once()

    def test_journal_receipt_is_read_only_and_bound_to_request(self):
        self.command.side_effect = [self.authorities['a'].encode()]
        self.assertRaisesRegex(SystemExit, 'missing or changed', role.journal, self.evaluator, readonly=True)
        self.assertFalse(list(self.state.iterdir()))
        with redirect_stdout(StringIO()) as output:
            role.journal(self.evaluator)
            role.journal(self.evaluator, readonly=True)
        self.assertEqual(output.getvalue().splitlines(), [self.authorities['a']] * 2)
        self.journal_config.write_text('{"target":"b"}')
        self.assertRaisesRegex(SystemExit, 'missing or changed', role.journal, self.evaluator, readonly=True)
        self.command.assert_called_once_with(['hydra-fleet-initialize', 'journal-a', str(self.journal_config)])

    @patch.object(role, 'check_login')
    def test_receive_checks_before_writing_and_skips_temporary_transfer_files(self, login):
        self.state.rmdir()
        self.addCleanup(role.os.umask, role.os.umask(0o077))
        self.enterContext(patch('os.geteuid', return_value=0))
        self.enterContext(patch.object(role, 'RUN', self.state / 'absent'))
        creds = self.creds | {'ca.pem': self.creds['ca.pem'] + '\n'}
        cfg = {'live.json': '{}', 'record.json': '{"bindings":{"keys":{}}}'}
        spec = dict(self.evaluator | self.inputs, config=list(cfg))

        def receive(phase, files):
            with patch('sys.stdin', StringIO(json.dumps(files))):
                role.main(spec, 'receive', phase)

        for bad in (list(creds), {}, dict(creds, extra='x'), dict(creds, password=None), dict(creds, password='')):
            self.assertRaisesRegex(SystemExit, 'file set', receive, 'credentials', bad)
        self.assertFalse(self.state.exists())
        login.assert_not_called()
        receive('credentials', creds)
        with self.assertRaisesRegex(ValueError, 'ambiguous JSON key'):
            receive('config', cfg | {'live.json': '{"x":1,"x":2}'})
        self.assertFalse((self.state / 'config').exists())
        receive('config', cfg)
        login.assert_called_with(spec, {k: v.encode() for k, v in creds.items()}, {})
        self.assertEqual((self.state / 'config/record.json').read_bytes(), b'{"bindings": {"keys": {}}}')
        role.systemctl.assert_called_with('start', 'hydra-fleet-config.service')
        login.reset_mock()
        self.assertRaisesRegex(SystemExit, 'live observation', receive, 'config', cfg | {'live.json': 'null'})
        with patch.object(role, 'install'):
            for phase in ('credentials', 'config'):
                role.main(spec, 'restore', phase)
        login.assert_not_called()

    @patch.object(role, 'check_login')
    def test_probe_on_blank_host_then_partial_and_incompatible_state(self, check):
        spec = dict(self.evaluator | self.inputs, credentials=sorted(self.creds))
        obs = {'journal': 'authority'}
        files = {'live.json': json.dumps(obs), 'record.json': '{"z":1,"a":2}'}
        request = dict(credentials=self.creds, config=files)
        self.state.rmdir()
        role.check_inputs(spec, dict(request, config=None))
        check.assert_called_once_with(spec, self.data, None, None)
        role.check_inputs(spec, request)
        check.assert_called_with(spec, self.data, obs, None)
        check.side_effect = SystemExit('stale login')
        self.assertRaisesRegex(SystemExit, 'stale login', role.check_inputs, spec, request)
        self.assertFalse(self.state.exists())
        check.side_effect = None
        self.state.mkdir(mode=0o700)
        identity = spec['identity'].encode()
        self.save_credentials(spec)
        role.check_inputs(spec, request)
        role.checkpoint(self.state / 'config', {'identity': identity, 'live.json': role.canonical(obs),
                                               'record.json': role.canonical({'a': 2, 'z': 1})})
        role.checkpoint(self.state / 'armed', {'host': identity})
        role.check_inputs(spec, request)
        check.reset_mock()
        with self.assertRaisesRegex(SystemExit, 'incompatible credentials'):
            role.check_inputs(spec, dict(request, credentials=dict(self.creds, password='different')))
        changed = {**files, 'record.json': '{"a":1,"z":2}'}
        with self.assertRaisesRegex(SystemExit, 'incompatible configuration'):
            role.check_inputs(spec, dict(request, config=changed))
        with self.assertRaisesRegex(SystemExit, 'unexpected configuration'):
            role.check_inputs(spec, dict(request, config=None))
        (self.state / 'armed/host').write_text('different')
        self.assertRaisesRegex(SystemExit, 'incompatible activation', role.check_inputs, spec, request)
        (self.state / 'credentials/password').unlink()
        self.assertRaisesRegex(SystemExit, 'wrong installation file set', role.check_inputs, spec, request)
        self.assert_idle(check)
        self.assertFalse((self.state / 'credentials/password').exists())

    @patch.object(role, 'check_login')
    def test_fresh_prepare_refuses_earlier_provisioning_before_any_transfer(self, login):
        spec = dict(self.evaluator, credentials=sorted(self.creds), pg='user=test')
        request = dict(credentials=self.creds, config=None)
        # A lost first credential response is still safe to resume while
        # there are no provisioning attempts anywhere.
        self.save_credentials(spec)
        (self.state / '.lock').touch(mode=0o600)
        role.check_inputs(spec, request)
        login.assert_called_once()
        login.reset_mock()
        for prior in ('journal-started', 'journal', 'setup-a-started', 'setup-b', 'roster-started', 'roster'):
            with self.subTest(prior=prior):
                path = self.state / prior
                path.mkdir(mode=0o700)
                try:
                    self.assertRaisesRegex(SystemExit, 'prior provisioning', role.check_inputs, spec, request)
                    self.assertEqual(list(path.iterdir()), [])
                finally:
                    path.rmdir()
        self.assert_idle(login)

    @patch.object(role, 'check_login')
    def test_restore_compares_retained_provisioning_to_the_observed_install(self, login):
        record = {'authorities': list(self.authorities.values()),
                  'receipt_a': {'group': 'original'}, 'receipt_b': {'attached': 'original'}}
        cfg = {'record.json': json.dumps(record), 'live.json': json.dumps(self.live)}
        request = dict(credentials=self.creds, config=cfg)
        spec = self.controller | self.inputs
        identity = spec['identity'].encode()
        # A clean service machine is allowed. If setup records survive,
        # they must not contradict the authenticated installation.
        role.check_inputs(spec, request)
        role.check_inputs(spec, dict(request, roster=self.scopes))  # blank controller after completion
        self.save_credentials(spec)
        self.provision('a')
        self.provision('b')
        role.check_inputs(spec, request)
        role.checkpoint(self.state / 'config', dict(identity=identity,
                        **{k: role.canonical(json.loads(v)) for k, v in cfg.items()}))
        evidence = {'identity': identity, 'record.json': role.canonical(record)}
        with self.assertRaisesRegex(SystemExit, 'incomplete'):
            role.check_inputs(spec, dict(request, roster=self.scopes))
        role.checkpoint(self.state / 'roster-started', evidence)
        with self.assertRaises(SystemExit):  # intent only
            role.check_inputs(spec, request)
        sealed = evidence | {'roster.json': role.canonical(self.scopes)}
        role.checkpoint(self.state / 'roster', sealed)
        self.assertRaisesRegex(SystemExit, 'unexpected setup', role.check_inputs, spec, request)
        request['roster'] = self.scopes
        role.check_inputs(spec, request)
        login.reset_mock()
        role.systemctl.reset_mock()

        for name in ('setup-a/receipt', 'setup-b/receipt', 'setup-b-started/lanes',
                     'setup-a-started/request', 'roster/record.json', 'roster/identity', 'roster/roster.json',
                     'roster-started/record.json', 'roster-started/identity'):
            with self.subTest(checkpoint=name):
                path = self.state / name
                old = path.read_bytes()
                path.write_bytes(b'{}')
                try:
                    self.assertRaises(SystemExit, role.check_inputs, spec, request)
                    self.assertEqual(path.read_bytes(), b'{}')
                finally:
                    path.write_bytes(old)
        with self.assertRaisesRegex(SystemExit, 'incompatible roster'):
            role.check_inputs(spec, dict(request, roster=[self.scopes[0], dict(lane='b', scope='cc')]))
        (self.state / 'roster-started').rename(self.state.parent / 'saved')
        self.assertRaises(SystemExit, role.check_inputs, spec, request)
        self.assert_setup_calls('a', 'b')
        self.assert_idle(login)

    def prepare_roster(self):
        files = [(f'reconcile-{lane}.json', b'{}', True) for lane in 'ab']
        self.enterContext(patch.multiple(role, configuration=DEFAULT, check_snapshot=DEFAULT, check_setup=DEFAULT))
        role.configuration.return_value = files
        self.intent = {'identity': b'control1', 'record.json': b'{}'}
        self.spec = dict(self.controller, config=['live.json', 'record.json'])

    def roster(self, action='roster'):
        self.output = StringIO()
        with patch('sys.stdin', StringIO('{}')), redirect_stdout(self.output):
            if action == 'receipt':
                role.main(self.spec, action)
            else:
                role.roster(self.spec)
        return self.output.getvalue()

    def test_lost_roster_reply_checks_original_intent_on_both_read_paths(self):
        self.addCleanup(role.os.umask, role.os.umask(0o077))
        self.prepare_roster()
        role.checkpoint(self.state / 'config', self.intent | {'live.json': b'{}'})
        self.command.side_effect = [b'', role.canonical(self.scopes)]
        expected = dict(record={}, roster=self.scopes)
        self.assertEqual(json.loads(self.roster()), expected)
        self.assertEqual(self.command.call_count, 2)
        self.command.reset_mock()
        role.systemctl.reset_mock()
        role.check_setup.reset_mock()
        role.configuration.return_value = []
        self.enterContext(patch('os.geteuid', return_value=0))
        intent = self.state / 'roster-started'
        self.assertEqual(role.bundle(intent, self.intent), self.intent)
        seal = self.state / 'roster/roster.json'
        original = self.state / 'original'
        for action in ('receipt', 'roster'):
            self.assertEqual(json.loads(self.roster(action)), expected)

        def refused(mutation):
            for action in ('receipt', 'roster'):
                with self.subTest(action=action, mutation=mutation):
                    self.assertRaisesRegex(SystemExit, 'file set|conflicting roster intent', self.roster, action)
                    self.assertFalse(self.output.getvalue())

        seal.unlink()
        refused('legacy')
        seal.write_bytes(role.canonical(self.scopes))
        intent.rename(original)
        refused('missing')
        original.rename(intent)
        (intent / 'identity').write_bytes(b'control2')
        refused('different')
        (intent / 'identity').write_bytes(self.intent['identity'])
        intent.rename(original)
        intent.symlink_to(original, target_is_directory=True)
        refused('symlink')
        self.command.assert_not_called()
        role.check_setup.assert_not_called()
        role.systemctl.assert_not_called()
        self.assertFalse((self.state / '.lock').exists())

    def test_roster_observation_failure_never_replays_or_backfills(self):
        self.prepare_roster()
        self.enterContext(patch.dict(role.os.environ, PGHOSTADDR='foreign', PGSERVICEFILE='/other'))
        bad = [self.scopes[:1], self.scopes[::-1], [self.scopes[0], dict(lane='b', scope='a')]]
        for i, response in enumerate([TimeoutError(), b'{}', b'[{"lane":"a","lane":"b"}]', *map(role.canonical, bad)]):
            state = self.state / str(i)
            state.mkdir()
            with self.subTest(response=response), patch.object(role, 'STATE', state):
                self.command.reset_mock()
                self.command.side_effect = [b'', response]
                role.checkpoint(state / 'config', self.intent | {'live.json': b'{}'})
                self.assertRaises((TimeoutError, SystemExit, ValueError), self.roster)
                self.assertTrue((state / 'roster-started').exists())
                self.assertFalse((state / 'roster').exists())
                self.assertRaisesRegex(SystemExit, 'uncertain roster', self.roster)
                self.assertRaises(FileNotFoundError, role.roster_receipt, self.spec)
                self.assertEqual([c.args[0][:2] for c in self.command.call_args_list],
                                 [['hydra-fleet-initialize', 'install-rosters'], ['hydra-fleet-observe', 'roster']])
                self.assertEqual(self.command.call_args.kwargs['env'],
                                 dict(PATH=role.os.environ['PATH'], PGSERVICEFILE=str(role.RUN / 'pg.conf')))

    @patch.object(role, 'check_login')
    def test_restore_compares_optional_local_journal_before_login(self, login):
        cfg = {'record.json': '{}', 'live.json': json.dumps(self.live)}
        spec = dict(self.evaluator | self.inputs, databases=['journal_b'])
        request = dict(credentials=self.creds, config=cfg)
        self.save_credentials(spec)
        self.command.side_effect = [self.authorities['b'].encode()]
        with redirect_stdout(StringIO()):
            role.journal(spec)
        self.command.assert_called_once_with(['hydra-fleet-initialize', 'journal-b', str(self.journal_config)])
        role.check_inputs(spec, request)
        login.reset_mock()
        role.systemctl.reset_mock()
        path = self.state / 'journal/receipt'
        path.write_bytes(role.canonical(self.authorities['a']))
        self.assertRaisesRegex(SystemExit, 'journal receipt', role.check_inputs, spec, request)
        path.unlink()
        path.parent.rmdir()
        self.assertRaises(SystemExit, role.check_inputs, spec, request)
        self.assert_idle(login)

    def test_controller_checks_each_binding_and_stops_on_failed_read(self):
        lanes = {k: dict(source=dict(ledgerHistory=k * 32, first=i), ledger=dict(lineage=k * 32, policy=[k]))
                 for i, k in enumerate('ab', 1)}
        managed = dict(ledgerHistory='c' * 32, scope='group', lineage='c' * 32)
        live = dict(lanes=lanes, managed=managed)
        bindings = {f'{kind}_{k}': row for k in lanes for kind, row in lanes[k].items()} | {'managed': managed}
        spec = dict(self.controller, pg='user=hydra_control', databases=list(bindings), psql='/psql',
                    inspect='/trusted/fleet-inspect.sql')
        creds = {'password': b'fixture', 'ca.pem': b'ca'}
        replies = list(map(json.dumps, bindings.values()))
        login = self.command
        login.side_effect = replies
        role.check_login(spec, creds, live)
        for db, invocation in zip(bindings, login.call_args_list, strict=True):
            self.assertEqual(invocation.args[0], [
                '/psql', '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-d', f'service={db}',
                '-v', 'fleet_login=hydra_control', '-v', f'fleet_database={db}', '-v', 'fleet_kind=' + db.split('_')[0],
                '-v', 'fleet_check=binding', '-f', spec['inspect']])
        for i, (db, row) in enumerate(bindings.items()):
            for key in row:
                wrong = json.dumps(row | {key: 'f' * 32})
                login.side_effect = replies[:i] + [wrong]
                with self.subTest(db=db, key=key):
                    self.assertRaisesRegex(SystemExit, db, role.check_login, spec, creds, live)
        error = role.subprocess.CalledProcessError(1, '/psql', output=replies[0])
        login.reset_mock()
        login.side_effect = error
        self.assertRaises(type(error), role.check_login, spec, creds, live)
        login.assert_called_once()

    def test_blank_controller_checks_both_complete_ledger_bindings_through_its_own_login(self):
        self.state.rmdir()
        creds = dict(self.creds, password='proposed')
        bindings = {k: {'lineage': k * 32, 'policy': [k]} for k in 'ab'}
        live = {'lanes': {k: {'ledger': row} for k, row in bindings.items()},
                'managed': {'ledgerHistory': 'c' * 32, 'scope': 'group'}}
        cfg = {'record.json': '{}', 'live.json': json.dumps(live)}
        spec = dict(self.controller | self.inputs, pg='password=@PASSWORD@',
                    databases=['ledger_b', 'managed', 'ledger_a'], psql='/psql', inspect='/trusted/fleet-inspect.sql')
        request = dict(credentials=creds, config=cfg, roster=self.scopes)
        replies = {k: dict(row, scope=k * 2) for k, row in bindings.items()}

        def inspect(command, *, env, **kwargs):
            self.assertEqual(Path(env['PGSERVICEFILE']).read_text(), 'password=proposed')
            self.assertIn('fleet_login=hydra_control', command)
            if 'service=managed' in command:
                self.assertIn('fleet_check=binding', command)
                return json.dumps(live['managed'])
            self.assertIn('fleet_check=roster', command)
            lane = command[command.index('-d') + 1][-1]
            self.assertIn('fleet_database=ledger_' + lane, command)
            return json.dumps(replies[lane])

        login = self.command
        login.side_effect = inspect
        role.check_inputs(spec, request)
        self.assertEqual(login.call_count, 3)
        for lane in 'ab':
            for wrong in (bindings[lane], dict(replies[lane], scope='cc'), dict(replies[lane], policy=[])):
                with (self.subTest(lane=lane, wrong=wrong), patch.dict(replies, {lane: wrong}),
                      self.assertRaisesRegex(SystemExit, 'ledger_' + lane)):
                    role.check_inputs(spec, request)
        with patch.dict(spec, databases=['ledger_a']), self.assertRaisesRegex(SystemExit, 'missing controller'):
            role.check_inputs(spec, request)
        self.assertFalse(self.state.exists())
        role.systemctl.assert_not_called()

    def test_worker_probes_only_proposed_managed_service_and_ca(self):
        for name in ('ca.pem', 'pg.conf'):
            (role.RUN / name).write_text('installed')
        live = {'managed': {'ledgerHistory': 'c' * 32, 'lineage': 'c' * 32}}
        creds = {'password': b'proposed', 'ca.pem': b'new cert'}
        pg = '[managed]\nuser=hydra_worker\npassword=@PASSWORD@\nsslrootcert=' + str(role.RUN / 'ca.pem')
        spec = dict(role='worker', pg=pg, databases=['managed'], psql='psql', inspect='/trusted/fleet-inspect.sql')

        def inspect(command, *, env, **kwargs):
            conf = Path(env['PGSERVICEFILE'])
            ca = conf.with_name('ca.pem')
            self.assertNotEqual(conf.parent, role.RUN)
            self.assertEqual(ca.read_bytes(), creds['ca.pem'])
            self.assertEqual(conf.read_text(), f'[managed]\nuser=hydra_worker\npassword=proposed\nsslrootcert={ca}')
            self.assertNotIn('proposed', str((command, env)))
            self.assertIn('service=managed', command)
            if '-f' in command:
                self.assertIn('fleet_login=hydra_worker', command)
            return '1\n' if '-c' in command else json.dumps(live['managed'])

        login = self.command
        login.side_effect = inspect
        role.check_login(spec, creds)
        login.assert_called_once()
        self.assertEqual(login.call_args.args[0][-2:], ['-c', 'SELECT 1'])
        role.check_login(spec, creds, live)
        self.assertEqual(login.call_count, 2)
        self.assertIn('fleet_check=binding', login.call_args.args[0])
        # No substitute for ledgerHistory, even with matching lineage.
        del live['managed']['ledgerHistory']
        self.assertRaisesRegex(SystemExit, 'managed', role.check_login, spec, creds, live)
        self.assertFalse(Path(login.call_args.kwargs['env']['PGSERVICEFILE']).exists())

    def test_shared_replacement_pins_physical_standby_and_refuses_mixed_routes(self):
        for lane, row in self.live['lanes'].items():
            row['journal'].update(target=['journal_' + lane, '/pg'], epoch=0)
        standby = self.live['lanes']['b']['journal']
        record = {'evaluationRouting': 'shared-v1', 'authorities': list(self.authorities.values())}
        spec = dict(self.evaluator | self.inputs, descriptor={'shared_evaluation': True}, pg='user=hydra_eval_b',
                    databases=['journal_b'], psql='psql', inspect='/trusted/fleet-inspect.sql')

        def check(host, saved):
            cfg = {'live.json': json.dumps(self.live), 'record.json': json.dumps(saved)}
            role.check_inputs(host, dict(credentials=self.creds, config=cfg))

        login = self.command
        login.side_effect = None
        login.return_value = json.dumps(standby)
        check(spec, record)
        login.assert_called_once()
        self.assertIn('service=journal_b', login.call_args.args[0])
        self.assertIn('fleet_kind=journal', login.call_args.args[0])
        self.assertIn('fleet_login=hydra_eval_b', login.call_args.args[0])
        foreign = 'hydra-journal-v1:' + 'c' * 64
        with patch.dict(standby, authority=foreign), self.assertRaisesRegex(SystemExit, 'journal_b'):
            check(spec, dict(record, authorities=[self.authorities['a'], foreign]))
        login.return_value = json.dumps(dict(standby, authority=self.authorities['a']))
        self.assertRaisesRegex(SystemExit, 'live database pin mismatch: journal_b', check, spec, record)
        for epoch in (1, False, 0.0, None):
            with patch.dict(standby, epoch=epoch), self.assertRaisesRegex(SystemExit, 'journal_b'):
                login.return_value = json.dumps(standby)
                check(spec, record)
        row = json.dumps(standby)
        for bad in ('', row + '\n' + row, '{"epoch":1,' + row[1:]):
            login.return_value = bad
            self.assertRaises(ValueError, check, spec, record)
        for bad in ('null', '[]', '{}', '{"epoch":0}'):
            login.return_value = bad
            self.assertRaisesRegex(SystemExit, 'journal_b', check, spec, record)
        login.reset_mock()
        for saved in ({}, dict(record, evaluationRouting=None), dict(record, evaluationRouting='unknown')):
            self.assertRaisesRegex(SystemExit, 'evaluation routing', check, spec, saved)
        self.assertRaisesRegex(SystemExit, 'evaluation routing', check, dict(spec, descriptor={}), record)
        for flag in (1, 'true', None):
            bad = dict(spec, descriptor={'shared_evaluation': flag})
            with self.assertRaisesRegex(SystemExit, 'evaluation flag'):
                role.check_inputs(bad, dict(credentials=self.creds, config=None))
            self.assertRaisesRegex(SystemExit, 'evaluation flag', check, bad, record)
        with self.assertRaisesRegex(SystemExit, 'journal authorities'):
            check(spec, dict(record, authorities=record['authorities'][::-1]))
        login.assert_not_called()
        self.assertFalse(list(self.state.iterdir()))

    @patch.object(role, 'check_login')
    def test_incompatible_lock_must_not_pass_preflight(self, check):
        cfg = {'record.json': '{}', 'live.json': '{}'}
        spec = self.controller | self.inputs
        request = dict(credentials=self.creds, config=cfg)
        lock = self.state / '.lock'
        role.check_inputs(spec, request)
        self.assertFalse(lock.exists())
        lock.touch(mode=0o600)
        role.check_inputs(spec, request)
        check.reset_mock()

        def reject(entry):
            with self.subTest(entry=entry):
                self.assertRaisesRegex(SystemExit, 'lock', role.check_inputs, spec, request)

        lock.unlink()
        lock.mkdir(mode=0o700)
        reject('directory')
        with self.assertRaises(IsADirectoryError):
            lock.open('a')  # original failing installer action
        lock.rmdir()
        lock.symlink_to(self.journal_config)
        reject('symlink')
        lock.unlink()
        lock.touch(mode=0o600)
        lock.write_text('stale')
        reject('not empty')
        self.assertEqual(lock.read_text(), 'stale')
        lock.write_text('')
        lock.chmod(0o640)
        reject('wrong permissions')
        lock.chmod(0o600)
        (self.state.parent / 'linked').hardlink_to(lock)
        reject('shared file')
        self.assert_idle(check)

    def test_sync_failure_before_or_after_publish(self):
        path = self.state / 'config'
        data = {'record.json': b'original', 'identity': b'control1'}
        with patch.object(role, 'sync', side_effect=OSError), self.assertRaises(OSError):
            role.checkpoint(path, data)
        self.assertEqual(list(self.state.iterdir()), [])
        with patch.object(role, 'sync', side_effect=[None, OSError]), self.assertRaises(OSError):
            role.checkpoint(path, data)
        # Still visible in this process after the rename. This is not a
        # guarantee of survival through an actual power loss before fsync.
        self.assertEqual(role.bundle(path, data), data)
        role.checkpoint(path, data)
        with self.assertRaisesRegex(SystemExit, 'incompatible reinstall'):
            role.checkpoint(path, data | {'identity': b'control2'})
        self.assertEqual(role.bundle(path, data), data)


if __name__ == '__main__':
    unittest.main()
