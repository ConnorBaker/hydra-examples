"""Operator for distinct grouped EC2 installations. No implicit admission on boot."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import time

import coordination
from host_identity import member, checked_route
from static_operator import (Operator, Transport, canonical, decode, digest, matches,
                             password, private, publish, read, require)


class Fleet(Transport):
    """Keep SSH identity, PostgreSQL hostname verification and role checks together."""
    def __init__(self, inventory, state):
        super().__init__(inventory, state, False)
        self.owner = password(state / 'expected-account')
        require(re.fullmatch('[0-9]{12}', self.owner), 'invalid expected owner')
        databases = inventory['databases']
        if databases:
            db = Transport(dict(inventory, hosts=databases), state / 'database', False)
            require(not ({row[2] for row in self.pins} & {row[2] for row in db.pins}), 'reused SSH host key')
            self.db = db
        self.managed = inventory['profile'] == 'managed-ec2'
        self.operator = Operator(self, state)
        # Provision once per physical journal, not per jobset or machine.
        # The installer indexes initial writes by journal slot and iterates all
        # values when enabling or restoring already-configured listeners.
        listeners = {}
        for name, host in sorted(inventory['hosts'].items()):
            if host['role'] == 'evaluator':
                lane = host['lane']
                listeners[lane if lane not in listeners else lane + ':' + name] = name
        self.operator.evaluators = listeners
        self.control = self.operator.primary
        self.controls = self.operator.controls
        self.port = '15432'

    def select(self):
        # A negative SSM status removes only a transport candidate. Never
        # interpret a failed identity or policy check as a reason to skip it.
        self.controls = [host for host in self.operator.controls if self.connected(host)]
        require(self.controls, 'no connected controller')
        self.control = self.controls[0]

    @contextmanager
    def coordinate(self, *, initial=False):
        require(self.managed, 'power scaling is for managed-ec2 only')
        self.select()
        require(not initial or self.controls == self.operator.controls, 'initial tracking requires all controllers')
        with coordination.elected(self, ssh_options(self)) as journal:
            yield journal

    def database_env(self):
        # A separate, long-lived foreground forward. Never change PGHOST to
        # localhost: libpq must verify the actual database certificate name.
        return super().database_env() | dict(PGHOSTADDR='127.0.0.1', PGPORT=self.port)

    def forward(self, name):
        require(name in self.operator.controls, 'not a controller')
        dest = self.database_env()['PGHOST'] if self.managed else '127.0.0.1'
        args = ssh_options(self) + ['-N', '-o', 'ExitOnForwardFailure=yes', '-L',
                                    f'127.0.0.1:15432:{dest}:5432', 'root@' + self.targets[name]]
        subprocess.run(['ssh', *args], cwd=self.state, check=True)

    def provider(self, action, target):
        # Do not issue a second provider write on an ambiguous transport result.
        result = subprocess.check_output(
            ['aws', '--region', self.inventory['region'], 'ec2', action, '--instance-ids', target,
             '--output', 'json', '--no-cli-pager', '--no-paginate'], text=True, timeout=45,
            env=dict(os.environ, AWS_MAX_ATTEMPTS='1', AWS_RETRY_MODE='standard', AWS_IGNORE_CONFIGURED_ENDPOINT_URLS='true'))
        return decode(result)

    def connected(self, name):
        # EC2 running is not the same as the SSM agent accepting connections.
        target = self.targets[name]
        result = decode(subprocess.check_output(
            ['aws', '--region', self.inventory['region'], 'ssm', 'get-connection-status', '--target', target,
             '--output', 'json', '--no-cli-pager'], text=True, timeout=30,
            env=dict(os.environ, AWS_IGNORE_CONFIGURED_ENDPOINT_URLS='true')))
        require(result['Target'] == target and result['Status'] in ('connected', 'notconnected'),
                'invalid SSM readiness observation')
        return result['Status'] == 'connected'

    def instance(self, name):
        node = (self.inventory['hosts'] | self.inventory['databases'])[name]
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

    def bootstrap(self):
        from observer import create_login
        super().bootstrap()
        create_login(self)

    def observer_query(self, db, sql):
        inputs = self.state / 'inputs'
        env = dict(self.database_env(), PGPASSWORD=password(inputs / 'observer-password'),
                   PGOPTIONS='-c default_transaction_read_only=on -c statement_timeout=10000')
        return decode(subprocess.check_output(['psql', '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-U', 'hydra_observer',
                      '-d', db, '-c', sql], text=True, env=env, timeout=30))

    def demand(self):
        return self.observer_query('managed', 'SELECT row_to_json(c) FROM fleet_evidence.capacity c')

    def shrink_wait(self):
        # Normal work can be in the gap between trigger registration and a
        # worker reservation. Use cheap negative checks only to DEFER drains;
        # they never authorize a power change or replace the full audits.
        for db in ('ledger_a', 'ledger_b', 'managed'):
            row = self.observer_query(db, 'SELECT row_to_json(b) FROM fleet_evidence.balances b')
            require(set(row) == {'held', 'unfinished', 'unpaired'} and row['unpaired'] == 0 and
                    all(type(n) is int and n >= 0 for n in row.values()), 'invalid or unpaired grants: ' + db)
            if row['held'] or row['unfinished']:
                return 'in-flight-' + db
        # Exactly one source progress digest per accepted demo trigger and
        # one managed binding per selected child on the pinned profiles.
        counts = [self.observer_query('source_' + lane, 'SELECT count(*) FROM fleet_evidence.progress')
                  for lane in 'ab']
        bound = self.observer_query('managed', 'SELECT selected FROM fleet_evidence.capacity')
        require(all(type(n) is int and n >= 0 for n in [*counts, bound]), 'bad selection count')
        if sum(counts) > bound:
            return 'unselected-registration'
        return None

    def checked(self):
        self.describe(self.control)
        saved, live = self.operator.verified(True, renderer=self.control)
        payload = dict(saved=saved, live=live)
        expected = decode(self.run(self.control, 'hydra-fleet-plan files', payload))['host-group.json']
        require(expected['allowReopen'] is False and expected['allowDrain'] is True and
                all(m['drainRequested'] is False and 'expectedWorker' not in m for m in expected['members']),
                'unexpected controller policy')
        for name in self.controls:
            if name != self.control:
                self.describe(name)
            if self.managed:
                self.run(name, 'test "$(cat /etc/hydra-fleet/gate-interlock)" = 71564373:inspect-v1')
            actual = decode(self.run(name, 'cat /run/hydra-fleet/host-group.json'))
            require(matches(actual, expected), 'controller policy differs: ' + name)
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
        require(matches(decode(self.run(name, 'cat /run/hydra-fleet/worker.json')), model), 'wrong running worker')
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

    def admissions(self):
        policy = self.checked()
        wire = policy['wireHistory']
        require(digest(wire), 'invalid executor history')
        result = {}
        for m in policy['members']:
            name = m['host']
            require(self.instance(name) == 'running', 'worker not running')
            proof = self.operator.admission(name, self.control)
            require(proof['admission']['wireHistory'] == wire, 'foreign admission')
            result[name] = proof
        self.operator.apply('checkpoint', renderer=self.control)
        return dict(wireHistory=wire, admissions=result)


def ssh_options(tx):
    return ['-F', '/dev/null', '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'IdentityAgent=none',
            '-o', 'StrictHostKeyChecking=yes', '-o', 'UpdateHostKeys=no', '-o', 'GlobalKnownHostsFile=/dev/null',
            '-o', 'UserKnownHostsFile=known_hosts', '-o', 'ConnectTimeout=20', '-o', 'ServerAliveInterval=30',
            '-i', 'identity', *tx.proxy]


def one_shot(io, cfg, args):
    # No timer is disabled. The caller already holds the same session lock
    # as every managed controller timer, plus the independent owner lock.
    cmd = ('umask 077; cfg=$(mktemp /run/hydra-capacity.XXXXXXXX) || exit 1; '
           "trap 'rm -f -- \"$cfg\"' EXIT; cat > \"$cfg\" && hydra-scheduler-postgres " + args)
    return decode(io.run(io.control, cmd, cfg))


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
        self.binding = hashlib.sha256(canonical([io.inventory, io.owner, io.pins, self.policy]).encode()).hexdigest()

    def save(self, change=None, *, initial=False):
        self.change = change
        self.journal.save(dict(binding=self.binding, slots=self.slots, change=change), initial=initial)

    def initialize(self):
        require(not self.journal.path.exists(), 'already tracking worker capacity')
        result = self.io.admissions()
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
        self.journal.interlock()
        self.save(initial=True)
        return result

    def snapshot(self):
        # A read-only inspection samples holds *before* probing the roster.
        # In particular, the first reservation can land while a cold peer
        # times out. Repeat only the reads, never a gate or provider command.
        for _ in range(3):
            held, view = self.observe()
            if held == view['charged']:
                return view
        raise SystemExit('inconsistent charge observation; inspect again')

    def observe(self):
        report = self.io.operator.inspect(self.io.control)
        require(all(report[k] == self.policy[k] for k in ('pool', 'history', 'wireHistory', 'scope')),
                'foreign worker group')
        view = self.io.demand()
        for key in ('pending', 'charged'):
            require(type(view[key]) is int and view[key] >= 0, 'invalid capacity observation')
        require(len(self.workers) == len(report['members']) == len(view['routes']) and
                len(set(s['actor'] for s in self.slots.values())) == len(self.slots), 'ambiguous worker roster')
        self.members = {}
        self.unreachable = []
        held = 0
        for name, m in self.workers.items():
            claimant = m['claimant']
            slot = self.slots[name]
            require(type(slot['running']) is bool and type(slot['revision']) is int and slot['revision'] > 0
                    and re.fullmatch('[a-f0-9]{32}', slot['actor']), 'invalid worker checkpoint')
            row = member(report, claimant)
            self.members[name] = row
            require(row['host'] == name and row['port'] == m['port'] and row['drainRequested'] is False
                    and row['directoryDraining'] is False and row['expectedWorker'] is None
                    and type(row['held']) is bool and type(row['directoryRevision']) is int, 'changed worker route')
            held += int(row['held'])
            actor, rev, opened = slot['actor'], slot['revision'], slot['running']
            if self.change and self.change['worker'] == name:
                if self.change['phase'] == 'admitting' and row['admitted'] == self.change['actor']:
                    actor, rev, opened = self.change['actor'], rev + 1, True
                elif self.change['phase'] in ('closing', 'halting') and row['admitted'] is None:
                    opened = False
            require(row['directoryRevision'] == rev and row['directoryWorker'] == actor and
                    [claimant, str(rev), actor, name, m['port'], False] in view['routes'], 'changed directory: ' + name)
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
                        row['directoryMatches'] is False, 'gate not closed: ' + name)
        return held, view

    def power(self, name, action):
        # Any exception after save leaves an intent that can only be observed.
        stop = action == 'stop'
        before, transition, key = (('running', 'stopping', 'StoppingInstances') if stop else
                                    ('stopped', 'starting', 'StartingInstances'))
        require(self.io.instance(name) == before, 'unexpected provider state')
        target = self.io.targets[name]
        self.save(dict(worker=name, phase=transition))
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
        # EC2 can still report a state from the PREVIOUS power cycle. A
        # delayed StopInstances must never be allowed to hit a reopened gate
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
                    return decision | dict(observed=power, waiting='ssm')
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
            waiting = self.io.shrink_wait()
            if waiting:
                return decision | dict(waiting=waiting)
            self.io.operator.require_released()
            self.io.operator.apply('checkpoint', renderer=self.io.control)
            self.io.operator.require_delivery()
            return self.close(next(name for name in reversed(self.workers) if name not in inactive))
        return decision


def canary(io):
    """Submit one pair before opening traffic. Resume the exact pair after interruption."""
    from runner import DemoRun
    controls = io.operator.controls
    intent = io.state / 'canary.json'
    wire = io.checked()['wireHistory']
    require(digest(wire), 'invalid installation')
    if not intent.exists():
        require(io.admissions()['wireHistory'] == wire, 'wrong admission history')
        publish(intent, dict(wireHistory=wire, nonce=secrets.token_hex(10)))
    data = decode(read(intent))
    require(data['wireHistory'] == wire and re.fullmatch('[0-9a-f]{20}', data['nonce']), 'foreign canary')

    def request(path, payload):
        cmd = 'curl --noproxy "*" -fsS --max-time 12 '
        if payload is not None:
            cmd += '--json @- '
        return decode(io.run(controller, cmd + shlex.quote('http://127.0.0.1:8082' + path), payload))

    controller = io.control
    runs = {}
    for lane in 'ab':
        trigger = f"v2-{wire}-canary-{lane}-{data['nonce']}"
        # A crash can leave a durable registration without its reply. Asking
        # twice with the same body is safe; the second MUST be a replay.
        path = f'/api/v1/jobsets/demo/{lane}/trigger'
        first = request(path, dict(triggerId=trigger, force=True))
        require(first['durable'] is True and first['accepted'] is True and type(first['replayed']) is bool
                and type(first['runId']) is int, 'unexpected canary receipt')
        run = DemoRun(request, lane, trigger, force=True, expect_replay=True)
        require(run.run_id == first['runId'], 'changed canary receipt')
        witness = io.state / f'canary-{lane}.json'
        handle = dict(triggerId=trigger, force=True, epoch=run.epoch, runId=run.run_id)
        if not witness.exists():
            publish(witness, handle)
        require(matches(decode(read(witness)), handle), 'changed canary identity')
        runs[lane] = (run, handle)
    results = {}
    for lane, (run, handle) in runs.items():
        output = run.wait(300)
        for controller in controls:
            run.replay()
            require(run.wait(30) == output, 'controller result disagreement')
        results[lane] = dict(handle, path=output)
    io.operator.apply('checkpoint', renderer=io.control)
    io.operator.apply('verify-settled', renderer=io.control)
    result = dict(wireHistory=wire, runs=results)
    receipt = io.state / 'canary-complete.json'
    if not receipt.exists():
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('transport', choices=['ec2'])
    parser.add_argument('state', type=Path)
    sub = parser.add_subparsers(required=True, dest='action')
    for name in ('bootstrap', 'prepare', 'resume-prepare', 'configure', 'finalize', 'preflight', 'checkpoint',
                 'verify', 'verify-released', 'verify-settled', 'activate', 'reinstall', 'restore-controllers',
                 'restore-services', 'first-start', 'admissions', 'track', 'capacity', 'audit', 'scale', 'watch', 'canary', 'credentials', 'grants'):
        sub.add_parser(name)
    sub.add_parser('forward').add_argument('controller')
    sub.add_parser('install').add_argument('host')
    sub.add_parser('replica').add_argument('destination', type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    private(args.state, directory=True)
    state = args.state.resolve()
    inventory = decode(sys.stdin.read())
    if args.action == 'forward':
        return Fleet(inventory, state).forward(args.controller)
    fd = os.open(state, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == 'credentials':
            from ec2_boot import credentials
            return credentials(inventory, state)
        io = Fleet(inventory, state)
        if args.action == 'watch':
            return watch(io)
        if args.action == 'grants':
            from observer import install
            return install(io)
        if args.action == 'install':
            from ec2_boot import install
            return install(io, args.host, ssh_options)
        if args.action == 'first-start':
            result = io.start()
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
    finally:
        os.close(fd)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, AssertionError, subprocess.SubprocessError) as exc:
        raise SystemExit(f'fleet operator failed ({type(exc).__name__}); inspect checkpoints before retry') from None
