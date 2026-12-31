import io
import json
import unittest
from http.client import HTTPMessage, HTTPSConnection
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import grouped

JOBSETS = "https://hydra.example.invalid/api/v1/jobsets/demo"
CATALOG = "https://hydra.example.invalid/api/v1/jobsets/catalog"
WIRE = "b" * 64


def response(data, *headers, status=b"202 Accepted"):
    wire = b"\r\n".join((b"HTTP/1.1 " + status, *headers, b"", data))
    stream = Mock()
    stream.makefile.return_value = io.BytesIO(wire)
    reply = grouped.ReceiptResponse(stream)
    reply.begin()
    return reply


def receipt(run_id, epoch="21", replayed=True):
    body = dict(accepted=True, durable=True, runId=run_id, replayed=replayed, epoch=epoch)
    return response(json.dumps(body).encode())


def trigger(suffix, force=False, lane="a"):
    return json.dumps({"lane": lane, "triggerId": f"v2-{WIRE}-{suffix}", "force": force})


def record(message_id, suffix, **options):
    return {"messageId": message_id, "body": trigger(suffix, **options)}


@patch.dict("os.environ", JOBSETS=JOBSETS, FLEET_HISTORY=WIRE)
class TriggerTests(unittest.TestCase):
    def setUp(self):
        self.send = self.enterContext(patch.object(grouped.OPENER, "open"))

    def assert_batch(self, records, *failed):
        failures = [{"itemIdentifier": name} for name in failed]
        self.assertEqual(grouped.handler({"Records": records}, None), {"batchItemFailures": failures})

    def assert_rejected(self, records):
        for start in range(0, len(records), 3):
            batch = records[start:start + 3]
            self.assert_batch(batch, *(r["messageId"] for r in batch))

    def test_both_transports_use_receipt_reader(self):
        for method in ("http_open", "https_open"):
            [handler] = [h for h in grouped.OPENER.handlers if hasattr(h, method)]
            self.assertIsInstance(handler, grouped.ReceiptHandler)
            with patch.object(grouped.urllib.request.AbstractHTTPHandler, 'do_open') as do_open:
                getattr(handler, method)(object())
                args, opts = do_open.call_args
                connection = args[0]("host.invalid", **opts)
                self.assertIs(connection.response_class, grouped.ReceiptResponse)
                if method == "https_open":
                    self.assertIsInstance(connection, HTTPSConnection)
                    self.assertTrue(connection._context.check_hostname)

    def test_early_eof_after_complete_json_is_not_a_receipt(self):
        body = b'{"accepted":true,"durable":true,"replayed":true,"runId":1,"epoch":"21"}'

        length = b"Content-Length: %d" % len(body)
        chunked = b"Transfer-Encoding: chunked"
        part = b"%x\r\n%s\r\n" % (len(body), body)
        complete = part + b"0\r\n\r\n"
        self.send.side_effect = [
            response(body, b"Content-Length: %d" % (len(body) + 7)),
            response(body, length),
            response(part, chunked),
            response(complete, chunked),
            response(body, length, length),
            response(body, b"Connection: close"),
            response(part + b"0\r\n", chunked),
            response(part + b"0\r\nExample: yes\r\n\r\n", chunked),
            response(complete, chunked, chunked),
            response(body, b"Transfer-Encoding: unsupported"),
            response(complete, length, chunked),
        ]
        for ids, failed in ((["short", "exact", "cut"], ["short", "cut"]),
                            (["chunks", "duplicate", "closed"], ["duplicate"]),
                            (["no-end", "trailers", "ambiguous"], ["no-end", "ambiguous"]),
                            (["unsupported", "both"], ["unsupported", "both"])):
            self.assert_batch([record(i, "retry") for i in ids], *failed)

    def test_ambiguous_retry_is_not_acknowledged(self):
        body = trigger("first")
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
        self.send.assert_not_called()

    def test_unqualified_foreign_and_inactive_records_never_reach_the_gateway(self):
        qualified = json.loads(trigger("retry"))
        invalid = [
            {"triggerId": "retry", "force": False},
            {"triggerId": qualified["triggerId"], "force": False},
            dict(qualified, triggerId="retry"),
            dict(qualified, triggerId="v2-" + "c" * 64 + "-retry"),
            dict(qualified, force=1), dict(qualified, force="true"), dict(qualified, url="x"),
            dict(qualified, lane="hello"), dict(qualified, project="demo"),
        ]
        records = [{"messageId": str(i), "body": json.dumps(body)} for i, body in enumerate(invalid)]
        self.assert_rejected(records)
        with patch.dict("os.environ", FLEET_HISTORY="inactive"):
            self.assert_rejected([record("off", "retry")])
        self.send.assert_not_called()

    @patch.dict("os.environ", JOBSETS=CATALOG)
    def test_project_keeps_physical_lanes_and_run_allocations(self):
        self.send.side_effect = [receipt(1000), receipt(1000), receipt(1001)]
        self.assert_batch([record("a", "first"), record("cross", "wrong", lane="b"),
                           record("b", "last", lane="b")], "cross")
        self.assert_rejected([record("label", "invalid", lane="manual")])
        self.assertEqual([c.args[0].full_url for c in self.send.call_args_list],
                         [f"{CATALOG}/{lane}/trigger" for lane in "abb"])

    def test_missing_trigger_id_does_not_interrupt_the_batch(self):
        self.send.side_effect = [receipt(1), receipt(1001)]
        missing = {"messageId": "missing", "body": json.dumps({"lane": "a", "force": False})}
        self.assert_batch([record("a", "first"), missing, record("b", "last", lane="b")], "missing")
        self.assertEqual([call.args[0].full_url for call in self.send.call_args_list],
                         [JOBSETS + "/a/trigger", JOBSETS + "/b/trigger"])

    def test_ambiguous_receipts_fail_only_their_own_message(self):
        ok = b'{"accepted":true,"durable":true,"runId":42,"replayed":true,"epoch":"21"}'
        # The generic JSON reader can otherwise silently pick the last ID
        # or accept a truncated prefix before an unread suffix.
        self.send.side_effect = [
            response(ok, status=b"200 OK"),
            response(ok.replace(b'"runId":42', b'"runId":41,"runId":42')),
            response(ok.ljust(16384) + b'{}'),
            response(ok.replace(b'"replayed":true', b'"replayed":1')),
            response(ok.ljust(16384)),
        ]
        self.assert_rejected([record("wrong-status", "first"), record("duplicate", "second")])
        batch = [record(n, "first") for n in ("long", "ambiguous", "valid")]
        self.assert_batch(batch, "long", "ambiguous")
        self.assertEqual(self.send.call_count, 5)

    def test_only_the_record_with_a_wrong_lane_or_invalid_epoch_fails(self):
        for lane, first, last in (("a", 1, 1000), ("b", 1001, 2000)):
            for run_id, epoch in ((first - 1, "21"), (last + 1, "21"), (first, "201"), (first, "2" + str(2**128))):
                with self.subTest(lane=lane, run_id=run_id, epoch=epoch):
                    batch = [record(n, n, lane=lane) for n in ("first", "bad", "last")]
                    self.send.reset_mock()
                    self.send.side_effect = [
                        receipt(first, "20", replayed=False),
                        receipt(run_id, epoch),
                        receipt(last, "2" + str(2**128 - 1)),
                    ]
                    self.assert_batch(batch, "bad")
                    self.assertEqual(self.send.call_count, 3)

    def test_batch_refuses_unknown_ids_and_preserves_exact_retry(self):
        self.send.side_effect = [TimeoutError(), receipt(1), receipt(1001)]
        lost = record("lost", "build_1", lane="b")
        duplicate = {"messageId": "duplicate", "body": '{"lane":"b",' + lost["body"][1:]}
        self.assert_batch([lost, duplicate, record("done", "build_1")], "lost", "duplicate")
        self.assert_batch([lost])
        for delivery, lane in zip(self.send.call_args_list, "bab", strict=True):
            req = delivery.args[0]
            self.assertEqual(req.full_url, f"{JOBSETS}/{lane}/trigger")
            self.assertEqual(json.loads(req.data), {"triggerId": f"v2-{WIRE}-build_1", "force": False})
        self.assertRaises(ValueError, grouped.deliver, lost, JOBSETS, "inactive")
        self.assertEqual(self.send.call_count, 3)

    def test_partial_failures_preserve_the_exact_retry(self):
        self.send.side_effect = [
            receipt(41),
            self.enterContext(HTTPError("https://hydra.example.invalid", 503, "offline", HTTPMessage(), None)),
            response(b'{"accepted": true, "durable": false, "runId": 42}'),
            receipt(1041),
        ]
        failed = record("unavailable", "retry-id", force=True, lane="b")
        self.assert_batch([record("ok", "first"), failed, record("uncommitted", "third")],
                          "unavailable", "uncommitted")
        self.assert_rejected([record("invalid", "wrong/id")])
        self.assertEqual(self.send.call_count, 3)
        self.assert_batch([failed])
        original = self.send.call_args_list[1].args[0]
        retry = self.send.call_args_list[3].args[0]
        self.assertEqual(original.full_url, JOBSETS + "/b/trigger")
        self.assertEqual(retry.full_url, original.full_url)
        self.assertEqual(retry.data, original.data)
        self.assertEqual(json.loads(retry.data), {"triggerId": f"v2-{WIRE}-retry-id", "force": True})


if __name__ == "__main__":
    unittest.main()
