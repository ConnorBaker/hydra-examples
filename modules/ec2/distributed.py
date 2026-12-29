"""Operator for distinct grouped VM installations. No implicit admission on boot."""
from contextlib import contextmanager
import errno
import json
import os
import re
import secrets
import shlex
import socket
import subprocess
import sys
import time

import cloud_vm
import coordination
from host_identity import member, checked_route, check_lost_route, machine, capacity_demand
from static_operator import (LEDGERS, Operator, Transport, canonical, check_worker, decode, digest, empty_progress,
                             expected_account, fingerprint, locked, matches, occupied, one_shot, password, private,
                             publish, read, require, require_native_vm)


class Fleet(Transport):
    """Keep SSH identity, PostgreSQL hostname verification and role checks together."""
    def __init__(self, inventory, state):
        direct = 'provider' in inventory
        if direct:
            cloud_vm.validate(inventory)
        super().__init__(inventory, state, False, direct=direct)
        self.owner = expected_account(password(state / 'expected-account'), inventory)
        databases = inventory['databases']
        if databases:
            db = Transport(dict(inventory, hosts=databases), state / 'database', False, direct=direct)
            require(not ({row[2] for row in self.pins} & {row[2] for row in db.pins}), 'reused SSH host key')
            self.db = db
        self.managed = inventory['profile'] == ('managed' if direct else 'managed-ec2')
        self.operator = Operator(self, state)
        self.control = self.operator.primary
        self.controls = self.operator.controls
        self.port = '15432'

    def select(self):
        # An offline transport removes only a controller candidate. Never
        # interpret a failed identity or policy check as a reason to skip it.
        self.controls = [host for host in self.operator.controls if self.connected(host)]
        require(self.controls, 'no connected controller')
        self.control = self.controls[0]

    @contextmanager
    def coordinate(self, *, initial=False):
        require(self.managed, 'power scaling is for managed-ec2 only')
        self.select()
        require(not initial or self.controls == self.operator.controls, 'initial tracking requires all controllers')
        with coordination.elected(self) as journal:
            self.tracking = journal if initial else None
            try:
                yield journal
            finally:
                self.tracking = None

    def database_env(self):
        # A separate, long-lived foreground forward. Never change PGHOST to
        # localhost: libpq must verify the actual database certificate name.
        return super().database_env() | dict(PGHOSTADDR='127.0.0.1', PGPORT=self.port)

    def forward(self, name):
        require(name in self.operator.controls, 'not a controller')
        require_native_vm(self, name)
        dest = self.database_env()['PGHOST'] if self.managed else '127.0.0.1'
        args = self.ssh.postgres_forward(self.targets[name], dest, self.port)
        subprocess.run(args, cwd=self.state, check=True)

    def provider(self, action, target):
        # Do not issue a second provider write on an ambiguous transport result.
        result = subprocess.check_output(
            ['aws', '--region', self.inventory['region'], 'ec2', action, '--instance-ids', target,
             '--output', 'json', '--no-cli-pager', '--no-paginate'], text=True, timeout=45,
            env=dict(os.environ, AWS_MAX_ATTEMPTS='1', AWS_RETRY_MODE='standard', AWS_IGNORE_CONFIGURED_ENDPOINT_URLS='true'))
        return decode(result)

    def connected(self, name):
        # Running does not prove that SSH (or the SSM agent) is ready.
        target = self.targets[name]
        if 'provider' in self.inventory:
            if self.instance(name) != 'running':
                return False
            # Only explicit transport unavailability may skip a candidate.
            # An open port is not readiness; a failed SSH pin must be fatal.
            try:
                with socket.create_connection((target, 22), timeout=5):
                    pass
            except OSError as exc:
                if isinstance(exc, TimeoutError) or exc.errno in (errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH):
                    return False
                raise
            self.run(name, 'true')
            return True
        result = decode(subprocess.check_output(
            ['aws', '--region', self.inventory['region'], 'ssm', 'get-connection-status', '--target', target,
             '--output', 'json', '--no-cli-pager'], text=True, timeout=30,
            env=dict(os.environ, AWS_IGNORE_CONFIGURED_ENDPOINT_URLS='true')))
        require(result['Target'] == target and result['Status'] in ('connected', 'notconnected'),
                'invalid SSM readiness observation')
        return result['Status'] == 'connected'

    def instance(self, name):
        self.check_session()
        node = (self.inventory['hosts'] | self.inventory['databases'])[name]
        if 'provider' in self.inventory:
            tx = self.db if name in self.inventory['databases'] else self
            require(node['ip'] == tx.targets[name] and self.inventory['account'] == self.owner, 'changed VM binding')
            return cloud_vm.instance(self.inventory, node)
        value = self.provider('describe-instances', node['instance_id'])
        require(not value.get('NextToken'), 'incomplete instance observation')
        [reservation] = value['Reservations']
        [host] = reservation['Instances']
        [disk] = [d['Ebs'] for d in host['BlockDeviceMappings'] if d['DeviceName'] == host['RootDeviceName']]
        require(reservation['OwnerId'] == self.owner and host['InstanceId'] == node['instance_id']
                and host['PrivateIpAddress'] == node['ip'] and host['Placement']['AvailabilityZone'] == node['az']
                and host['ImageId'] == self.inventory['ami'] and host['RootDeviceType'] == 'ebs'
                and disk['VolumeId'] == node['root_volume'] and disk['Status'] == 'attached'
                and host['MetadataOptions']['HttpTokens'] == 'required', 'unexpected EC2 host: ' + name)
        return host['State']['Name']

    def describe(self, name):
        # Check every target before the batch sends credentials or activates.
        require_native_vm(self, name)
        super().describe(name)

    def check_initial_hosts(self):
        # Database bootstrap/grants write through an existing operator tunnel.
        # Recheck the original machines before the first administrative effect.
        for name in self.inventory['hosts'] | self.inventory['databases']:
            require_native_vm(self, name)

    def bootstrap(self):
        from observer import create_login
        self.check_initial_hosts()
        super().bootstrap()
        create_login(self)

    def shrink_wait(self, selected):
        # Independent observer reads may DEFER a drain, never authorize one.
        balances = self.observe('balances')
        require(isinstance(balances, dict) and balances.keys() == set(LEDGERS), 'incomplete ledger balances')
        for db in ('ledger_a', 'ledger_b', 'managed'):
            row = balances[db]
            require(isinstance(row, dict) and set(row) == {'held', 'unfinished', 'unpaired'} and row['unpaired'] == 0
                    and all(type(n) is int and n >= 0 for n in row.values()), 'invalid or unpaired grants: ' + db)
            if row['held'] or row['unfinished']:
                return 'in-flight-' + db
        # One source fact per accepted demo trigger. Compare with the earlier
        # demand cut: a new registration can only defer this drain.
        progress = self.observe('progress')
        sources = [progress['source_a'], progress['source_b']]
        require(all(isinstance(rows, list) and all(map(digest, rows)) and len(set(rows)) == len(rows)
                    for rows in sources), 'invalid source progress')
        if sum(map(len, sources)) > selected:
            return 'unselected-registration'

    def checked(self):
        payload = self.operator.verify_hosts([self.control], renderer=self.control)
        expected = self.operator.plan(self.control, 'files', payload)['host-group.json']
        require(expected['allowReopen'] is False and expected['allowDrain'] is True and
                all(m['drainRequested'] is False and 'expectedWorker' not in m for m in expected['members']),
                'unexpected controller policy')
        guard = f'test "$(cat /etc/hydra-fleet/gate-interlock)" = {coordination.GATE}:inspect-v1'
        self.operator.check_controllers(self.control, self.controls, expected, guard=guard if self.managed else None,
                                        mismatch='controller policy differs')
        return expected

    def boot_id(self, name):
        boot = self.run(name, 'cat /proc/sys/kernel/random/boot_id')
        require(re.fullmatch('[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', boot), 'bad worker boot id')
        return boot

    def listener(self, name, *, before_start=None, recovering=False):
        # Starting a listener is not opening a launch gate. In particular,
        # a changed systemd InvocationID is NEVER automatically registered.
        require(self.instance(name) == 'running', 'worker is not running')
        _, model, _ = self.operator.worker_context(name, self.control)
        report = self.operator.inspect(self.control)
        worker = checked_route(self.inventory, name, model, report)
        require(worker['held'] is False and worker['admitted'] is None and worker['action'] == 'waitClosed',
                'worker gate not closed and idle')
        if not recovering:
            if before_start:
                before_start()
            self.run(name, 'systemctl start hydra-worker')
        self.run(name, "timeout 45 bash -c 'until (exec 3<>/dev/tcp/127.0.0.1/20070) 2>/dev/null; "
                       "do systemctl is-active --quiet hydra-worker || exit 1; sleep 1; done'")
        actor = self.operator.actor(name)
        require(re.fullmatch('[a-f0-9]{32}', actor) and actor != worker['directoryWorker'], 'stale invocation')
        check_worker(self, name, model, 'wrong running worker')
        return actor

    def start(self):
        # First start BEFORE activate. No manual stop of active schedulers or
        # gateways. The existing registration guards require virgin progress.
        self.operator.preflight()
        policy = self.checked()
        for name in self.operator.controls:
            self.run(name, 'test ! -e /var/lib/hydra-fleet-install/armed')
        workers = [m['host'] for m in policy['members']]
        actors = {}
        for name in workers:
            m = next(m for m in policy['members'] if m['host'] == name)
            intent = self.state / f"register-{m['claimant']}.json"
            if intent.exists():
                require(self.instance(name) == 'running', 'previous worker unavailable')
                actors[name] = decode(read(intent))['invocation']
            else:
                actors[name] = self.listener(name)
        require(len(set(actors.values())) == len(actors), 'duplicate worker identity')
        for name, actor in actors.items():
            self.operator.register_initial(name, self.control, actor)
        return actors

    def check_loss(self, binding, evidence):
        # Preserve the controller's read-only policy checks. Never contact a
        # replacement at the lost address, or change admission or capacity.
        require('provider' in self.inventory, 'expected an Azure or GCE fleet')
        self.select()
        policy = self.checked()
        now = check_lost_route(binding, self.operator.inspect(self.control))
        name = now['host']
        [slot] = [m for m in policy['members'] if m['host'] == name]
        require(all(policy[k] == binding['admission'][k] for k in ('pool', 'history', 'wireHistory', 'scope'))
                and slot['claimant'] == binding['claimant'] and slot['port'] == now['port']
                and self.inventory['hosts'][name]['role'] == 'worker', 'changed worker policy')
        pins = machine(self.inventory, name, self.owner)
        require(all(binding[k] == v for k, v in pins.items()), 'changed worker or disk binding')
        return dict(provider=pins['provider'], instanceId=pins['instanceId'], claimant=binding['claimant'],
                    invocation=binding['invocation'], deletionRecord=cloud_vm.deleted(pins, evidence))

    def admissions(self, policy=None):
        policy = self.checked() if policy is None else policy
        wire = policy['wireHistory']
        require(digest(wire), 'invalid executor history')
        account = expected_account(read(self.state / 'expected-account'), self.inventory)
        require(account == self.owner, 'changed VM owner')
        names = [m['host'] for m in policy['members']]
        require(names and len(set(names)) == len(names) and
                all(self.inventory['hosts'][n]['role'] == 'worker' for n in names), 'invalid worker roster')
        for name in names:
            # describe already verifies native VM, disk and NIC before SSH.
            if 'provider' not in self.inventory:
                require(self.instance(name) == 'running', 'worker not running')
            self.describe(name)
        op = self.operator
        payload = op.verify_hosts([self.control], renderer=self.control)
        files = op.projections(names, payload, renderer=self.control)
        models = {name: files[name]['worker.json'] for name in names}
        for name, model in models.items():
            check_worker(self, name, model, 'running worker configuration differs from projection')
        result = op.capture_admissions(models, self.control, account)
        require(all(proof['admission']['wireHistory'] == wire for proof in result.values()), 'foreign admission')
        op.apply('checkpoint', renderer=self.control)
        return dict(wireHistory=wire, admissions=result)


