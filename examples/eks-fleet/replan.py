"""Check a read-only preflight and one scheduler reply. Neither proves Pod death."""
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


def validate(row, lane, trigger):
    require(isinstance(row, dict) and set(row) == {
        'project', 'jobset', 'trigger', 'invocation', 'request', 'generation',
        'state', 'winning', 'occupied', 'assignments',
    } and row['project'] == 'demo' and lane in ('a', 'b') and row['jobset'] == lane and
        trigger and row['trigger'] == trigger and
        all(identifier(row[k]) for k in ('invocation', 'request')) and row['generation'] == '0' and
        row['state'] in ('unknown', 'pending', 'succeeded', 'failed', 'cancelled') and
        (row['winning'] is None or identifier(row['winning'])) and isinstance(row['assignments'], list),
        'Wrong registry or request identity.')
    occupied = row['occupied']
    require(isinstance(occupied, list) and all(identifier(v) for v in occupied) and
            len(set(occupied)) == len(occupied), 'Missing or duplicate slot identity.')
    operations = set()
    numbers = []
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
            require(type(n) is int and n == len(numbers), 'Missing or duplicate assignment.')
            numbers.append(n)
        if launch in ('claimed', 'retired-claimed'):
            require(isinstance(actor, str) and actor and (quiet is None or (
                launch == 'retired-claimed' and isinstance(quiet, str) and quiet)), 'Invalid launch evidence.')
        else:
            require(launch in (None, 'retired-unused') and actor is None and quiet is None, 'Invalid launch state.')
    require(row['winning'] is None or row['winning'] in operations, 'Missing winning operation.')
    return len(numbers)


def closed(grant, vanished):
    # The only recognized closures on this Pod profile. A recorded loss
    # must bind the actual claim; no new evidence is sent to the writer.
    if grant['held']:
        return False
    if vanished:
        return (grant['launch'] == 'retired-claimed' and grant['actor'] == vanished and
                grant['quiet'] == 'pod-terminated:' + vanished)
    return (grant['launch'] == 'retired-unused' or
            (grant['launch'] == 'retired-claimed' and grant['quiet'] == 'whole-action-joined'))


def inspect(mode, lane, trigger, claimant, operation, actor, fallback, data):
    row = json.loads(data, object_pairs_hook=distinct)
    count = validate(row, lane, trigger)
    if mode == 'inspect':
        # Only project the lane after checking the registration identity.
        del row['project']
        row['lane'] = row.pop('jobset')
        return json.dumps(row, separators=(',', ':'))
    # A competing claim can still arrive after this snapshot. Keeping the
    # response check below is essential even after successful preflight.
    require(row['state'] == 'pending' and row['winning'] == operation, 'Wrong state or operation.')
    grants = row['assignments']
    # Refusals have no assignment. Every *earlier assignment* must be
    # retired and released before allowing a new operator mutation.
    for prior in grants:
        if prior['assignment'] is not None and prior['assignment'] < count - 1:
            require(closed(prior, '') or closed(prior, prior['actor']), 'Unconfirmed prior retirement.')
    held = [g for g in grants if g['held']]
    if mode == 'quiesced':
        # This is a separate decision, not a retry of loss or no-show.
        # Never infer closure from an absent Pod, an empty slot, or a
        # nonempty but unrecognized proof. The writer rechecks the winner.
        require(fallback and not held, 'Expected released work and a fallback.')
        current = next((g for g in grants if g['operation'] == operation), None)
        require(current and current['claimant'] == claimant and current['assignment'] == count - 1,
                'Not the latest grant on this claimant.')
        require(closed(current, actor),
                'Expected an unused retirement, a completed join or an exact recorded Pod termination.')
    else:
        require(len(held) == 1 and held[0]['claimant'] == claimant and held[0]['operation'] == operation,
                'Expected exactly one matching held operation.')
    # Fast refusal only. Use atomic --require-replacement when retiring
    # an unused grant. A lost-worker command has different preconditions.
    require(fallback not in row['occupied'], 'Requested fallback already occupied.')
    require(all(g['claimant'] != fallback for g in grants), 'Requested fallback already tried for this request.')
    if mode == 'quiesced':
        return str(count)
    current = held[0]
    require(current['assignment'] == count - 1 and current['quiet'] is None, 'Not the current active grant.')
    if mode == 'unused':
        require(current['launch'] is None and current['actor'] is None, 'Launch already recorded.')
    else:
        require(mode == 'lost' and actor and current['actor'] == actor and
                current['launch'] in ('claimed', 'retired-claimed'), 'Expected this exact claimed Pod.')
    return str(current['assignment'] + 1)


def check(mode, fallback, operation, expected, data):
    if mode == 'unused' and data == 'claimed':
        raise SystemExit('Retirement raced a claim. Check the exact actor, hold and quiet evidence.')
    if mode in ('unused', 'quiesced') and fallback and data in ('fallback-occupied', 'fallback-unavailable'):
        raise SystemExit(f'Replacement guard refused: {data}. Check current eligibility.')
    if mode == 'lost' and data == 'unrecorded':
        raise SystemExit('No recorded claim. This is not proof of an unused assignment.')
    if mode in ('unused', 'lost') and data == {'lost': 'retired-claimed', 'unused': 'retired-unused'}[mode]:
        if fallback:
            raise SystemExit(f'{data} without replacement despite requested fallback.')
        return data
    if fallback and operation:
        reply = json.loads(data, object_pairs_hook=distinct)
        if isinstance(reply, dict):
            assignment = reply.get('assignment')
            if type(assignment) is int and str(assignment) == expected and reply == {
                'action': 'replanned', 'assignment': assignment, 'claimant': fallback, 'operation': operation,
            }:
                return json.dumps(reply, separators=(',', ':'))
    raise ValueError('unexpected reply')


if __name__ == '__main__':
    try:
        action, *args = sys.argv[1:]
        limit = 65536 if action == 'inspect' else 4096
        raw = sys.stdin.buffer.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('oversized reply')
        parse = {'inspect': inspect, 'check': check}[action]
        print(parse(*args, raw.decode('utf-8').removesuffix('\n')))
    except (ValueError, RecursionError):
        raise SystemExit('Unexpected assignment or scheduler response.') from None
