"""Exact listener-state contract for the isolated 6ba895d11 retirement trials."""
import json
import re


def require(ok, message):
    if not ok:
        raise ValueError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def check_report(report, authority, epoch, instance=None):
    """Check the whole statement; a truthy safeToRemove field is not a receipt."""
    name = report['listenerInstance']
    require(re.fullmatch('listener-[0-9a-f]{32}', name) and instance in (None, name),
            'wrong evaluator process')
    pending, active, draining = report['pendingStarts'], report['activeAttempts'], report['draining']
    require(type(pending) is int and pending >= 0 and type(draining) is bool
            and isinstance(active, list), 'invalid lifecycle counts')
    for pair in active:
        require(set(pair) == {'invocation', 'attempt'}
                and all(re.fullmatch('0|[1-9][0-9]*', x) for x in pair.values()), 'invalid active attempt')
    idle = not pending and not active
    safe = draining and idle
    expected = dict(authority=authority, epoch=epoch, listenerInstance=name,
                    status='drained' if safe else ('draining' if draining else 'serving'),
                    pendingStarts=pending, activeProducers=len(active), activeAttempts=active,
                    draining=draining, quiescent=idle, safeToRemove=safe,
                    drainReceipt=f'listener-drained-v1:{authority}:{epoch}:{name}' if safe else None)
    require(canonical(report) == canonical(expected), 'inconsistent listener report')
    return report
