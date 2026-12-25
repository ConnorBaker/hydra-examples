"""Single-step actuator experiment. Dedicated disposable DB and fake provider only.

No daemon, AWS adapter or changes to Hydra. Election protects local decisions;
it cannot cancel an already-issued external command. Persist an exclusive intent
*before* handing off. On takeover reconcile that intent or stop, never replay it.
"""
import uuid

from psycopg2.extras import Json

from capacity import targets
from host_identity import check_admission, exclusive, member, require
from termination import confirmed_instance


def install(db, config):
    with db, db.cursor() as cur:
        cur.execute('''
            CREATE TABLE owner (singleton boolean PRIMARY KEY CHECK(singleton),
                                deployment jsonb NOT NULL, epoch bigint NOT NULL);
            CREATE TABLE intent (ticket text PRIMARY KEY, epoch bigint NOT NULL,
                                 command jsonb NOT NULL, survivors jsonb NOT NULL, receipt jsonb,
                                 sequence bigint GENERATED ALWAYS AS IDENTITY);
            CREATE UNIQUE INDEX single_unknown ON intent ((true)) WHERE receipt IS NULL;
            INSERT INTO owner VALUES (true, %s, 0)
        ''', (Json(config),))


def inventory(config, groups):
    require(set(groups) == set(config['groups']), 'incomplete groups')
    ids = set()
    for pool, spec in config['groups'].items():
        current = groups[pool]
        require(all(current[k] == spec[k] for k in ('arn', 'zones', 'min_nodes', 'max_nodes', 'capacity_type')),
                'changed physical group')
        desired = current['desired']
        require(type(desired) is int and spec['min_nodes'] <= desired <= spec['max_nodes']
                and len(current['instances']) <= desired, 'capacity outside inventory bounds')
        for instance in current['instances']:
            require(instance['protected'] is True and instance['zone'] in spec['zones']
                    and instance['id'] not in ids, 'ambiguous or unprotected arrival')
            ids.add(instance['id'])


def membership(groups):
    # inventory() has already checked protection, zones and global ID
    # uniqueness. Arrivals are allowed; uncorrelated losses are not.
    return {i['id']: [pool, i['zone']] for pool, g in groups.items() for i in g['instances']}


def verify_survivors(required, observed):
    require(all(observed.get(actor) == route for actor, route in required.items()),
            'missing or changed survivor; confirm inventory before continuing')


def cold_demand(projection, *, previous=None):
    """Check a fixed cold backlog with no retirement or new submissions.

    The same physical inventory can support different placement histories.
    This adapter is deliberately not usable for demand after settlement.
    """
    records, pairs = {}, []
    for request, generation, assignment, claimant, operation in projection['assignments']:
        require(request not in records and generation == assignment == 0, 'unexpected cold assignment')
        records[request] = (generation, assignment, claimant, operation)
        pairs.append([claimant, operation])
    require(sorted(pairs) == projection['held'], 'wrong cold grant projection')
    if previous is not None:
        require(previous['waiting'] + len(previous['held']) == projection['waiting'] + len(records),
                'inconsistent cold backlog')
        for request, *values in previous['assignments']:
            require(records.get(request) == tuple(values), 'changed cold assignment')
    return dict(waiting=projection['waiting'], held=pairs)


def frozen_routes(before, after, directory):
    """Lab only: both gates closed, all originally advertised routes frozen.

    Hydra compares a directory row to *admission*. Closed peers have no
    admission, so an inspection alone cannot disambiguate their routes.
    Compare a complete, independent DB read with the one at admission,
    then require the same positive, exclusive mapping as the admission.
    Never turn directoryMatches=false into a successful live route check.
    """
    first, last = directory
    require(first == last and len(first) == len(before['members']), 'directory changed or incomplete')
    routes = {row[0]: row for row in last}
    require(len(routes) == len(last), 'ambiguous directory role')
    for old in before['members']:
        key, actor = old['claimant'], old['admitted']
        require(actor and old['directoryMatches'] is True and old['directoryWorker'] == actor,
                'peer not admitted at capture')
        peer = member(after, key)
        require(peer['admitted'] is None and peer['held'] is False and peer['drainRequested'] is True
                and peer['action'] == 'waitClosed' and peer['directoryMatches'] is False
                and peer['live'] in (None, actor), 'peer not closed')
        entry = routes.get(key)
        require(entry and entry[2:] == [old['directoryRevision'], actor, old['host'], old['port'], False]
                and peer['directoryRevision'] == old['directoryRevision'] and peer['directoryWorker'] == actor
                and peer['directoryDraining'] is False, 'wrong stored directory route')


