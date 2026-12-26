"""Candidate PostgreSQL matrix and evidence checks, independent of the runner."""

import re
from itertools import product, zip_longest


def _probes():
    probes = {
        'gateway': {'sharedEvaluation': True, 'gatewayLookup': True},
        'drain': {'sharedEvaluation': True, 'listenerDrain': True},
        'basic': {'sharedEvaluation': True},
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
    'basic': [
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
    if name not in PROBES:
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


def _strict_events(revision, tools):
    yield f'Candidate {revision}, tools {tools}'
    for n, before in enumerate(('pending:true:0', 'succeeded:false:0', 'succeeded:true:0'), 1):
        yield f'Case {n} before: {before}'
        yield f'Case {n} state:held:children first=true succeeded:false:1 nextTrue=11/11 final=succeeded:false:1'
    for n in (4, 5):
        yield f'Multi-page {n}: cursor=129/129, first=succeeded:false:1, after twelve=succeeded:false:1'
    yield 'Listener fence: pending=1 active=0 unsafe, later Start refused, existing Begin replayed, drained'
    yield 'Detached drain: listener removable while original producer remains open; new Start refused'
    yield 'Detached drain: replacement replayed without relaunch; seal confirmed against original owner'
    yield 'SetupReceiptRecovery: partial DB refusal and exact setup/attach receipt recovery verified'
    for lane, peer in (('a', 'b'), ('b', 'a')):
        src, led = f'sr_src_{lane}', f'sr_led_{lane}'
        for origin, target in ((src, f'sr_src_{peer}'), (led, f'sr_led_{peer}'), (src, 'sr_part_src'),
                               (led, 'sr_part_led'), (src, led), ('sr_man', 'sr_part_man')):
            yield re.compile(f'{lane} {origin} => {target} exit 1 bytes 0 uncaught exception: .+')
        for origin in (src, led, 'sr_man'):
            yield (f'H13 OBSERVATION {lane} {origin} => {origin}_copy committed receipt replayed '
                   'on a same-history copy with different name and OID')
    yield 'Verified 12 service redirects; byte-identical receipt replay and eight unchanged database dumps'
    yield 'H13 six same-history redirects replayed exact receipts; five unchanged copies'
    redirect = 'redirect refused, dumps unchanged; restored route resumed and replayed exactly'
    replacement = 'replacement refused without writes; original resumed once and replayed exactly'
    history = 'completed missing history and trigger; expansion retained the original policy'
    for lane in 'ab':
        yield f'H13 control {lane}_control exact receipt recovered; policy history and trigger present'
        yield f'H13 control {lane}_src {redirect}'
        yield f'H13 control {lane}_led {redirect}'
        yield f'H13 control {lane}_history {history}'
        yield (f'H13 control {lane}_offline verified inspect/continue refused, dumps unchanged; '
               'unverified continuation and replay exact')
        yield f'H13 control {lane}_man {redirect}'
        yield f'H13 control {lane}_recreate_src {replacement}'
        yield f'H13 control {lane}_recreate_led {replacement}'
        if lane == 'a':
            yield 'H13 control a_lease leased intake refused; dumps unchanged'
    record = 'Control: incident 1 retired=2, identical retry reconciled=2, conflicting proof refused'
    grant = 'Later grant: before=true:no-launch, after=true:no-launch'
    yield record
    yield 'Idle replay: before=(some "worker-22-boot-2"), after=(some "worker-22-boot-2")'
    yield f'{grant}, retired=[]'
    yield 'Control: a distinct incident retired 303 on the fresh fleet'
    for path, migrated in (('restart', 'false'), ('upgrade', 'true')):
        for state in ('idle', 'busy'):
            yield f'{path}_{state} record {record}'
            yield (f'{path}_{state} reopen Incident: migrated={migrated}, reconciled=301,302, '
                   'conflicts refused, exact retry unchanged')
            yield 'Upgrade: replacement gate retained=true'
            if state == 'busy':
                yield grant
    yield "Strict acceptance, observed blockers: {'h12': 0, 'h13': 0, 'h14': 0}"


def check_strict(revision: str, tools: str, log: str) -> None:
    """Check diagnose.py all --strict for the exact candidate and library bin directory."""
    if 'BLOCKER' in log:
        raise ValueError('strict: BLOCKER in diagnostic log')
    prefixes = ('Candidate ', 'Case ', 'Multi-page ', 'Listener fence:', 'Detached drain:',
                'SetupReceiptRecovery:', 'a sr_', 'b sr_', 'H13 OBSERVATION ', 'Verified ', 'H13 six ',
                'H13 control ', 'Control:', 'Idle replay:', 'Later grant:', 'restart_', 'upgrade_', 'Upgrade:',
                'Strict acceptance', 'Historical reproduction', 'Incomplete acceptance fixtures:')
    events = (line for line in log.splitlines() if line.startswith(prefixes))
    _verify('strict', events, _strict_events(revision, tools))


def _admission_events(name):
    if name == 'takeover':
        for mode in ('before', 'staged', 'between'):
            yield f'H15 control {mode}: four exact holds; fifth denied; restart stable'
        yield 'H15 takeover comparison: 0 blockers'
    elif name == 'activation_setup':
        for case, enabled in product(('matching', 'omitted', 'mismatch'), (False, True)):
            prefix = f'H16 control barrier={enabled} attach={case} '
            if case == 'mismatch':
                yield prefix + 'refused without dump changes; A replay exact; retrying correct flag'
                yield prefix + 'incompatible intent still refused after B commit'
            yield prefix + 'one B receipt; recovery and continuation byte-identical, dumps unchanged'
            if case == 'matching':
                yield f'H16 control expansion: barrier={enabled} workers=19,20'
        yield 'H16 setup comparison: 0 blockers'
    elif name == 'fenced':
        reset = 'H16 control: activation reset, two charges retained, second claim refused'
        yield 'H16: lost registration, both routes disabled; queued grant and direct grant refused'
        yield 'H16: archived proof survived owner loss; committed intent preceded activation and Start'
        yield 'H16: standby replayed generation 0 at 1, exact charge preserved, cold peer unchanged'
        yield reset
        yield 'H16: normal activation, exact charge preserved, cold peer unchanged'
        yield reset
    elif name == 'replan':
        yield ('H16 replan: pending reopen refused; original 19/81/0 and peer charges unchanged; '
               'activated replacement 20/82/1 claimed by worker-20-boot-2')
    else:
        raise ValueError(f'unknown admission test: {name}')


def check_admission(name, revision, tools, log):
    if 'BLOCKER' in log:
        raise ValueError(f'{name}: admission blocker')
    prefixes = ('H15 candidate', 'H15 control', 'H15 takeover', 'H16')
    events = (s for s in log.splitlines() if s.startswith(prefixes))
    tag = 'H15' if name == 'takeover' else 'H16'
    _verify(name, events, [f'{tag} candidate {revision}, tools {tools}', *_admission_events(name)])
