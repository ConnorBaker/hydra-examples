"""Fresh grouped queue only. No interpretation of old or unqualified retries."""
import json
import os
import re
from http.client import HTTPException

import trigger


def deliver(record, base, wire):
    # Keep the original lane, caller ID and force intact across batch retries,
    # manual redrive and lost acknowledgements. Never mint an ID on delivery.
    message = json.loads(record['body'], object_pairs_hook=trigger.unique_fields)
    if not isinstance(message, dict) or set(message) != {'lane', 'triggerId', 'force'}:
        raise ValueError('Expected lane, triggerId and force')
    lane = message.pop('lane')
    if lane not in ('a', 'b') or not re.fullmatch('[0-9a-f]{64}', wire):
        raise ValueError('Wrong lane or inactive group')
    if not isinstance(message['triggerId'], str) or not re.fullmatch(f'v2-{wire}-[a-zA-Z0-9_-]{{1,32}}', message['triggerId']):
        raise ValueError('Wrong trigger history')
    return trigger.deliver(dict(record, body=json.dumps(message)), f'{base}/{lane}/trigger')


def handler(event, _context):
    failures = []
    for record in event['Records']:
        try:
            deliver(record, os.environ['JOBSETS'], os.environ['FLEET_HISTORY'])
        except (HTTPException, OSError, RecursionError, ValueError) as exc:
            trigger.LOGGER.warning('Grouped delivery failed for %s (%s)', record['messageId'], type(exc).__name__)
            failures.append({'itemIdentifier': record['messageId']})
    return {'batchItemFailures': failures}
