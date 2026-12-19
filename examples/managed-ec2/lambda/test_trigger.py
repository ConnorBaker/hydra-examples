import io
import json
import unittest
from http.client import HTTPMessage
from unittest.mock import patch
from urllib.error import HTTPError

import trigger


class Response(io.BytesIO):
    status = 200


def record(message_id, trigger_id, force=False):
    return {
        "messageId": message_id,
        "body": json.dumps({"triggerId": trigger_id, "force": force}),
    }


class TriggerTests(unittest.TestCase):
    @patch.dict("os.environ", TRIGGER_URL="https://hydra.example.invalid/trigger")
    @patch.object(trigger.OPENER, "open")
    def test_partial_failures_preserve_the_exact_retry(self, send):
        receipt = {"accepted": True, "durable": True, "runId": 41, "replayed": True}
        send.side_effect = [
            Response(json.dumps(receipt).encode()),
            HTTPError("https://hydra.example.invalid", 503, "offline", HTTPMessage(), None),
            Response(b'{"accepted": true, "durable": false, "runId": 42}'),
            Response(json.dumps(receipt).encode()),
        ]
        event = {
            "Records": [
                record("ok", "first"),
                record("unavailable", "retry-id", force=True),
                record("uncommitted", "third"),
                record("invalid", "wrong/id"),
            ]
        }
        self.assertEqual(
            trigger.handler(event, None),
            {"batchItemFailures": [
                {"itemIdentifier": "unavailable"},
                {"itemIdentifier": "uncommitted"},
                {"itemIdentifier": "invalid"},
            ]},
        )
        self.assertEqual(send.call_count, 3)
        self.assertEqual(
            trigger.handler({"Records": [event["Records"][1]]}, None),
            {"batchItemFailures": []},
        )
        original = send.call_args_list[1].args[0]
        retry = send.call_args_list[3].args[0]
        self.assertEqual(retry.data, original.data)
        self.assertEqual(json.loads(retry.data), {"triggerId": "retry-id", "force": True})


if __name__ == "__main__":
    unittest.main()
