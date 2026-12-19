"""Deliver SQS messages to the fixed Hydra jobset using caller-supplied IDs."""

import json
import logging
import os
import re
import urllib.request
from http.client import HTTPException

LOGGER = logging.getLogger(__name__)


class RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(RejectRedirects())


def deliver(record, url):
    message = json.loads(record["body"])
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
        receipt = json.loads(response.read(16384))
        if (
            not 200 <= response.status < 300
            or not isinstance(receipt, dict)
            or receipt.get("accepted") is not True
            or receipt.get("durable") is not True
            or type(receipt.get("runId")) is not int
            or receipt["runId"] <= 0
        ):
            raise ValueError("Hydra did not return a durable trigger receipt")


def handler(event, _context):
    url = os.environ["TRIGGER_URL"]
    failures = []
    for record in event["Records"]:
        try:
            deliver(record, url)
        except (HTTPException, OSError, ValueError) as exc:
            status = getattr(exc, "code", None)
            LOGGER.warning("Trigger delivery failed for %s (%s, %s)", record["messageId"], type(exc).__name__, status)
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}
