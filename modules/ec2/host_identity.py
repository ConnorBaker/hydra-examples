"""Common admission and loss checks. No cloud SDK, transport, mutation or election."""

import re


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "ambiguous JSON key")
    return result


def capacity_demand(report):
    require(isinstance(report, dict) and report.get('status') == 'ok' and report.get('mode') == 'inspect'
            and type(report.get('epoch')) is int and report['epoch'] >= 0 and isinstance(report.get('members'), list)
            and report['members'] and all(isinstance(m, dict) and 'status' not in m and
                isinstance(m.get('blockingReasons'), list) and m.get('readyForLaunch') is (not m['blockingReasons'])
                for m in report['members']),
            'invalid host inspection')
    view = report.get('demand')
    counts = {'pending', 'charged', 'selected', 'unreserved', 'pulse'}
    require(isinstance(view, dict) and view.keys() == counts | {'singleStatementSnapshot', 'routes'}
            and view['singleStatementSnapshot'] is True and isinstance(view['routes'], list) and len(view['routes']) <= 4096
            and all(type(view[k]) is int and view[k] >= 0 for k in counts)
            and type(report.get('pulse')) is int and report['pulse'] == view['pulse']
            and view['unreserved'] <= view['pending'] and (not view['pending'] or view['selected']),
            'invalid capacity observation')
    return view


def member(report, claimant):
    require(report["status"] == "ok" and report["mode"] == "inspect", "expected a read-only inspection")
    members = report["members"]
    require(isinstance(members, list) and all(isinstance(m["claimant"], str) for m in members),
            "invalid inspected roster")
    by_id = {m["claimant"]: m for m in members}
    require(len(by_id) == len(members) and claimant in by_id, "missing or ambiguous claimant")
    return by_id[claimant]


def exclusive(report, target, actor):
    # A grouped machine owns one claimant. Neither the endpoint nor the
    # instance may simultaneously identify a different claimant, even when
    # only the directory still knows about it.
    for other in report['members']:
        if other['claimant'] != target['claimant']:
            require(other['host'] != target['host'] and all(other.get(key) != actor for key in
                    ('admitted', 'directoryWorker', 'live')), 'worker or route shared between claimants')
            # Inspection gives the configured address, not the stored one.
            # If a peer still advertises a route, require the positive check
            # that its *stored* route is its own configured address.
            require('directoryWorker' in other and (other['directoryWorker'] is None or
                    other.get('directoryMatches') is True), 'indeterminate peer directory route')


UUID = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
PROJECT = r'[a-z][a-z0-9-]{4,28}[a-z0-9]'
IDENTITY = {
    'azure': (UUID, r'[a-z][a-z0-9]+', rf'(?i:{UUID})'),
    'gcp': (PROJECT, r'[a-z]+-[a-z]+[0-9]+', r'[1-9][0-9]{0,19}'),
    'ec2': (r'[0-9]{12}', r'[a-z]+(?:-[a-z]+)+-[0-9]+', r'i-[a-f0-9]{17}'),
}


def machine(inventory, worker, account):
    host = inventory['hosts'][worker]
    result = dict(account=account, region=inventory['region'], instanceId=host['instance_id'])
    if 'provider' in inventory:
        require(account == inventory['account'], 'wrong VM owner')
        result.update(provider=inventory['provider'], resource=host['resource'], zone=host['az'],
                      ip=host['ip'], root_volume=host['root_volume'], image=inventory['image'])
        # Fleet summaries carry the verified disk and publisher pins. Retain
        # them alongside the mutable names in the operator's evidence.
        if 'cache' in inventory:
            result.update(disk_id=host['disk_id'], cache_writer=inventory['cache']['writer'])
            if inventory['provider'] == 'gcp':
                result['source_image_id'] = host['source_image_id']
    return result


