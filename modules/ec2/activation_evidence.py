"""Pure evidence checks for candidate barrier readmission, not first registration.

Use duplicate-rejecting JSON decoding. The caller pins policy, EC2/SSH and
boot identity, and durably retains the evidence *before* attempting activation.
"""
import re
from copy import deepcopy
from functools import wraps

from host_identity import checked_route, member, require
from static_operator import matches


def _validate(check):
    @wraps(check)
    def checked(*args, **kwargs):
        try:
            return check(*args, **kwargs)
        except (KeyError, TypeError, AttributeError, IndexError):
            raise ValueError('malformed activation evidence') from None
    return checked


def _generation(n):
    return type(n) is int and 0 <= n < 2**63


def _check_member(row, fleet, route, opened, pending, before):
    claimant, revision, actor, host, port = route
    generation, held = row['generation'], row['held']
    active = opened and not pending
    require(_generation(generation) and type(held) is bool and (not held or (active and generation > 0)),
            'invalid worker charge')
    token = binding = admitted = None
    if opened:
        admitted = actor
        token = row['activationToken']
        require(isinstance(token, str) and token.strip(), 'missing opening token')
        binding = dict(fleet, claimant=claimant, actor=actor, host=host, port=port, generation=generation,
                       directoryRevision=revision, activationToken=token)
    if before is not None:
        old = member(before, claimant)
        require(old['activationToken'] == token and generation >= old['generation'] and
                (opened or generation == old['generation']) and
                (not held or old['held'] or generation > old['generation']),
                'changed opening or inconsistent grant count')
    if not opened:
        action, reasons = 'waitClosed', [{'kind': 'routeUnreachable'}, {'kind': 'gateClosed'}]
    elif held:
        action, reasons = 'keepHeld', [{'kind': 'slotHeld', 'generation': generation}]
    else:
        action, reasons = 'keepServing', [{'kind': 'activationPending'}] if pending else []
    # A closed peer cannot have directoryMatches=true. Check the actual stored
    # address as well as the configured one and the independent capacity view.
    expected = {
        'claimant': claimant, 'host': host, 'port': port, 'drainRequested': False, 'expectedWorker': None,
        'held': held, 'generation': generation, 'admitted': admitted, 'live': admitted, 'routeReachable': opened,
        'directoryWorker': actor, 'directoryRevision': revision, 'directoryHost': host, 'directoryPort': port,
        'directoryDraining': False, 'directoryMatches': opened, 'action': action, 'readyForLaunch': not reasons,
        'blockingReasons': reasons, 'activationRequired': True, 'activated': active, 'activationToken': token,
        'activationBinding': binding,
    }
    require(matches(row, expected), 'inconsistent inspected worker or activation binding')
    return token


def _inspect(report, policy, slots, routes, who, actor, before=None, *, active=False):
    fleet = {k: policy[k] for k in ('pool', 'history', 'wireHistory', 'scope')}
    require(policy['workerActivationBarrier'] is report['workerActivationBarrier'] is True and
            policy['allowReopen'] is False and policy['allowDrain'] is True and
            all(isinstance(v, str) and v.strip() and v == report[k] for k, v in fleet.items()),
            'wrong barrier policy or fleet')
    workers = policy['members']
    require(isinstance(workers, list) and isinstance(policy['claimants'], list) and
            len(set(policy['claimants'])) == len(workers) and
            len(workers) == len(slots) == len(report['members']) and {m['host'] for m in workers} == slots.keys() and
            sorted(m['claimant'] for m in workers) == sorted(policy['claimants']), 'ambiguous roster')
    actors = [actor, *(s['actor'] for s in slots.values())]
    require(all(re.fullmatch('[a-f0-9]{32}', a) for a in actors) and len(set(actors)) == len(actors),
            'invalid or reused invocation')
    expected, tokens = [], set()
    for m in workers:
        host, port, claimant = m['host'], m['port'], m['claimant']
        require(m['drainRequested'] is False and 'expectedWorker' not in m and re.fullmatch('[1-9][0-9]*', claimant)
                and isinstance(host, str) and host.strip() and type(port) is int and 0 < port < 65536,
                'invalid worker policy')
        slot = slots[host]
        opened, revision, invocation = slot['running'], slot['revision'], slot['actor']
        require(type(opened) is bool and type(revision) is int and 0 < revision < 2**63, 'invalid capacity slot')
        if claimant == who:
            require(not opened and revision + 1 < 2**63, 'expected a stopped slot')
            opened, revision, invocation = True, revision + 1, actor
        route = claimant, revision, invocation, host, port
        expected.append([claimant, str(revision), invocation, host, port, False])
        waiting = claimant == who and not active
        token = _check_member(member(report, claimant), fleet, route, opened, waiting, before)
        if token is not None:
            require(token not in tokens, 'reused opening token')
            tokens.add(token)
    require(isinstance(routes, list) and matches(sorted(routes), sorted(expected)), 'changed capacity routes')
    return member(report, who)


