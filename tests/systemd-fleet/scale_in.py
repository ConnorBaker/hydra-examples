"""Peer-loss lab only. The provider is simulated; PostgreSQL and routes aren't.

The driver holds submissions and the drain policy fixed. All Hydra observations
use read-only transactions. The experiment owns a separate scratch database.
"""
from contextlib import closing
from copy import deepcopy
import json
import sys

import psycopg2

from elected import Controller, install
from simulated_provider import Provider


ROUTES = '''
  SELECT claimant::text,encode(journal,'hex'),revision::bigint,convert_from(worker,'UTF8'),
         convert_from(host,'UTF8'),port,draining
  FROM hydra_executor_directory.roles ORDER BY claimant,journal
'''


def observe(expected=None):
    with closing(psycopg2.connect(dbname='managed')) as db:
        db.set_session(isolation_level='REPEATABLE READ', readonly=True)
        with db, db.cursor() as cur:
            cur.execute(ROUTES)
            rows = [list(r) for r in cur]
            if expected is None:
                return rows
            # Require exactly the four children that were submitted, each
            # with a successful build. Zero active grants alone isn't idle.
            cur.execute('''
                SELECT c.invocation::bigint,r.generation,r.state,r.success_reference IS NOT NULL
                FROM hydra_realization_registration.bindings c FULL JOIN
                     hydra_resource_reserved.recoverable_requests r USING(request_id)
                ORDER BY c.invocation''')
            assert cur.fetchall() == [(n, 0, 'succeeded', True) for n in sorted(expected)]
            cur.execute('SELECT count(*) FROM hydra_resource_reserved.slot_grants WHERE held')
            assert cur.fetchone() == (0,)
            return rows, dict(waiting=0, held=[])


def refused(step, why):
    try:
        step()
    except ValueError as error:
        assert why in str(error), error
        return
    raise AssertionError('expected refusal: ' + why)


def exercise(db, data):
    group = dict(arn='simulated:steady', zones=['zone-1', 'zone-2'], capacity_type='ON_DEMAND',
                 min_nodes=1, max_nodes=2, warm_workers=1)
    binding = data['binding']
    target, actor = binding['instanceId'], binding['invocation']
    config = dict(account='123456789012', region='us-east-2', groups=dict(steady=group),
                  slots=data['slots'], identity=data['identity'])
    provider = Provider(config['groups'])
    controller = Controller(db, config)
    if 'ack' not in data:
        install(db, config)
    assert controller.elect()
    routes, idle = observe(data['runs'])
    view = dict(queue=idle, available=['steady'], drains={target: (binding, data['closed'])})

    def step():
        return controller.step(provider, lambda: view)

    if 'ack' not in data:
        assert controller.epoch == 1
        # Replay the original two charged assignments. One instance was
        # subsequently lost; a replacement for that one hasn't arrived.
        assert controller.step(provider, lambda: dict(queue=dict(waiting=0, held=data['held']),
                                                       available=['steady'], drains={})) == 'confirmed'
        assert provider.groups['steady']['desired'] == 2
        provider.groups['steady']['instances'] = [dict(id=target, protected=True, zone='zone-1')]
        refused(step, 'indeterminate peer')
        view['directory'] = (data['routes'], routes)
        view['queue'] = dict(waiting=0, held=[r for r in data['held'] if r[0] == binding['claimant']])
        refused(step, 'charged slot')
        view['queue'] = idle
        assert len(provider.sent) == 1
        # The provider has accepted a targeted removal, not proven exit.
        # Persist the unresolved intent; only the driver can stop this VM.
        provider.state = 'running'
        refused(step, 'termination not confirmed')
        [_, (ticket, cmd)] = provider.sent
        assert cmd == dict(arn=group['arn'], group='steady', before=2, desired=1,
                           instanceId=target, invocation=actor, claimant=binding['claimant'])
        with db, db.cursor() as cur:
            cur.execute('SELECT ticket,receipt FROM intent WHERE receipt IS NULL')
            assert cur.fetchall() == [(ticket, None)]
        return dict(ack=provider.audit(ticket), inventory=provider.snapshot())

    # New connection, fresh election. Replay only the provider's completed
    # *observation*. The command itself must never be sent a second time.
    assert controller.epoch == 2 and data['routes'] == routes
    ack = data['ack']
    provider.completed[ack['ticket']] = ack
    # Reuse the actual post-send snapshot, not the constructor's defaults
    # (those would silently forget a stale target or a new arrival).
    provider.groups = deepcopy(data['inventory'])
    current = provider.groups['steady']
    current['desired'] = 2
    refused(step, 'capacity not confirmed')
    current['desired'] = data['inventory']['steady']['desired']
    current['instances'].append(dict(id=target, protected=True, zone='zone-1'))
    refused(step, 'still in inventory')
    current['instances'].pop()
    assert provider.snapshot() == data['inventory']
    provider.state = 'running'
    refused(step, 'termination not confirmed')
    provider.state = 'terminated'  # driver observed exact QEMU process exit
    assert step() == 'confirmed' and step() == 'idle' and not provider.sent
    with db, db.cursor() as cur:
        cur.execute('SELECT epoch,command,receipt FROM intent ORDER BY sequence')
        [(first, increase, _), (second, command, receipt)] = cur.fetchall()
        assert first == second == 1 and increase['desired'] == 2
        assert command == ack['command'] and receipt == ack | {'termination': receipt['termination']}
        assert receipt['termination']['instanceId'] == target
        return receipt['termination']


if __name__ == '__main__':
    if sys.argv[1:] == ['routes']:
        print(json.dumps(observe()))
    else:
        with closing(psycopg2.connect(dbname='capacity_lab')) as lab:
            print(json.dumps(exercise(lab, json.load(sys.stdin))))