class Capacity:
    """One elected step. Persist an exclusive intent before each external effect."""
    def __init__(self, io, journal):
        require(io.managed, 'power scaling is for managed-ec2 only')
        self.io = io
        self.journal = journal
        self.policy = io.checked()
        self.workers = {m['host']: m for m in self.policy['members']}
        self.floor = io.inventory['warm_workers']
        require(type(self.floor) is int and 0 <= self.floor <= len(self.workers), 'invalid worker floor')
        self.binding = fingerprint([io.inventory, io.owner, io.pins, self.policy])

    def save(self, change=None, *, initial=False):
        self.change = change
        self.journal.save(dict(binding=self.binding, slots=self.slots, change=change), initial=initial)

    def initialize(self):
        require(not self.journal.path.exists(), 'already tracking worker capacity')
        result = self.io.admissions(self.policy)
        self.slots = {}
        for name, m in self.workers.items():
            proof = result['admissions'][name]
            actor = proof['invocation']
            row = member(proof['admission'], m['claimant'])
            intent = decode(read(self.io.state / ('register-' + m['claimant'] + '.json')))
            require(intent['invocation'] == actor and intent['worker'] == name and row['directoryRevision'] == 1,
                    'missing original first admission')
            self.slots[name] = dict(actor=actor, revision=1, running=True)
        self.change = None
        self.snapshot()
        require(not self.unreachable, 'initial tracking requires all workers')
        # Drain the initial advertisement timer before switching it to
        # inspection-only. Subsequent registrations advertise in one pass.
        self.journal.prove(force=True)
        self.journal.interlock()
        self.save(initial=True)
        return result

    def snapshot(self):
        return self.sample(self.observe)[1]

    def sample(self, validate):
        # Gates are observed separately from the single demand/directory cut.
        # Retry only charge disagreement, never malformed evidence or a write.
        for _ in range(3):
            report = self.io.operator.inspect(self.io.control)
            try:
                view = capacity_demand(report)
            except ValueError as exc:
                raise SystemExit(str(exc)) from None
            result = validate(report, view['routes'])
            if sum(row['held'] for row in report['members']) == view['charged']:
                return result, view
        raise SystemExit('inconsistent charge observation; inspect again')

    def observe(self, report, routes):
        require(all(report.get(k) == self.policy[k] for k in ('pool', 'history', 'wireHistory', 'scope'))
                and report.get('workerActivationBarrier', False) is self.policy.get('workerActivationBarrier', False),
                'foreign worker group')
        require(len(self.policy['members']) == len(self.workers) == len(report['members']) == len(routes) and
                len(set(s['actor'] for s in self.slots.values())) == len(self.slots), 'ambiguous worker roster')
        self.members = {}
        self.unreachable = []
        expected = []
        for name, m in self.workers.items():
            claimant = m['claimant']
            slot = self.slots[name]
            require(type(slot['running']) is bool and type(slot['revision']) is int and slot['revision'] > 0
                    and re.fullmatch('[a-f0-9]{32}', slot['actor']), 'invalid worker checkpoint')
            row = member(report, claimant)
            self.members[name] = row
            require(row['host'] == row['directoryHost'] == name and type(row['port']) is type(row['directoryPort']) is int
                    and row['port'] == row['directoryPort'] == m['port'] and row['drainRequested'] is False
                    and type(row['generation']) is int and row['generation'] >= 0 and type(row['routeReachable']) is bool
                    and row['directoryDraining'] is False and row['expectedWorker'] is None
                    and type(row['held']) is bool and type(row['directoryRevision']) is int, 'changed worker route')
            actor, rev, opened = slot['actor'], slot['revision'], slot['running']
            if self.change and self.change['worker'] == name:
                if self.change['phase'] == 'admitting' and row['admitted'] == self.change['actor']:
                    actor, rev, opened = self.change['actor'], rev + 1, True
                elif self.change['phase'] in ('closing', 'halting') and row['admitted'] is None:
                    opened = False
            require(row['directoryRevision'] == rev and row['directoryWorker'] == actor, 'changed directory: ' + name)
            expected.append([claimant, str(rev), actor, name, m['port'], False])
            if opened:
                # Exactly the pinned unavailable probe: both RouteChecks
                # failed, but admission, route, directory, version and
                # charge accounting are intact. Not a death certificate.
                # Quarantine from capacity counting only. Never finish a
                # pending change on that slot without the original checks.
                if (row['routeReachable'] is False and row['live'] is None and
                        row['directoryMatches'] is True and row['admitted'] == actor and
                        row['action'] == 'keepHeld' and not (self.change and self.change['worker'] == name)):
                    self.unreachable.append(name)
                    continue
                require(row['admitted'] == row['live'] == actor and row['directoryMatches'] is True and
                        row['routeReachable'] is True and row['action'] == ('keepHeld' if row['held'] else 'keepServing'),
                        'unconfirmed active worker: ' + name)
            else:
                require(row['held'] is False and row['admitted'] is None and row['action'] == 'waitClosed' and
                        row['directoryMatches'] is False and (row['live'] is None or
                        (row['routeReachable'] and row['live'] == actor)), 'gate not closed: ' + name)
        # All projected rows must match, including closed slots. This six-field
        # projection is NOT a role-qualified journal identity.
        require(sorted(map(canonical, routes)) == sorted(map(canonical, expected)), 'changed directory')

    def power(self, name, action):
        # Any exception after save leaves an intent that can only be observed.
        stop = action == 'stop'
        before, transition, key = (('running', 'stopping', 'StoppingInstances') if stop else
                                    ('stopped', 'starting', 'StartingInstances'))
        require(self.io.instance(name) == before, 'unexpected provider state')
        target = self.io.targets[name]
        self.save(dict(worker=name, phase=transition))
        if 'provider' in self.io.inventory:
            cloud_vm.power(self.io.inventory, self.io.inventory['hosts'][name], action)
            return self.change
        [reply] = self.io.provider(action + '-instances', target)[key]
        require(reply['InstanceId'] == target and reply['PreviousState']['Name'] == before and
                reply['CurrentState']['Name'] == ('stopping' if stop else 'pending'),
                'uncertain EC2 power response; observe only')
        return self.change

    def close(self, name):
        slot = self.slots[name]
        actor = slot['actor']
        require(self.io.instance(name) == 'running' and self.io.operator.actor(name) == actor,
                'worker changed before drain')
        self.journal.interlock()
        self.save(dict(worker=name, phase='closing'))
        cfg = dict(self.policy, members=[dict(m, drainRequested=True, expectedWorker=actor)
                                        if m['host'] == name else m for m in self.policy['members']])
        result = one_shot(self.io, cfg, 'reconcile-managed-host-group "$cfg" --once')
        require(result['status'] == 'reconciled' and result['elected'] is True and
                all(result[k] == cfg[k] for k in ('pool', 'history', 'wireHistory', 'scope')), 'drain not elected')
        [row] = [m for m in result['members'] if m['claimant'] == self.workers[name]['claimant']]
        require(row['action'] == 'closeIdle' and row['closed'] is True and row['held'] is False
                and row['admitted'] is None, 'unable to confirm idle close')
        self.snapshot()
        return self.finish_close(name)

    def finish_close(self, name):
        row = self.members[name]
        require(row['admitted'] is None and row['held'] is False and row['routeReachable'] is True and
                row['live'] == self.slots[name]['actor'] == self.io.operator.actor(name), 'cannot confirm idle drain')
        # No timer can reopen this gate. Persist before SSH so that a new
        # coordinator never repeats a stop after an uncertain response.
        actor = self.slots[name]['actor']
        require_native_vm(self.io, name)
        self.save(dict(worker=name, phase='halting'))
        self.io.run(name, f'test "$(systemctl show -p InvocationID --value hydra-worker)" = {actor} && '
                    'systemctl stop hydra-worker && test "$(systemctl is-active hydra-worker)" = inactive')
        return self.halted(name)

    def halted(self, name):
        row = self.members[name]
        require(row['admitted'] is None and row['held'] is False, 'unconfirmed closed worker')
        self.io.run(name, 'test "$(systemctl is-active hydra-worker)" = inactive')
        self.slots[name].update(running=False, stopped_boot=self.io.boot_id(name))
        return self.power(name, 'stop')

    def resume(self, name, *, recovering=False):
        slot = self.slots[name]
        # Providers can still report a state from the PREVIOUS power cycle.
        # A delayed stop must never be allowed to hit a reopened gate
        # on the same boot, even if the systemd invocation has changed.
        boot = self.io.boot_id(name)
        require(boot != slot['stopped_boot'], 'no new boot since stop intent')
        def before_start():
            self.save(dict(worker=name, phase='listening', boot=boot))
        if recovering:
            require(self.change['boot'] == boot, 'boot changed during listener startup')
        actor = self.io.listener(name, before_start=before_start, recovering=recovering)
        require(self.io.boot_id(name) == boot, 'boot changed before admission')
        require(actor not in {s['actor'] for s in self.slots.values()}, 'replayed invocation')
        who = self.workers[name]['claimant']
        require(re.fullmatch('[1-9][0-9]*', who), 'bad claimant')
        self.journal.interlock()
        require_native_vm(self.io, name)
        self.save(dict(worker=name, phase='admitting', actor=actor, boot=boot))
        cfg = dict(self.policy, allowReopen=True, members=[dict(m, expectedWorker=actor) if m['host'] == name else m
                                                         for m in self.policy['members']])
        reply = one_shot(self.io, cfg, f'register-managed-host-group "$cfg" {who} {actor} --once')
        require(reply['status'] == 'registered' and reply['elected'] is True and reply['reopened'] is True
                and reply['directoryUpdated'] is True and reply['directoryMatches'] is True
                and reply['history'] == cfg['history'] and reply['pool'] == cfg['pool']
                and reply['claimant'] == who and reply['admitted'] == reply['directoryWorker'] == actor
                and type(reply['directoryRevision']) is int and reply['directoryRevision'] == slot['revision'] + 1,
                'uncertain worker registration')
        self.snapshot()
        return self.finish_resume(name)

    def finish_resume(self, name):
        actor = self.change['actor']
        require(self.members[name]['admitted'] == actor == self.io.operator.actor(name) and
                self.change['boot'] == self.io.boot_id(name), 'registration unconfirmed')
        self.io.operator.apply('checkpoint', renderer=self.io.control)
        self.slots[name] = dict(actor=actor, revision=self.slots[name]['revision'] + 1, running=True)
        self.save()
        return dict(worker=name, phase='admitted', invocation=actor)

    def step(self, *, preview=False):
        state = self.journal.load()
        self.slots, self.change = state['slots'], state['change']
        require(state['binding'] == self.binding and self.slots.keys() == self.workers.keys(), 'foreign capacity state')
        view = self.snapshot()
        inactive = [name for name in self.workers if not self.slots[name]['running']]
        available = len(self.workers) - len(self.unreachable)
        count = available - len(inactive)
        # An outstanding hold may warrant prewarming an independent slot,
        # but it remains fully charged to its original worker. Never use an
        # unreachable worker as a candidate for a stop, start or redelivery.
        desired = min(available, max(self.floor, view['pending'], view['charged']))
        decision = dict(active=count, desired=desired, pending=view['pending'], charged=view['charged'], change=self.change)
        if self.unreachable:
            decision.update(unreachable=self.unreachable)
        if preview:
            return decision
        if self.change:
            name, phase = self.change['worker'], self.change['phase']
            power = self.io.instance(name)
            if phase == 'closing' and power == 'running':
                return self.finish_close(name)
            if phase == 'halting' and power == 'running':
                return self.halted(name)
            if phase == 'stopping' and power == 'stopped':
                self.save()
                return dict(worker=name, phase='stopped')
            if phase in ('starting', 'listening') and power == 'running':
                if not self.io.connected(name):
                    transport = 'ssh' if 'provider' in self.io.inventory else 'ssm'
                    return decision | dict(observed=power, waiting=transport)
                return self.resume(name, recovering=phase == 'listening')
            if phase == 'admitting' and power == 'running':
                return self.finish_resume(name)
            return decision | dict(observed=power)
        if desired > count:
            return self.power(inactive[0], 'start')
        if self.unreachable:
            return decision | dict(waiting='worker-route')
        # Deliberately shrink only after *all* work has finished. No inference
        # of death from route, SSM, queue, or missing publication evidence.
        if desired < count and not (view['pending'] or view['charged']):
            waiting = self.io.shrink_wait(view['selected'])
            if waiting:
                return decision | dict(waiting=waiting)
            self.io.operator.require_released()
            self.io.operator.apply('checkpoint', renderer=self.io.control)
            self.io.operator.require_delivery()
            return self.close(next(name for name in reversed(self.workers) if name not in inactive))
        return decision


