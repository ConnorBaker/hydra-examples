"""Deliver SQS messages to the fixed Hydra jobset using caller-supplied IDs."""

import json
import logging
import os
import re
import urllib.request
from http.client import HTTPException, HTTPResponse

LOGGER = logging.getLogger(__name__)
MAX_RECEIPT_BYTES = 16384


class RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ReceiptResponse(HTTPResponse):
    # CPython accepts EOF after the zero chunk in place of a complete
    # trailer section. Require the terminating CRLF, even for no trailers.
    # Fail closed below if a runtime stops calling this decoder hook.
    trailer_complete = False

    def _read_and_discard_trailer(self):
        remaining = MAX_RECEIPT_BYTES
        while remaining > 0:
            line = self.fp.readline(remaining + 1)
            if len(line) > remaining or not line.endswith(b"\r\n"):
                break
            if line == b"\r\n":
                self.trailer_complete = True
                return
            remaining -= len(line)
        raise HTTPException("Incomplete or oversized receipt trailer")


class ReceiptHandler(urllib.request.HTTPSHandler, urllib.request.HTTPHandler):
    def do_open(self, http_class, req, **kwargs):
        # Keep urllib's HTTP(S) transport and TLS context; specialize only
        # the response reader for these small receipts.
        def connect(*args, **options):
            connection = http_class(*args, **options)
            connection.response_class = ReceiptResponse
            return connection

        return super().do_open(connect, req, **kwargs)


OPENER = urllib.request.build_opener(RejectRedirects(), ReceiptHandler())


def unique_fields(fields):
    obj = dict(fields)
    if len(obj) != len(fields):
        raise ValueError("Ambiguous trigger or receipt")
    return obj


def deliver(record, url):
    message = json.loads(record["body"], object_pairs_hook=unique_fields)
    if not isinstance(message, dict) or set(message) != {"triggerId", "force"}:
        raise ValueError("Expected triggerId and force")
    trigger_id = message["triggerId"]
    if not isinstance(trigger_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", trigger_id):
        raise ValueError("Invalid trigger ID")
    if not isinstance(message["force"], bool):
        raise ValueError("Invalid force flag")

    request = urllib.request.Request(
        url, data=json.dumps(message).encode(), headers={"Content-Type": "application/json"}
    )
    with OPENER.open(request, timeout=5) as response:
        data = response.read(MAX_RECEIPT_BYTES + 1)
        if len(data) > MAX_RECEIPT_BYTES:
            raise ValueError("Oversized trigger receipt")
        # HTTPResponse.read(n) can return a valid JSON prefix on early EOF
        # without raising IncompleteRead. Never acknowledge that prefix.
        lengths = response.headers.get_all("Content-Length", [])
        encodings = response.headers.get_all("Transfer-Encoding", [])
        if encodings and (
            lengths or len(encodings) != 1 or encodings[0].lower() != "chunked"
            or not getattr(response, "trailer_complete", False)
        ):
            raise ValueError("Incomplete or ambiguous chunked receipt")
        if lengths and (
            len(lengths) != 1
            or not re.fullmatch(r"[0-9]+", lengths[0].strip())
            or int(lengths[0]) != len(data)
        ):
            raise ValueError("Incomplete or ambiguous trigger receipt")
        receipt = json.loads(data, object_pairs_hook=unique_fields)
        if (
            not 200 <= response.status < 300
            or not isinstance(receipt, dict)
            or receipt.get("accepted") is not True
            or receipt.get("durable") is not True
            or not isinstance(receipt.get("replayed"), bool)
            or type(receipt.get("runId")) is not int
            or receipt["runId"] <= 0
        ):
            raise ValueError("Hydra did not return a durable trigger receipt")
        return receipt


def handler(event, _context):
    url = os.environ["TRIGGER_URL"]
    failures = []
    for record in event["Records"]:
        try:
            deliver(record, url)
        except (HTTPException, OSError, RecursionError, ValueError) as exc:
            status = getattr(exc, "code", None)
            LOGGER.warning("Trigger delivery failed for %s (%s, %s)", record["messageId"], type(exc).__name__, status)
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}
