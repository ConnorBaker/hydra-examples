"""Test the guest observer without contacting a gateway."""

import unittest
from email.message import Message
from urllib.error import HTTPError

from .delivery import deliver, grouped_delivery, observed_batch


class BatchTests(unittest.TestCase):
    def test_real_handlers_refuse_invalid_records(self):
        records = [dict(messageId='bad', body='{}')]
        response = dict(batchItemFailures=[dict(itemIdentifier='bad')])
        self.assertEqual(deliver('/unused', records), dict(response=response, outcomes=[['bad', 'ValueError', None]]))
        self.assertEqual(grouped_delivery('a' * 64, records), dict(batch=response, receipts={}))

    def test_only_observe_original_calls(self):
        calls = []
        receipt = {'runId': 1}

        def submit(record, url):
            calls.append(record['messageId'])
            if record['messageId'] == 'conflict':
                raise HTTPError(url, 409, 'conflict', Message(), None)
            return receipt

        def handler(event, context):
            for record in event['Records']:
                if record['messageId'] == 'skip':
                    continue
                try:
                    submit(record, 'unused')
                except HTTPError as error:
                    error.close()
            return 'handled'

        records = [dict(messageId=mid) for mid in ('skip', 'accepted', 'conflict')]
        expected = [['accepted', 'receipt', receipt], ['conflict', 'HTTPError', 409]]
        for _ in range(2):
            self.assertEqual(observed_batch(handler, records, submit), ('handled', expected))
        self.assertEqual(calls, ['accepted', 'conflict'] * 2)