def check_closed(config, pool, charged, binding, report, directory=None):
    """This requires an *external*, stable drain until provider confirmation."""
    old = check_admission(binding)
    claimant = binding['claimant']
    slot = config['slots'][claimant]
    require(slot['pool'] == pool and all(binding[k] == config[k] for k in ('account', 'region')),
            'foreign instance')
    require(all(binding['admission'][k] == report[k] == value for k, value in config['identity'].items()),
            'foreign deployment')
    require(claimant not in charged, 'charged slot')
    now = member(report, claimant)
    for snapshot in (binding['admission'], report):
        require({m['claimant'] for m in snapshot['members']} == config['slots'].keys(), 'incomplete drain roster')
        for m in snapshot['members']:
            require(all(m[k] == config['slots'][m['claimant']][k] for k in ('host', 'port')), 'foreign drain route')
    if directory is None:
        exclusive(report, now, binding['invocation'])
    else:
        frozen_routes(binding['admission'], report, directory)
    require(old['host'] == slot['host'] and old['port'] == slot['port'] and all(
        old[k] == now[k] for k in ('host', 'port', 'directoryRevision', 'directoryWorker')),
        'changed drained binding')
    require(now['action'] == 'waitClosed' and now['drainRequested'] is True and now['admitted'] is None
            and now['held'] is False and now['live'] == binding['invocation'] and now['routeReachable'] is True,
            'not positively closed and idle')


def decide(config, groups, queue, available, drains, directory=None):
    """Prefer a missing increase. Never target a generic ASG scale-in."""
    bounds = {name: (max(g['min_nodes'], g['warm_workers']), g['max_nodes'])
              for name, g in config['groups'].items()}
    charged = dict.fromkeys(bounds, 0)
    seen = set()
    for claimant, operation in queue['held']:
        slot = config['slots'][claimant]
        require(slot['operation'] == operation and claimant not in seen, 'foreign or duplicate grant')
        charged[slot['pool']] += 1
        seen.add(claimant)
    # A DB cursor can be one-shot. Use the same validated set for demand
    # and drain exclusion. Never re-read queue['held'] as a second check.
    wanted = targets(bounds, charged, queue['waiting'], available)
    actors, claimants = set(), set()
    for instance, (binding, _) in drains.items():
        require(binding['instanceId'] == instance, 'wrong drain target')
        actor, key = binding['invocation'], binding['claimant']
        require(actor not in actors and key not in claimants, 'conflicting drains')
        actors.add(actor)
        claimants.add(key)
    for pool, group in sorted(groups.items()):
        if wanted[pool] > group['desired']:
            return dict(group=pool, arn=group['arn'], before=group['desired'], desired=wanted[pool])
    blocked = False
    for pool, group in sorted(groups.items()):
        if wanted[pool] >= group['desired']:
            continue
        blocked = True
        for instance in group['instances']:
            target = instance['id']
            if target in drains:
                binding, report = drains[target]
                check_closed(config, pool, seen, binding, report, directory)
                return dict(group=pool, arn=group['arn'], before=group['desired'], desired=group['desired'] - 1,
                            instanceId=target, invocation=binding['invocation'], claimant=binding['claimant'])
    require(not blocked, 'need a positively drained target or operator review')
    return None