def canary(io):
    """Submit one pair before opening traffic. Resume the exact pair after interruption."""
    from runner import CURL_STATUS, DemoRun, canary_triggers, curl_reply, store_name
    wire = io.checked()['wireHistory']
    require(digest(wire), 'invalid installation')
    intent = io.state / 'canary.json'
    receipt = io.state / 'canary-complete.json'
    witnesses = {lane: io.state / f'canary-{lane}.json' for lane in 'ab'}
    handles = {lane: decode(read(path)) for lane, path in witnesses.items() if occupied(path)}
    complete = None
    if occupied(receipt):
        complete = decode(read(receipt))
        require(isinstance(complete, dict), 'invalid canary result')
    fresh = not occupied(intent)
    require(not fresh or (not handles and complete is None), 'missing canary intent; restore the latest backup')
    if fresh:
        progress = io.observe('progress')
        require(isinstance(progress, dict) and isinstance(progress.get('directory'), dict)
                and progress == empty_progress() | {'directory': progress['directory']},
                'not a fresh fleet; restore the original canary')
        require(io.admissions()['wireHistory'] == wire, 'wrong admission history')
        publish(intent, dict(wireHistory=wire, nonce=secrets.token_hex(10)))
    data = decode(read(intent))
    triggers = canary_triggers(data, handles, complete)
    require(data['wireHistory'] == wire, 'foreign canary')

    accepted = set(handles)
    if not fresh and len(handles) < 2:
        # Only source A, witness A, source B, witness B (in that order).
        # Once both witnesses exist, unrelated traffic need not be absent.
        progress = io.observe('progress')
        error = 'inconsistent canary progress'
        require(isinstance(progress, dict) and progress.keys() == empty_progress().keys()
                and isinstance(progress['directory'], dict), error)
        for lane in 'ab':
            source = progress['source_' + lane]
            require(isinstance(source, list) and len(source) <= 1 and all(map(digest, source)), error)
            if source:
                require(lane == 'a' or 'a' in handles, error)
                accepted.add(lane)
            else:
                require(lane not in handles and progress['ledger_' + lane] == [], error)
        # Either journal, including a successor, and managed work can serve
        # either lane. Directory advertisements need no source registration.
        journal = progress['journal_a'] or progress['journal_b']
        require(not progress['managed'] or journal, error)
        require(not journal or any(progress['ledger_' + k] for k in accepted), error)

    def request(path, payload):
        cmd = f"curl -q --noproxy '*' -fsS --max-time 12 {CURL_STATUS} "
        if payload is not None:
            cmd += '--json @- '
        # io.run requires successful transport even after the body arrived.
        reply = io.run(controller, cmd + shlex.quote('http://127.0.0.1:8082' + path), payload)
        return curl_reply(path, reply)

    controller = io.control

    def check_controllers(run):
        nonlocal controller
        # DemoRun already checked the primary. Never make a peer create a
        # registration in the course of testing exact replay.
        for controller in io.operator.controls:
            if controller != io.control:
                run.check_lookup()
            if complete is not None:
                require(run.wait(0) == complete['runs'][run.lane]['path'], 'changed canary result')
        controller = io.control

    # A lost acknowledgement can leave a source registration without its
    # local witness. Confirm it by exact lookup, never by replaying a guess.
    runs = {}
    for lane, trigger in triggers.items():
        if lane not in accepted:
            continue
        run = DemoRun(request, lane, trigger, force=True, lookup_only=True)
        if lane in handles:
            require((run.epoch, run.run_id) == (handles[lane]['epoch'], handles[lane]['runId']),
                    'changed canary identity')
        check_controllers(run)
        runs[lane] = run

    # No submissions or witness writes until the entire retained pair agrees.
    for lane, trigger in triggers.items():
        if lane in runs:
            runs[lane].replay()
        else:
            runs[lane] = DemoRun(request, lane, trigger, force=True)
            check_controllers(runs[lane])
        if lane not in handles:
            run = runs[lane]
            handles[lane] = dict(run.payload, epoch=run.epoch, runId=run.run_id)
            publish(witnesses[lane], handles[lane])
        require(matches(decode(read(witnesses[lane])), handles[lane]), 'changed canary identity')
    results = {}
    for lane in 'ab':
        controller = io.control
        run = runs[lane]
        output = run.wait(300)
        require(store_name(output) == 'hydra-fleet-' + lane, 'unexpected canary output')
        for controller in io.operator.controls:
            run.replay()
            require(run.wait(30) == output, 'controller result disagreement')
        results[lane] = dict(handles[lane], path=output)
    result = dict(wireHistory=wire, runs=results)
    require(complete is None or matches(complete, result), 'changed canary result')
    io.operator.apply('checkpoint', renderer=io.control)
    io.operator.apply('verify-settled', renderer=io.control)
    if complete is None:
        publish(receipt, result)
    require(matches(decode(read(receipt)), result), 'changed canary result')
    return result


