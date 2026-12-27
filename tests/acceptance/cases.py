"""Pinned PostgreSQL matrix and evidence checks, independent of the runner."""

import re
from itertools import product, zip_longest


def _probes():
    probes = {
        'gateway': {'sharedEvaluation': True, 'gatewayLookup': True},
        'drain': {'sharedEvaluation': True, 'listenerDrain': True},
    }
    for mode, lane, case in product(('hosts', 'pods'), 'ab', ('trial', 'backlog', 'receiver', 'roster')):
        sizes = (2, 3, 4) if case == 'roster' else (None,)
        pooling = (True, False) if case in ('receiver', 'roster') else (True,)
        for size, pooled in product(sizes, pooling):
            name = f'{mode}-{lane}-{case}'
            probe = {'case': case, 'lane': lane, 'pooled': pooled, 'strict': True}
            if size is not None:
                name += f'-{size}'
                probe['size'] = size
            if not pooled:
                name += '-unpooled'
            probes[name] = {'sharedEvaluation': True, 'budgetTrial': mode, 'budgetProbe': probe}
    return probes


PROBES: dict[str, dict] = _probes()

SHARED_EVALUATION = 'shared-evaluation'

_ROUTING = {
    'gateway': [
        ('H13: six exact ledger fallbacks during primary outage, six live reads after restart; '
         'lookup, journal, grants, child bindings and cursors unchanged.'),
        ('H13: unread reply and gateway loss, exact peer lookup, intervening work and restart; '
         'both gateways read and replayed three handles with unchanged evidence. Force conflicts, '
         'malformed and foreign lookups refused. Three deliveries, no evaluator holds or builds run.'),
    ],
    'drain': [
        ('Listener drain: pending Start and blocked producer both unsafe; stable idle receipt, stale target '
         'refused, replacement delivered the original child, one released grant, exact replay.'),
    ],
    SHARED_EVALUATION: [
        ('Shared evaluation: both profiles on one primary, two authorized recoveries on one peer, '
         'four delivered children, exact replay and no remaining evaluator holds. No builds run.'),
        ('Shared saturation: A held four and queued its fifth while B was idle; B started on the same '
         'primary. All six delivered and replayed with zero evaluator holds.'),
    ],
}


def _verify(name, actual, expected):
    # Match the ordered evidence, not substrings from a traceback or totals
    # that could be satisfied by a repeated control in place of a missing one.
    for line, want in zip_longest(actual, expected):
        if isinstance(want, re.Pattern):
            if line is not None and want.fullmatch(line):
                continue
            want = want.pattern
        elif line == want:
            continue
        raise ValueError(f'{name}: expected {want!r}, got {line!r}')


def _backlog(waiting=None):
    a, b = int(waiting == 'a'), int(waiting == 'b')
    # A remote view may be explicitly unavailable, never a guessed zero.
    return re.compile(
        rf"H15: backlog expected \{{'a': {a}, 'b': {b}\}} from A/B "
        rf"\{{'a': {a}, 'b': (?:None|{b})\}} \{{'a': (?:None|{a}), 'b': {b}\}}"
    )


def _budget_events(name, events):
    options = PROBES[name]
    hosts = options['budgetTrial'] == 'hosts'
    probe = options['budgetProbe']
    case, lane, pooled, size = probe['case'], probe['lane'], probe['pooled'], probe.get('size')
    yield f'H15: strict {case} lane={lane} size={size} pooled={pooled} hosts={hosts}'
    start = 1 if lane == 'a' else 1001
    if pooled and case != 'receiver':
        yield _backlog()
    if case in ('receiver', 'trial'):
        yield 'H15: not-submitted: missing scheduled trigger; unchanged evidence and seven dumps'
        yield f'H15: budget-{lane}-1: missing grouped realization; unchanged evidence and seven dumps'
    if case == 'backlog':
        yield f'H15: {lane} Starts [] free 8 waiting [{start}]'
        yield _backlog(lane)
    elif case == 'roster':
        ids = list(range(start, start + size))
        yield re.compile('H15: initial trigger revision/position, registration revision/next source: .+')
        visits = [line for line in events if line.startswith('H15: visit ')]
        full = next((i for i, line in enumerate(visits, 1) if line.endswith(f' held {ids}')), None)
        if full is None:
            raise ValueError(f'{name}: never observed all roster holds {ids}')
        for turn, invocation in enumerate(ids * 12, 1):
            held = re.escape(str(ids)) if turn >= full else r'\[.*\]'
            yield re.compile(f'H15: visit {turn} invocation {invocation} advanced cursors .+ held {held}')
        yield f'H15: 12 complete cycles; first full set of holds at visit {full}'
        yield f'H15: {lane} Starts {ids} free {8 - size} waiting []'
        if pooled:
            yield _backlog()
    elif case == 'trial':
        other = 'b' if lane == 'a' else 'a'
        yield _backlog()
        yield f'H15: {lane.upper()} borrowed a fifth unit with {other.upper()} idle; three units available'
        yield _backlog()
        # Either contender may win. Both the original and replay inspection
        # must see exactly one waiting registration on the opposite lane.
        for winner, waiting in (('a', 'b'), ('b', 'a')):
            race = f'H15: eighth unit to {winner} ninth queued on {waiting} across repeated process replacements'
            if race in events:
                break
        else:
            raise ValueError(f'{name}: missing eighth-unit winner and opposite waiting lane')
        yield _backlog(waiting)
        yield _backlog(waiting)
        yield race
        for _ in range(4):  # admission, settlement, replay, reconciliation
            yield _backlog()
        yield 'H15: ninth admitted after release; nine exact children and replays; no local or common charges'
    yield f'H15: strict {case} completed; blockers=0'


def check_probe(name: str, log: str) -> None:
    """Check one complete build log, with or without Nix's -L prefix."""
    if name not in PROBES and name not in _ROUTING:
        raise ValueError(f'unknown packaged probe: {name}')
    if 'BLOCKER' in log:
        raise ValueError(f'{name}: BLOCKER in probe log')
    lines = (re.sub(r'^hydra-\S+> ', '', line) for line in log.splitlines())
    prefixes = ('H13:', 'H15:', 'Listener drain:', 'Shared evaluation:', 'Shared saturation:')
    events = [line for line in lines if line.startswith(prefixes)]
    if name in _ROUTING:
        _verify(name, events, _ROUTING[name])
    else:
        _verify(name, events, _budget_events(name, events))
