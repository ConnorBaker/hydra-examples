"""Validate the one read-only grouped assignment reply, not a worker death claim."""
import json
import re
import sys


def distinct(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate field')
    return result


def require(condition, reason):
    if not condition:
        raise SystemExit(reason)


def identifier(value):
    return isinstance(value, str) and re.fullmatch('0|[1-9][0-9]*', value)


def validate(row, project, lane, trigger):
    require(isinstance(row, dict) and set(row) == {
        'project', 'jobset', 'trigger', 'invocation', 'request', 'generation',
        'state', 'winning', 'occupied', 'assignments',
    } and row['project'] == project and lane in ('a', 'b') and row['jobset'] == lane and
        trigger and row['trigger'] == trigger and
        all(identifier(row[k]) for k in ('invocation', 'request')) and row['generation'] == '0' and
        row['state'] in ('unknown', 'pending', 'succeeded', 'failed', 'cancelled') and
        (row['winning'] is None or identifier(row['winning'])) and isinstance(row['assignments'], list),
        'Wrong registry or request identity.')
    occupied = row['occupied']
    require(isinstance(occupied, list) and all(identifier(v) for v in occupied) and
            len(set(occupied)) == len(occupied), 'Missing or duplicate slot identity.')
    operations = set()
    count = 0
    for g in row['assignments']:
        require(isinstance(g, dict) and set(g) == {
            'assignment', 'operation', 'held', 'claimant', 'launch', 'actor', 'quiet',
        } and type(g['held']) is bool and identifier(g['operation']) and g['operation'] not in operations and
            identifier(g['claimant']), 'Missing or duplicate operation evidence.')
        require(not g['held'] or g['claimant'] in occupied, 'Missing hold.')
        operations.add(g['operation'])
        launch, actor, quiet = g['launch'], g['actor'], g['quiet']
        if g['assignment'] is None:
            # An unsuccessful proposal never acquired an assignment.
            require(not g['held'] and launch is None and g['operation'] != row['winning'], 'Invalid refusal.')
        else:
            n = g['assignment']
            require(type(n) is int and n == count, 'Missing or duplicate assignment.')
            count += 1
        if launch in ('claimed', 'retired-claimed'):
            require(isinstance(actor, str) and actor and (quiet is None or (
                launch == 'retired-claimed' and isinstance(quiet, str) and quiet)), 'Invalid launch evidence.')
        else:
            require(launch in (None, 'retired-unused') and actor is None and quiet is None, 'Invalid launch state.')
    require(row['winning'] is None or row['winning'] in operations, 'Missing winning operation.')


if __name__ == '__main__':
    try:
        project, lane, trigger = sys.argv[1:]
        raw = sys.stdin.buffer.read(65537)
        require(len(raw) <= 65536, 'Oversized assignment reply.')
        row = json.loads(raw.decode(), object_pairs_hook=distinct)
        validate(row, project, lane, trigger)
        del row['project']
        row['lane'] = row.pop('jobset')
        print(json.dumps(row, separators=(',', ':')))
    except (ValueError, RecursionError):
        raise SystemExit('Unexpected assignment response.') from None
