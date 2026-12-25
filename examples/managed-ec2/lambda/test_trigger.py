import io
import json
import unittest
from http.client import HTTPMessage, HTTPSConnection
from unittest.mock import patch
from urllib.error import HTTPError

import trigger


class Response(io.BytesIO):
    status = 200
    headers = HTTPMessage()


def record(message_id, trigger_id, force=False):
    return {
        "messageId": message_id,
        "body": json.dumps({"triggerId": trigger_id, "force": force}),
    }


class TriggerTests(unittest.TestCase):
    def test_both_transports_use_receipt_reader(self):
        for method in ("http_open", "https_open"):
            [handler] = [h for h in trigger.OPENER.handlers if hasattr(h, method)]
            self.assertIsInstance(handler, trigger.ReceiptHandler)
            with patch.object(trigger.urllib.request.AbstractHTTPHandler, 'do_open') as response:
                getattr(handler, method)(object())
                args, opts = response.call_args
                connection = args[0]("host.invalid", **opts)
                self.assertIs(connection.response_class, trigger.ReceiptResponse)
                if method == "https_open":
                    self.assertIsInstance(connection, HTTPSConnection)
                    self.assertTrue(connection._context.check_hostname)

    @patch.dict("os.environ", TRIGGER_URL="https://hydra.example.invalid/trigger")
    @patch.object(trigger.OPENER, "open")
    def test_early_eof_after_complete_json_is_not_a_receipt(self, send):
        body = b'{"accepted":true,"durable":true,"replayed":true,"runId":1}'

        def reply(header, data=body):
            class Socket:
                def makefile(self, _mode):
                    return io.BytesIO(b"HTTP/1.1 200 OK\r\n" + header + b"\r\n\r\n" + data)

            response = trigger.ReceiptResponse(Socket())
            response.begin()
            return response

        length = b"Content-Length: %d" % len(body)
        chunked = b"Transfer-Encoding: chunked"
        part = b"%x\r\n%s\r\n" % (len(body), body)
        send.side_effect = [
            reply(b"Content-Length: %d" % (len(body) + 7)),
            reply(length),
            reply(chunked, part),
            reply(chunked, part + b"0\r\n\r\n"),
            reply(length + b"\r\n" + length),
            reply(b"Connection: close"),
            reply(chunked, part + b"0\r\n"),
            reply(chunked, part + b"0\r\nExample: yes\r\n\r\n"),
            reply(chunked + b"\r\n" + chunked, part + b"0\r\n\r\n"),
            reply(b"Transfer-Encoding: unsupported"),
            reply(length + b"\r\n" + chunked, part + b"0\r\n\r\n"),
        ]
        for ids, failed in ((["short", "exact", "cut"], ["short", "cut"]),
                            (["chunks", "duplicate", "closed"], ["duplicate"]),
                            (["no-end", "trailers", "ambiguous"], ["no-end", "ambiguous"]),
                            (["unsupported", "both"], ["unsupported", "both"])):
            result = trigger.handler({"Records": [record(i, "retry") for i in ids]}, None)
            self.assertEqual(result, {"batchItemFailures": [{"itemIdentifier": i} for i in failed]})

    @patch.dict("os.environ", TRIGGER_URL="https://hydra.example.invalid/trigger")
    @patch.object(trigger.OPENER, "open")
    def test_ambiguous_retry_is_not_acknowledged(self, send):
        ok = b'{"accepted":true,"durable":true,"runId":42,"replayed":true}'
        send.side_effect = [Response(ok), Response(ok)]
        ambiguous = [
            '{"triggerId":"first","triggerId":"second","force":false}',
            '{"triggerId":"first","force":false,"force":true}',
            '[' * 5000 + ']' * 5000,
        ]
        messages = [{"messageId": str(i), "body": body} for i, body in enumerate(ambiguous)]
        self.assertEqual(trigger.handler({"Records": messages}, None),
                         {"batchItemFailures": [{"itemIdentifier": str(i)} for i in range(len(ambiguous))]})
        send.assert_not_called()

    @patch.dict("os.environ", TRIGGER_URL="https://hydra.example.invalid/trigger")
    @patch.object(trigger.OPENER, "open")
    def test_ambiguous_receipts_fail_only_their_own_message(self, send):
        ok = b'{"accepted":true,"durable":true,"runId":42,"replayed":true}'
        # The generic JSON reader can otherwise silently pick the last ID
        # or accept a truncated prefix before an unread suffix.
        send.side_effect = [
            Response(ok.replace(b'"runId":42', b'"runId":41,"runId":42')),
            Response(ok.ljust(16384) + b'{}'),
            Response(ok.replace(b'"replayed":true', b'"replayed":1')),
            Response(ok.ljust(16384)),
        ]
        failed = ("bad", "long", "ambiguous")
        batch = {"Records": [record(n, "first") for n in (*failed, "valid")]}
        self.assertEqual(trigger.handler(batch, None), {"batchItemFailures": [{"itemIdentifier": n} for n in failed]})
        self.assertEqual(send.call_count, 4)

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
