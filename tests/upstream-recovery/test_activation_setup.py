"""Exercise attachment evidence checks without running PostgreSQL or the installer."""
import json
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest.mock import patch

import activation_setup as setup

SERVICES = ('sr_src_b', 'sr_led_b', 'sr_man')


class Attachment:
    """Stand in for the three databases and the two distinct committed receipts."""

    def __init__(self, work, enabled, fault):
        self.enabled = enabled
        self.fault = fault
        self.services = work / 'services'
        self.services.write_text('fixture')
        self.oids = dict(zip(SERVICES, (1, 2, 3), strict=True))
        self.installed = 0
        self.changed = False
        self.refusals = []

    def route(self, service, expected):
        return {'db': expected, 'sysId': '1'}, self.oids[service]

    def sql(self, db, query):
        if setup.ACTIVATIONS in query:
            return 't' if self.enabled else 'f'
        count = self.installed if db == 'sr_man' else self.installed - 1
        if 'to_regclass' in query:
            return 't' if count == 0 else 'f'
        assert 'count(*)' in query, query
        return str(count)

    def snapshot(self, names):
        return {name: (self.installed, self.changed) for name in names}

    def pins(self, lane, dbs):
        return {}

    def run(self, args, **kwargs):
        _, _, *options, path = args
        action = options[0] if options else 'setup'
        data = json.loads(path.read_text())
        if data[setup.FLAG] is not self.enabled:
            if action == '--attach-group':
                if self.fault in self.oids:
                    self.oids[self.fault] += 10
                self.changed = self.fault == 'early write'
                reason = 'workerActivationBarrier mismatch on existing managed fleet'
            else:
                assert action == '--recover-attach-receipt'
                self.refusals.append(self.installed)
                if self.installed == 2:
                    if self.fault == 'by kind':
                        return CompletedProcess(args, 0, b'B', b'')
                    if self.fault == 'late swap':
                        self.oids['sr_man'] += 10
                    self.changed = self.fault == 'late write'
                reason = 'no installation receipt recorded for attach-group intent'
            return CompletedProcess(args, 1, b'', f'uncaught exception: {reason}'.encode())
        if action in ('setup', '--attach-group'):
            self.installed += 1
        reply = b'A' if action in ('setup', '--recover-receipt') else b'B'
        if action.startswith('--recover-') and self.fault == reply.decode():
            reply += b'changed'
        return CompletedProcess(args, 0, reply, b'')


class AttachmentEvidence(unittest.TestCase):
    def compare(self, enabled, fault=None):
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            templates = work / 'templates'
            templates.mkdir()
            (templates / 'setup-a.json').write_text('{}')
            (templates / 'attach-b.json').write_text('{"existingManaged":{}}')
            db = Attachment(work, enabled, fault)
            receipt = {'managedWarmQueue': {'destination': {}}, setup.FLAG: enabled}
            with (patch.object(setup, 'databases', return_value={k: k for k in SERVICES}),
                  patch.object(setup, 'Targets', return_value=db),
                  patch.object(setup.partial, 'verify_receipt', return_value=receipt),
                  patch.object(setup.subprocess, 'run', db.run), patch('builtins.print')):
                return setup.exercise(work, 'setup', 'psql', enabled, 'mismatch'), db.refusals

    def test_intent_not_kind(self):
        for enabled in (True, False):
            self.assertEqual(self.compare(enabled), (False, [1, 2]))
            for fault in (*SERVICES, 'A', 'B', 'by kind', 'early write', 'late write', 'late swap'):
                with self.subTest(enabled=enabled, fault=fault), self.assertRaises(AssertionError):
                    self.compare(enabled, fault)