@_validate
def pending(inventory, worker, model, account, actor, report, policy, slots, routes) -> dict:
    """Join the pinned invocation to the idle, live, non-dispatchable opening."""
    checked_route(inventory, worker, model, report)
    region, instance = inventory['region'], inventory['hosts'][worker]['instance_id']
    require(re.fullmatch('[0-9]{12}', account) and re.fullmatch('[a-z]+(?:-[a-z]+)+-[0-9]+', region) and
            re.fullmatch('i-[a-f0-9]{17}', instance), 'invalid EC2 identity')
    require(type(model['port']) is int and isinstance(model['claimants'], list), 'invalid worker model')
    require({name for name, h in inventory['hosts'].items() if h['role'] == 'worker'} == slots.keys(),
            'wrong inventory roster')
    ids = [inventory['hosts'][h]['instance_id'] for h in slots]
    require(all(re.fullmatch('i-[a-f0-9]{17}', item) for item in ids) and len(set(ids)) == len(ids),
            'ambiguous worker instances')
    for m in policy['members']:
        host = inventory['hosts'][m['host']]
        endpoint = inventory['endpoints']['workers'][host['slot']]
        require(host['role'] == 'worker' and matches(endpoint, {'host': m['host'], 'port': m['port']}),
                'wrong inventory route')
    who = model['claimant']
    _inspect(report, policy, slots, routes, who, actor)
    return {'account': account, 'region': region, 'instanceId': instance,
            'claimant': who, 'invocation': actor, 'admission': deepcopy(report)}


@_validate
def preflight(evidence, report, policy, slots, routes):
    """Verify continuity of every opening, even before an activation retry."""
    who = evidence['claimant']
    active = member(report, who)['activated']
    require(type(active) is bool, 'invalid activation state')
    row = _inspect(report, policy, slots, routes, who, evidence['invocation'], evidence['admission'], active=active)
    saved = member(evidence['admission'], who)['activationBinding']
    expected = dict(saved, generation=row['generation']) if active else saved
    require(matches(row['activationBinding'], expected), 'changed activation binding')
    return row


@_validate
def confirm(evidence, report, policy, slots, routes, reply) -> None:
    """After revalidating saved pending evidence, check reply then active readback.

    Use the original (pre-registration) slots. A replay may already see grants;
    inspection reports the *current* count in its nested binding on this opening.
    """
    before, who = evidence['admission'], evidence['claimant']
    # Both snapshots must describe exactly the same physical directory.
    old = _inspect(before, policy, slots, routes, who, evidence['invocation'])
    now = _inspect(report, policy, slots, routes, who, evidence['invocation'], before, active=True)
    binding = dict(old['activationBinding'])
    require(matches(binding, dict(now['activationBinding'], generation=old['generation'])),
            'changed activation binding')
    original = binding.pop('generation')
    current, replayed = reply['currentGeneration'], reply['replayed']
    require(type(replayed) is bool and _generation(current) and original <= current <= now['generation']
            and (replayed or current == original), 'inconsistent activation generation')
    expected = dict(binding, status='activated', outcomeClass='activated', activatedGeneration=original,
                    currentGeneration=current, replayed=replayed)
    require(matches(reply, expected), 'wrong activation receipt')
