"""Fresh grouped queue only. No interpretation of old or unqualified retries."""
import json
import logging
import os
import re
import urllib.request
from http.client import HTTPException, HTTPResponse

from runner import RejectRedirects, check_trigger, decode, demo_run_id, gateway_reply, receipt_handle

LOGGER = logging.getLogger(__name__)
MAX_RECEIPT_BYTES = 16384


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


def deliver(record, base, wire):
    # Keep the original lane, caller ID and force intact across batch retries,
    # manual redrive and lost acknowledgements. Never mint an ID on delivery.
    message = decode(record.get("body"))
    lane = message.pop("lane", None) if isinstance(message, dict) else None
    if lane not in ("a", "b"):
        raise ValueError("invalid lane")
    check_trigger(message, wire)

    request = urllib.request.Request(
        f"{base}/{lane}/trigger", data=json.dumps(message).encode(), headers={"Content-Type": "application/json"}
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
        try:
            receipt = gateway_reply(request.full_url, response.status, data)
            _, run_id = receipt_handle(receipt, replay=None)
        except AssertionError as error:
            raise ValueError("Expected a durable trigger receipt") from error
        if not demo_run_id(lane, run_id):
            raise ValueError("Run outside the requested lane")
        return receipt


def handler(event, _context):
    base = os.environ["JOBSETS"]
    wire = os.environ["FLEET_HISTORY"]
    failures = []
    for record in event["Records"]:
        try:
            deliver(record, base, wire)
        except (HTTPException, OSError, RecursionError, ValueError) as exc:
            status = getattr(exc, "code", None)
            LOGGER.warning("Trigger delivery failed for %s (%s, %s)", record["messageId"], type(exc).__name__, status)
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}