class Controller:
    def __init__(self, db, config):
        self.db, self.config = db, config
        self.epoch = None

    def elect(self):
        # A single fleet per lab DB. The connection is private and never
        # returned to a pool. Disconnect releases the session advisory lock.
        require(self.epoch is None, 'already elected')
        with self.db, self.db.cursor() as cur:
            cur.execute('SELECT pg_try_advisory_lock(52560)')
            if not cur.fetchone()[0]:
                return False
            cur.execute('UPDATE owner SET epoch=epoch+1 WHERE deployment=%s RETURNING epoch', (Json(self.config),))
            row = cur.fetchone()
            if not row:
                cur.execute('SELECT pg_advisory_unlock(52560)')
                raise ValueError('incompatible deployment')
        self.epoch, = row
        return True

    def fence(self, cur):
        require(self.epoch is not None, 'not elected')
        cur.execute('SELECT 1 FROM owner WHERE epoch=%s AND deployment=%s FOR UPDATE',
                    (self.epoch, Json(self.config)))
        require(cur.fetchone(), 'stale controller')

    def consistent(self, cur, groups, candidate=None, *, confirmed=False):
        # Never accept a stale (but otherwise valid) provider snapshot as
        # permission to repeat a confirmed change, even on a new leader.
        # This lab starts exactly at its configured minima.
        desired = {p: g['min_nodes'] for p, g in self.config['groups'].items()}
        retired, invocations = set(), set()
        known = {}
        cur.execute('SELECT command,survivors FROM intent WHERE receipt IS NOT NULL ORDER BY sequence')
        for cmd, known in cur:
            require(cmd['before'] == desired[cmd['group']], 'broken capacity history')
            desired[cmd['group']] = cmd['desired']
            if 'instanceId' in cmd:
                require(cmd['instanceId'] not in retired and cmd['invocation'] not in invocations,
                        'repeated retirement in history')
                retired.add(cmd['instanceId'])
                invocations.add(cmd['invocation'])
        if confirmed:
            require(candidate['before'] == desired[candidate['group']], 'previous target changed')
            desired[candidate['group']] = candidate['desired']
        require(all(groups[name]['desired'] == expected for name, expected in desired.items()),
                'provider capacity diverged')
        require(all(i['id'] not in retired for g in groups.values() for i in g['instances']),
                'retired instance reappeared')
        if candidate:
            require(candidate.get('invocation') not in invocations, 'retired invocation')
        if confirmed and 'instanceId' in candidate:
            known.pop(candidate['instanceId'], None)
        verify_survivors(known, membership(groups))

    def step(self, provider, view):
        with self.db, self.db.cursor() as cur:
            self.fence(cur)
            cur.execute('SELECT ticket, command, survivors FROM intent WHERE receipt IS NULL')
            pending = cur.fetchone()
        if pending:
            return self.resolve(provider, *pending)
        groups = provider.snapshot()
        inventory(self.config, groups)
        command = decide(self.config, groups, **view())
        with self.db, self.db.cursor() as cur:
            self.fence(cur)
            self.consistent(cur, groups, command)
            if command is None:
                return 'idle'
            ticket = uuid.uuid4().hex
            # The desired count and named target alone cannot establish
            # that an unrelated protected instance is still present.
            survivors = membership(groups)
            if 'instanceId' in command:
                del survivors[command['instanceId']]
            cur.execute('INSERT INTO intent(ticket,epoch,command,survivors) VALUES (%s,%s,%s,%s)',
                        (ticket, self.epoch, Json(command), Json(survivors)))
        # A failure at *any* point from here leaves an unresolved record.
        # In particular, the provider is not assumed to support a CAS or
        # idempotency token. There is no automatic abort or resend path.
        provider.send(ticket, command)
        return self.resolve(provider, ticket, command, survivors)

    def resolve(self, provider, ticket, command, survivors):
        # The fake provider's independent audit is stronger than a capacity
        # read. Real AWS correlation is NOT provided by this experiment.
        receipt = provider.audit(ticket)
        require(receipt and receipt['ticket'] == ticket and receipt['command'] == command
                and receipt['complete'] is True, 'provider outcome unknown')
        groups = provider.snapshot()
        inventory(self.config, groups)
        verify_survivors(survivors, membership(groups))
        group = groups[command['group']]
        require(group['desired'] == command['desired'], 'capacity not confirmed')
        if 'instanceId' in command:
            target = command['instanceId']
            require(not any(i['id'] == target for g in groups.values() for i in g['instances']),
                    'still in inventory')
            proof = confirmed_instance(provider, dict(instanceId=target, account=self.config['account'],
                                                      region=self.config['region']))
            receipt = receipt | {'termination': proof}
        with self.db, self.db.cursor() as cur:
            self.fence(cur)
            self.consistent(cur, groups, command, confirmed=True)
            # Carry late protected arrivals into the next decision too.
            cur.execute('UPDATE intent SET receipt=%s, survivors=%s WHERE ticket=%s AND command=%s '
                        'AND survivors=%s AND receipt IS NULL',
                        (Json(receipt), Json(membership(groups)), ticket, Json(command), Json(survivors)))
            require(cur.rowcount == 1, 'changed intent')
        return 'confirmed'
