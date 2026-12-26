"""Guest probes for actual Lambda batch handling against the lab gateways."""

import json
import os
import sys
from sys import monitoring

import grouped
import trigger


def observed_batch(handler, records, deliver):
    # A response with no failures cannot distinguish success from a skip.
    # Observe each real delivery's return or exception, without replacing
    # the function on the imported production module or repeating the call.
    # Each guest command runs a single synchronous batch in its own process.
    outcomes = []

    def called(code, offset, function, record):
        if function is deliver:
            outcomes.append([record['messageId']])

    def returned(code, offset, receipt):
        if code is deliver.__code__:
            outcomes[-1].extend(['receipt', receipt])

    def failed(code, offset, error):
        if code is deliver.__code__:
            outcomes[-1].extend([type(error).__name__, getattr(error, 'code', None)])

    tool = monitoring.PROFILER_ID
    events = monitoring.events
    hooks = {events.CALL: called, events.PY_RETURN: returned, events.PY_UNWIND: failed}
    monitoring.use_tool_id(tool, 'queue-drill')
    try:
        for event, callback in hooks.items():
            monitoring.register_callback(tool, event, callback)
        monitoring.set_events(tool, events.CALL | events.PY_RETURN | events.PY_UNWIND)
        response = handler({'Records': records}, None)
    finally:
        monitoring.set_events(tool, 0)
        for event in hooks:
            monitoring.register_callback(tool, event, None)
        monitoring.free_tool_id(tool)
    return response, outcomes


def deliver(path, records):
    os.environ['TRIGGER_URL'] = 'http://localhost:8080' + path
    if not isinstance(records, list):
        return trigger.deliver(records, os.environ['TRIGGER_URL'])
    response, outcomes = observed_batch(trigger.handler, records, trigger.deliver)
    return {'response': response, 'outcomes': outcomes}


def grouped_delivery(wire, records):
    os.environ.update(JOBSETS='http://peer:8082/api/v1/jobsets/demo', FLEET_HISTORY=wire)
    response, outcomes = observed_batch(grouped.handler, records, trigger.deliver)
    receipts = {mid: value for mid, kind, value in outcomes if kind == 'receipt'}
    return {'batch': response, 'receipts': receipts}


if __name__ == '__main__':
    command, target, batch = sys.argv[1:]
    probe = {'deliver': deliver, 'grouped-delivery': grouped_delivery}[command]
    print(json.dumps(probe(target, json.loads(batch))))