def check_admission(binding):
    # The operator owns the authenticated VM ID <-> invocation binding.
    # Never look up a replacement by hostname or by a mutable tag.
    require('provider' not in binding or binding['provider'] in ('azure', 'gcp'), 'invalid provider')
    account, region, instance = IDENTITY[binding.get('provider', 'ec2')]
    for key, pattern in (("account", account), ("region", region), ("instanceId", instance),
                         ("claimant", r"[1-9][0-9]*"), ("invocation", r"[a-f0-9]{32}")):
        require(re.fullmatch(pattern, binding[key]), f"invalid {key}")
    before = binding["admission"]
    old = member(before, binding["claimant"])
    for key in ("pool", "history", "wireHistory", "scope"):
        require(isinstance(before[key], str) and before[key], f"missing {key}")
    check_route(old, binding["invocation"])
    exclusive(before, old, binding['invocation'])
    require(old["live"] == binding["invocation"] and old["routeReachable"] is True and old["action"] == "keepServing"
            and old["held"] is False, "missing positive idle admission observation")
    return old


def check_route(m, actor):
    require(isinstance(m["host"], str) and m["host"] and type(m["port"]) is int and 0 < m["port"] <= 65535
            and type(m["directoryRevision"]) is int and m["directoryRevision"] > 0, "invalid worker route")
    require(m["directoryMatches"] is True and m["admitted"] == m["directoryWorker"] == actor,
            "admission or directory identity mismatch")


def check_binding(binding, current):
    require('provider' not in binding, 'EC2 evidence only; require independent proof of permanent loss')
    check_lost_route(binding, current)


def check_lost_route(binding, current):
    # A charged, unreachable actor is necessary but never proves deletion.
    old = check_admission(binding)
    now = member(current, binding["claimant"])
    for key in ("pool", "history", "wireHistory", "scope"):
        require(binding["admission"][key] == current[key], f"changed {key}")
    check_route(now, binding["invocation"])
    exclusive(current, now, binding['invocation'])
    require(sorted(m['claimant'] for m in binding['admission']['members']) ==
            sorted(m['claimant'] for m in current['members']), 'changed claimant roster')
    require(all(old[k] == now[k] for k in ("host", "port", "directoryRevision")), "route or revision changed")
    require(now["held"] is True and now["action"] == "keepHeld", "no held assignment")
    require(now["live"] is None and now["routeReachable"] is False, "route still live or reused")
    return now


def checked_route(inventory, worker, model, report):
    """Check configuration only. This is not an admission or proof of identity."""
    host = inventory['hosts'][worker]
    require(host['role'] == 'worker', 'not a worker')
    route = inventory['endpoints']['workers'][host['slot']]
    require(route['host'] == worker and route['port'] == model['port'], 'wrong worker endpoint')
    require(all(model[key] == report[key] for key in ('pool', 'history', 'wireHistory', 'scope')),
            'wrong installed fleet')
    require(sorted(m['claimant'] for m in report['members']) == sorted(model['claimants']),
            'wrong inspected roster')
    target = member(report, model['claimant'])
    require(target['host'] == worker and target['port'] == model['port'], 'wrong inspected route')
    require(target['drainRequested'] is False and target['directoryDraining'] is False,
            'worker is draining')
    return target


def pending_first(inventory, worker, model, invocation, report):
    """Only an idle, never advertised fleet, before any dispatch is enabled."""
    target = checked_route(inventory, worker, model, report)
    exclusive(report, target, invocation)
    for m in report['members']:
        require(type(m['directoryRevision']) is int and m['directoryRevision'] == 0 and
                m['directoryWorker'] is None and m['directoryMatches'] is False and
                m['held'] is m['drainRequested'] is m['directoryDraining'] is False and
                m['expectedWorker'] is None, 'not an initial closed-directory fleet')
        require(type(m['generation']) is int and m['generation'] == 0, 'worker has prior grants')
        if m['admitted'] is None:
            require(m['action'] == 'waitClosed' and m['live'] is None, 'not a closed gate')
        else:
            require(m['live'] == m['admitted'] and m['routeReachable'] is True and m['action'] == 'advertise',
                    'initial gate bound to a different or unavailable worker')
    require(target['routeReachable'] is True, 'worker route unavailable')
    require(target['admitted'] in (None, invocation), 'initial gate bound to a different worker')
    return target['admitted'] is None


def capture(inventory, worker, model, account, invocation, report):
    """Join a pinned SSH invocation with its *installed*, positively live route."""
    checked_route(inventory, worker, model, report)
    binding = dict(machine(inventory, worker, account), claimant=model['claimant'],
                   invocation=invocation, admission=report)
    check_admission(binding)
    return binding