def capacity_round(io, action, *, destination=None):
    with io.coordinate(initial=action == 'track') as journal:
        if journal is None:
            require(action in ('scale', 'watch'), 'capacity writer busy')
            return dict(phase='standby')
        capacity = Capacity(io, journal)
        if action == 'track':
            return capacity.initialize()
        if action in ('audit', 'replica'):
            status = capacity.step(preview=True)
            require(action == 'audit' or (status['change'] is None and not capacity.unreachable),
                    'wait for healthy worker routes and confirmed transitions before seeding a replica')
            for verb in ('checkpoint', 'verify-settled'):
                io.operator.apply(verb, renderer=io.control)
            # Store the new progress floor with the same slots and intent.
            # A failover must not restore a weaker lower bound.
            capacity.save(capacity.change)
            if action == 'replica':
                coordination.seed(io.state, destination, io.inventory)
            return dict(controller=io.control, settled=True)
        return capacity.step(preview=action == 'capacity')


def watch(io):
    # Independent supervisors elect afresh each pass. Exceptions end the
    # local loop. Another process can observe, never replay, its intent.
    while True:
        result = capacity_round(io, 'watch')
        print(json.dumps(result, sort_keys=True), flush=True)
        time.sleep(15)


def main():
    from cli import parse_operator
    args = parse_operator()
    os.umask(0o077)
    private(args.state, directory=True)
    state = args.state.resolve()
    inventory = decode(sys.stdin.read())
    if args.action == 'forward':
        return Fleet(inventory, state).forward(args.controller)
    with locked(state):
        if args.transport == 'fixture':
            # Disposable guests have a direct TLS route and no cloud identities.
            io = Transport(inventory, state, True)
            return Operator(io, state).apply(args.action, renderer=getattr(args, 'controller', None))
        if args.action == 'credentials':
            from ec2_boot import credentials
            if 'provider' in inventory:
                cloud_vm.validate(inventory)
            return credentials(inventory, state)
        io = Fleet(inventory, state)
        if args.action == 'watch':
            return watch(io)
        if args.action == 'grants':
            from observer import install
            io.check_initial_hosts()
            return install(io)
        if args.action == 'install':
            from ec2_boot import install
            return install(io, args.host)
        if args.action == 'first-start':
            result = io.start()
        elif args.action == 'check-loss':
            result = io.check_loss(decode(read(args.binding)), decode(read(args.evidence)))
        elif args.action == 'admissions':
            result = io.admissions()
        elif args.action == 'canary':
            result = canary(io)
        elif args.action == 'replica':
            result = capacity_round(io, args.action, destination=args.destination)
        elif args.action in ('track', 'capacity', 'audit', 'scale'):
            result = capacity_round(io, args.action)
        else:
            result = io.operator.apply(args.action)
        if result is not None:
            print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, AssertionError, subprocess.SubprocessError) as exc:
        raise SystemExit(f'fleet operator failed ({type(exc).__name__}); inspect checkpoints before retry') from None
