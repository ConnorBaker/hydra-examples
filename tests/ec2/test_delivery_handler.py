import io
import json
import unittest
from http.client import HTTPMessage, HTTPSConnection
from unittest.mock import patch
from urllib.error import HTTPError

import grouped

JOBSETS = "https://hydra.example.invalid/api/v1/jobsets/demo"
WIRE = "b" * 64


class Response(io.BytesIO):
    status = 202
    headers = HTTPMessage()


def receipt(run_id, epoch="21", replayed=True):
    body = dict(accepted=True, durable=True, runId=run_id, replayed=replayed, epoch=epoch)
    return Response(json.dumps(body).encode())


def record(message_id, suffix, force=False, lane="a"):
    return {
        "messageId": message_id,
        "body": json.dumps({"lane": lane, "triggerId": f"v2-{WIRE}-{suffix}", "force": force}),
    }


@patch.dict("os.environ", JOBSETS=JOBSETS, FLEET_HISTORY=WIRE)
class TriggerTests(unittest.TestCase):
    def assert_rejected(self, records):
        for start in range(0, len(records), 3):
            batch = records[start:start + 3]
            failures = [{"itemIdentifier": r["messageId"]} for r in batch]
            self.assertEqual(grouped.handler({"Records": batch}, None), {"batchItemFailures": failures})

    def test_both_transports_use_receipt_reader(self):
        for method in ("http_open", "https_open"):
            [handler] = [h for h in grouped.OPENER.handlers if hasattr(h, method)]
            self.assertIsInstance(handler, grouped.ReceiptHandler)
            with patch.object(grouped.urllib.request.AbstractHTTPHandler, 'do_open') as response:
                getattr(handler, method)(object())
                args, opts = response.call_args
                connection = args[0]("host.invalid", **opts)
                self.assertIs(connection.response_class, grouped.ReceiptResponse)
                if method == "https_open":
                    self.assertIsInstance(connection, HTTPSConnection)
                    self.assertTrue(connection._context.check_hostname)

    @patch.object(grouped.OPENER, "open")
    def test_early_eof_after_complete_json_is_not_a_receipt(self, send):
        body = b'{"accepted":true,"durable":true,"replayed":true,"runId":1,"epoch":"21"}'

        def reply(header, data=body):
            class Socket:
                def makefile(self, _mode):
                    return io.BytesIO(b"HTTP/1.1 202 Accepted\r\n" + header + b"\r\n\r\n" + data)

            response = grouped.ReceiptResponse(Socket())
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
            result = grouped.handler({"Records": [record(i, "retry") for i in ids]}, None)
            self.assertEqual(result, {"batchItemFailures": [{"itemIdentifier": i} for i in failed]})

    @patch.object(grouped.OPENER, "open")
    def test_ambiguous_retry_is_not_acknowledged(self, send):
        body = record("valid", "first")["body"]
        ambiguous = [
            body[:-1] + f',"triggerId":"v2-{WIRE}-second"}}',
            body[:-1] + ',"force":true}',
            body[:-1] + ',"lane":"b"}',
            body[:-1] + r',"fo\u0072ce":false}',
            None, b"\xff", body.encode("utf-16"),
            '[' * 5000 + ']' * 5000,
        ]
        messages = [{"messageId": str(i), "body": body} for i, body in enumerate(ambiguous)]
        self.assert_rejected([*messages, {"messageId": "absent-body"}])
        send.assert_not_called()

    @patch.object(grouped.OPENER, "open")
    def test_unqualified_foreign_and_inactive_records_never_reach_the_gateway(self, send):
        qualified = json.loads(record("valid", "retry")["body"])
        invalid = [
            {"triggerId": "retry", "force": False},
            {"triggerId": qualified["triggerId"], "force": False},
            dict(qualified, triggerId="retry"),
            dict(qualified, triggerId="v2-" + "c" * 64 + "-retry"),
            dict(qualified, force=1),
            dict(qualified, lane="hello"),
        ]
        records = [{"messageId": str(i), "body": json.dumps(body)} for i, body in enumerate(invalid)]
        self.assert_rejected(records)
        with patch.dict("os.environ", FLEET_HISTORY="inactive"):
            self.assertEqual(grouped.handler({"Records": [record("off", "retry")]}, None),
                             {"batchItemFailures": [{"itemIdentifier": "off"}]})
        send.assert_not_called()

    @patch.object(grouped.OPENER, "open")
    def test_missing_trigger_id_does_not_interrupt_the_batch(self, send):
        send.side_effect = [receipt(1), receipt(1001)]
        missing = {"messageId": "missing", "body": json.dumps({"lane": "a", "force": False})}
        batch = {"Records": [record("a", "first"), missing, record("b", "last", lane="b")]}
        self.assertEqual(grouped.handler(batch, None), {"batchItemFailures": [{"itemIdentifier": "missing"}]})
        self.assertEqual([call.args[0].full_url for call in send.call_args_list],
                         [JOBSETS + "/a/trigger", JOBSETS + "/b/trigger"])

    @patch.object(grouped.OPENER, "open")
    def test_ambiguous_receipts_fail_only_their_own_message(self, send):
        ok = b'{"accepted":true,"durable":true,"runId":42,"replayed":true,"epoch":"21"}'
        # The generic JSON reader can otherwise silently pick the last ID
        # or accept a truncated prefix before an unread suffix.
        wrong = Response(ok)
        wrong.status = 200
        send.side_effect = [
            wrong, Response(ok.replace(b'"runId":42', b'"runId":41,"runId":42')),
            Response(ok.ljust(16384) + b'{}'),
            Response(ok.replace(b'"replayed":true', b'"replayed":1')),
            Response(ok.ljust(16384)),
        ]
        self.assert_rejected([record("wrong-status", "first"), record("duplicate", "second")])
        failed = ("long", "ambiguous")
        batch = {"Records": [record(n, "first") for n in (*failed, "valid")]}
        self.assertEqual(grouped.handler(batch, None), {"batchItemFailures": [{"itemIdentifier": n} for n in failed]})
        self.assertEqual(send.call_count, 5)

    @patch.object(grouped.OPENER, "open")
    def test_only_the_record_with_a_wrong_lane_or_invalid_epoch_fails(self, send):
        for lane, first, last in (("a", 1, 1000), ("b", 1001, 2000)):
            for run_id, epoch in ((first - 1, "21"), (last + 1, "21"), (first, "201"), (first, "2" + str(2**128))):
                with self.subTest(lane=lane, run_id=run_id, epoch=epoch):
                    batch = {"Records": [record(n, n, lane=lane) for n in ("first", "bad", "last")]}
                    send.reset_mock()
                    send.side_effect = [
                        receipt(first, "20", replayed=False),
                        receipt(run_id, epoch),
                        receipt(last, "2" + str(2**128 - 1)),
                    ]
                    self.assertEqual(grouped.handler(batch, None),
                                     {"batchItemFailures": [{"itemIdentifier": "bad"}]})
                    self.assertEqual(send.call_count, 3)

    @patch.object(grouped.OPENER, "open")
    def test_partial_failures_preserve_the_exact_retry(self, send):
        send.side_effect = [
            receipt(41),
            HTTPError("https://hydra.example.invalid", 503, "offline", HTTPMessage(), None),
            Response(b'{"accepted": true, "durable": false, "runId": 42}'),
            receipt(1041),
        ]
        event = {
            "Records": [
                record("ok", "first"),
                record("unavailable", "retry-id", force=True, lane="b"),
                record("uncommitted", "third"),
            ]
        }
        self.assertEqual(
            grouped.handler(event, None),
            {"batchItemFailures": [
                {"itemIdentifier": "unavailable"},
                {"itemIdentifier": "uncommitted"},
            ]},
        )
        self.assert_rejected([record("invalid", "wrong/id")])
        self.assertEqual(send.call_count, 3)
        self.assertEqual(
            grouped.handler({"Records": [event["Records"][1]]}, None),
            {"batchItemFailures": []},
        )
        original = send.call_args_list[1].args[0]
        retry = send.call_args_list[3].args[0]
        self.assertEqual(original.full_url, JOBSETS + "/b/trigger")
        self.assertEqual(retry.full_url, original.full_url)
        self.assertEqual(retry.data, original.data)
        self.assertEqual(json.loads(retry.data), {"triggerId": f"v2-{WIRE}-retry-id", "force": True})


if __name__ == "__main__":
    unittest.main()
