"""Production fleet commands on already booted guests.

Only EC2, SSM and the source of S3 credentials are substituted by the VM fixture.
"""

import json
import shlex
from datetime import timedelta
from functools import partial

from artifacts import _WINNERS, RecoveryBook
from runner import DemoRun
from settlement import assignments, exact_evaluations, read_evidence

from .boot import connect_operator
from .isolated import SingleLoss
from .recovery import grant_receiver, recover, start_receiver
from .setup import BUSY, DIRECTORY, SOURCES, STATE_DIR, Fleet, secret, staged, write

CMD = f'fleet {STATE_DIR} '
SERVING_STATUS = 'Running controller process'


def run(fleet: Fleet):
    drill = Capacity(fleet)
    drill.install()
    drill.power_down()
    drill.demand()
    drill.fail_over()
    drill.supervise()
    drill.recover_outputs()
    if drill.window:
        drill.window.check()


class Capacity:
    pub_creds: str
    recv_creds: str
    original: dict[str, str]
    binding: dict
    gateway_id: str
    probes: dict[str, DemoRun]
    retained: dict
    before: DemoRun
    after: DemoRun
    service_id: str
    resumed_actors: dict[str, str]
    prior_actions: list[str]

    def __init__(self, fleet: Fleet):
        self.fleet = fleet
        self.window: SingleLoss | None = None
        nodes = fleet.machines.nodes
        self.spare, self.standby = nodes['spare'], nodes['standby']
        self.evaluator3, self.evaluator4 = nodes['evaluator3'], nodes['evaluator4']

    def command(self, action):
        fleet = self.fleet
        return json.loads(fleet.admin.succeed(CMD + action))

    def store_witness(self, vm):
        fleet = self.fleet
        # Query both registration and bytes. A persistent SQLite entry alone
        # can survive the VM's default tmpfs upper even when its file is gone.
        vm.succeed('test "$(findmnt -n -o FSTYPE -T /nix/.rw-store/upper)" != tmpfs')
        kept = {}
        for path in [*fleet.drvs.values(), *fleet.outputs.values()]:
            valid = vm.execute(f'nix-store --check-validity {path}')[0] == 0
            exists = vm.execute(f'test -e {path}')[0] == 0
            assert valid == exists, (vm.name, path, valid, exists)
            if valid:
                vm.succeed(f'nix-store --verify-path {path}')
                kept[path] = vm.succeed(f'nix-store -q --hash {path}').strip()
        assert kept.keys() & set(fleet.drvs.values()) and kept.keys() & set(fleet.outputs.values()), vm.name
        return kept

    def down(self, vm):
        fleet = self.fleet
        name = vm.name
        actor = fleet.invocation(vm)
        assert self.command('scale') == dict(worker=name, phase='stopping')
        vm.fail('systemctl is-active hydra-worker')
        closed = fleet.inspect_group()[name]
        assert closed['held'] is False and closed['admitted'] is None and closed['directoryWorker'] == actor, closed
        # A second process must not send the provider request twice, even if
        # the observed cloud state is still running after the first response.
        assert self.command('scale')['observed'] == 'running'
        vm.shutdown()
        fleet.admin.succeed(f'touch /run/{name}.stopped')
        assert self.command('scale') == dict(worker=name, phase='stopped')

    def overflow(self, status):
        pool = ['hydra-planner', 'hydra-scheduler', 'hydra-reconcile-a', 'hydra-reconcile-b']
        for unit in pool:
            check = f'systemctl show --value -p StatusText {unit} | grep -Fx {shlex.quote(status)}'
            self.spare.wait_until_succeeds(check, timeout=timedelta(seconds=110))
            parent = self.spare.succeed(f'systemctl show --value -p MainPID {unit}').strip()
            children = self.spare.succeed(f'cat /proc/{parent}/task/{parent}/children').split()
            assert len(children) == int(status != 'Standby'), (unit, children)

    def ingress(self, path, payload):
        fleet = self.fleet
        data = '' if payload is None else '--json ' + shlex.quote(json.dumps(payload))
        return json.loads(fleet.active.succeed(f'curl -fsS --max-time 12 {data} http://localhost:8082{path}'))

    def wait_pass(self, predicate, seconds=120):
        # Journal contains JSON from each complete pass, plus systemd records.
        self.standby.wait_until_succeeds(
            'journalctl -u hydra-capacity -b --no-pager -o cat | '
            + shlex.join(['jq', '-Rse', 'split("\\n") | map(fromjson?) | any(.[]; ' + predicate + ')']),
            timeout=timedelta(seconds=seconds),
        )

    def install(self):
        fleet = self.fleet
        with fleet.machines.subtest('Provision through the pinned forward, then install observer views without DBA access'):
            host_keys = {}
            connect_operator(fleet, fleet.applications, host_keys)
            fleet.admin.succeed(f'rmdir {STATE_DIR}/inputs', f'rm {STATE_DIR}/identity.pub', CMD + 'credentials')
            pinned = ''.join(f'{fleet.ssm_ids[name]} {key}\n' for name, key in sorted(host_keys.items()))
            secret(fleet.admin, 'known_hosts', pinned, STATE_DIR)
            secret(fleet.admin, 'expected-account', '123456789012', STATE_DIR)
            secret(fleet.admin, 'ca.pem', fleet.ca_pem, f'{STATE_DIR}/inputs')
            secret(fleet.admin, 'admin-password', fleet.storage.admin_pw, STATE_DIR)
            fleet.admin.succeed('systemctl start writer-forward')
            fleet.admin.wait_for_open_port(15432)
            fleet.admin.succeed(CMD + 'bootstrap')
            fleet.admin.fail(CMD + 'bootstrap')
            fleet.admin.succeed(f'rm {STATE_DIR}/admin-password')
            fleet.dba_sql('ALTER ROLE hydra_admin NOLOGIN PASSWORD NULL;')
            self.pub_creds, self.recv_creds = fleet.storage.provision_garage()
            fleet.admin.succeed(CMD + 'prepare', CMD + 'finalize')
            fleet.admin.fail(CMD + 'checkpoint')
            fleet.admin.succeed(CMD + 'grants')
            fleet.admin.fail(CMD + 'grants')
            fleet.admin.succeed(CMD + 'checkpoint', CMD + 'verify', CMD + 'verify-settled')
            for db, table in [
                ('source_a', 'hydra_jobset_run_registry.runs'),
                ('journal_b', 'hydra_evaluation_journal.reports'),
                ('ledger_a', 'hydra_resource_reserved.slot_grants'),
                ('managed', 'hydra_resource_reserved.recoverable_requests'),
            ]:
                login = (
                    f'PGHOST={fleet.storage.rds_host} PGHOSTADDR=127.0.0.1 PGPORT=15432 PGSSLMODE=verify-full '
                    f'PGSSLROOTCERT={STATE_DIR}/inputs/ca.pem PGPASSWORD=$(cat {STATE_DIR}/inputs/observer-password) '
                    f'psql -Xw -U hydra_observer -d {db} -c '
                )
                for query in (f'SELECT * FROM {table} LIMIT 0', f'DELETE FROM {table} WHERE false'):
                    assert 'permission denied' in fleet.admin.fail(login + shlex.quote(query) + ' 2>&1')
            authorities = {
                lane: vm.succeed('hydra-fleet-install journal-receipt').strip() for lane, vm in fleet.evaluators.items()
            }
            write(fleet.primary, 'authorities', authorities)
            fleet.receipts = {
                lane: json.loads(fleet.primary.succeed(f'hydra-fleet-install setup-receipt {lane} < /tmp/authorities.json'))
                for lane in fleet.lanes
            }
            assert authorities['a'] != authorities['b']
            for lane in fleet.lanes:
                receipt = fleet.receipts[lane]
                rule = receipt['managedWarmQueue']['rule']
                assert rule['authority'] == authorities['a'] and rule['profile'] == 'lane-' + lane
                assert {k: receipt[k] for k in ('host', 'port')} == fleet.endpoints['evaluators']['a']
            fleet.recoveries = RecoveryBook(fleet.receipts['a']['managedWarmQueue']['wireHistory'], 'probe-receiver')
            trust = json.loads(fleet.admin.succeed(f'cat {STATE_DIR}/public.json'))
            fleet.cache_pub = trust['artifact']
            fleet.staging_pub = ' '.join(trust['staging'][name] for name in sorted(trust['staging']))
            assert len(set(fleet.staging_pub.split())) == len(fleet.controls)
            fleet.drvs = {lane: fleet.primary.succeed(f'readlink -f {SOURCES}/{lane}.drv').strip() for lane in fleet.lanes}
            fleet.outputs = {
                lane: fleet.primary.succeed(f'nix-store -q --outputs {drv}').strip() for lane, drv in fleet.drvs.items()
            }
            for vm, _ in fleet.workers:
                for path in [*fleet.drvs.values(), *fleet.outputs.values()]:
                    vm.succeed(f'test ! -e {path}')
                secret(vm, 'aws', self.pub_creds)

        with fleet.machines.subtest('Arm gates before activation, verify two live worker identities and retain the floor'):
            fleet.configs = {vm.name: json.loads(vm.succeed(f'cat {DIRECTORY}/worker.json')) for vm, _ in fleet.workers}
            self.original = self.command('first-start')
            assert sorted(self.original) == ['worker1', 'worker2']
            assert all(fleet.invocation(vm) == self.original[vm.name] for vm, _ in fleet.workers)
            for host in fleet.controls:
                host.fail('systemctl is-active hydra-gateway hydra-scheduler hydra-host-group.timer')
            fleet.admin.succeed(CMD + 'activate')
            fleet.machines.retry(
                lambda _: all(m['readyForLaunch'] for m in fleet.inspect_group().values()), timeout=timedelta(seconds=60)
            )
            self.binding = self.command('track')
            assert self.binding['wireHistory'] == fleet.recoveries.history
            assert all(self.binding['admissions'][name]['invocation'] == actor for name, actor in self.original.items())
            assert self.command('capacity') == dict(active=2, desired=0, pending=0, charged=0, change=None)
            fleet.admin.fail(CMD + 'track')

        with fleet.machines.subtest('Prepare an independent capacity replica, without application passwords or signing keys'):
            self.standby.start()
            self.standby.wait_for_unit('sshd.service')
            public = fleet.admin.succeed(f'ssh-keygen -y -f {STATE_DIR}/identity').strip()
            self.standby.succeed('install -m 700 -d /root/.ssh')
            secret(self.standby, 'authorized_keys', public + '\n', '/root/.ssh')
            standby_key = self.standby.succeed("cut -d' ' -f1-2 /etc/ssh/ssh_host_ed25519_key.pub").strip()
            secret(fleet.admin, 'spare-pin', 'standby ' + standby_key + '\n', STATE_DIR)
            assert self.command('replica /root/seed') == dict(controller='control', settled=True)
            fleet.admin.succeed(
                f'cd {STATE_DIR} && tar -C /root/seed -cf - . | '
                'ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=spare-pin '
                f'-i identity root@standby "umask 077; mkdir {STATE_DIR} && tar -C {STATE_DIR} -xf -"'
            )
            self.standby.succeed(f'test ! -e {STATE_DIR}/inputs/password-control', f'test ! -e {STATE_DIR}/inputs/artifacts')
            assert json.loads(self.standby.succeed(CMD + 'capacity')) == self.command('capacity')
            # The secondary alone can choose the first controller and its own route.
            for name in ('peer', 'spare'):
                self.standby.succeed(f'touch /run/{name}.offline')
            assert json.loads(self.standby.succeed(CMD + 'audit')) == dict(controller='control', settled=True)
            # Separate local witness for one-shot audits. Do not stop the supervisor
            # or share its lock directory in order to inspect the takeover.
            assert json.loads(self.standby.succeed(CMD + 'replica /root/watch-seed')) == dict(controller='control', settled=True)
            self.standby.succeed('rm /run/peer.offline /run/spare.offline')
            for first, second in ((fleet.evaluator1, self.evaluator3), (fleet.evaluator2, self.evaluator4)):
                for vm in (first, second):
                    vm.succeed('systemctl is-active hydra-evaluator')
                second.fail('test -e /var/lib/hydra-fleet-install/journal-started')
                assert first.succeed(f'cat {DIRECTORY}/evaluator.json') == second.succeed(f'cat {DIRECTORY}/evaluator.json')
            # Even membership in the managed object owner must not let a worker
            # overwrite the coordinator's command stream. Observer access is read-only.
            rights = fleet.dba_sql(r'''\connect managed
      SELECT NOT has_table_privilege('hydra_worker','fleet_capacity.current','UPDATE')
         AND NOT has_table_privilege('hydra_observer','fleet_capacity.current','UPDATE')
         AND NOT has_table_privilege('hydra_capacity','fleet_capacity.current','DELETE')
         AND NOT has_table_privilege('hydra_capacity','hydra_resource_reserved.slot_grants','UPDATE')
         AS restricted;''')
            assert [line.strip() for line in rights.splitlines()].count('t') == 1, rights

    def power_down(self):
        fleet = self.fleet
        with fleet.machines.subtest('Power down both persistent guests and retain only the controllers and evaluators'):
            self.down(fleet.worker2)
            # A failed RouteCheck is not a provider stop, nor evidence that a
            # held assignment can move. Cut the data route only; leave SSM, the
            # gate and worker process intact and check no power effect is issued.
            cut = 'OUTPUT -p tcp -d worker1 --dport 20070 -j REJECT'
            fleet.control.succeed('iptables -I ' + cut)
            try:
                assert self.command('scale') == dict(
                    active=0, desired=0, pending=0, charged=0, change=None, unreachable=['worker1'], waiting='worker-route'
                )
                assert fleet.invocation(fleet.worker1) == self.original['worker1']
                assert fleet.admin.succeed('cat /run/provider/power-actions').splitlines() == ['stop-instances worker2']
            finally:
                fleet.control.succeed('iptables -D ' + cut)
            self.down(fleet.worker1)
            assert self.command('scale') == dict(active=0, desired=0, pending=0, charged=0, change=None)
            for ctl in fleet.controls:
                ctl.succeed('hydra-fleet-ready')
                # The timers no longer need to enter an election after track. A
                # second control may still hold the advisory lock, skipping a tick.
                ctl.wait_until_succeeds(
                    'systemctl start hydra-host-group && jq -es \'length == 1 and .[0].mode == "inspect"\' /run/host-pass.json'
                )
            self.gateway_id = self.spare.succeed('systemctl show --value -p InvocationID hydra-gateway')
            self.overflow('Standby')

    def demand(self):
        fleet = self.fleet
        with fleet.machines.subtest('Demand wakes the right guest; re-challenge after reboot, never reuse a systemd identity'):
            for ctl in fleet.controls:
                ctl.succeed(
                    'systemctl is-active hydra-host-group.timer hydra-ingress',
                    'curl -fsS http://localhost:8082/api/v1/ready | jq -e .ready',
                )
                for old in ['probe-a', 'v2-' + '0' * 64 + '-old']:
                    bad = shlex.quote(json.dumps(dict(triggerId=old, force=True)))
                    status = ctl.succeed(
                        f"curl -sS -o /dev/null -w '%{{http_code}}' --json {bad} "
                        "http://localhost:8082/api/v1/jobsets/demo/a/trigger"
                    )
                    assert status == '400', status
            fleet.jobs = {f"v2-{self.binding['wireHistory']}-probe-{lane}": lane for lane in fleet.lanes}
            fleet.runs = {lane: DemoRun(self.ingress, lane, tid, force=True) for tid, lane in fleet.jobs.items()}
            assert [fleet.runs[lane].run_id for lane in fleet.lanes] == [1, 1001]
            fleet.active = fleet.peer
            # Real handler, simulated partial batch. Direct work has already been
            # accepted on control. Replay both on peer and refuse a foreign history.
            records = [dict(messageId=lane, body=json.dumps(dict(run.payload, lane=lane))) for lane, run in fleet.runs.items()]
            foreign = dict(lane='a', triggerId='v2-' + '0' * 64 + '-old', force=True)
            records.append(dict(messageId='other', body=json.dumps(foreign)))
            trace = json.loads(
                fleet.admin.succeed(shlex.join(['grouped-delivery', self.binding['wireHistory'], json.dumps(records)]))
            )
            assert trace['batch'] == dict(batchItemFailures=[dict(itemIdentifier='other')]), trace
            assert set(trace['receipts']) == set(fleet.lanes)
            for lane, receipt in trace['receipts'].items():
                assert receipt['replayed'] is True and receipt['runId'] == fleet.runs[lane].run_id, receipt
            fleet.machines.retry(lambda _: self.command('capacity')['pending'] == 2, timeout=timedelta(seconds=90))
            assert self.command('capacity') == dict(active=0, desired=2, pending=2, charged=0, change=None)
            self.overflow(SERVING_STATUS)
            assert not fleet.launch_rows('true')
            fleet.actors = {}
            for vm, _ in fleet.workers:
                name = vm.name
                assert self.command('scale') == dict(worker=name, phase='starting')
                assert self.command('scale')['observed'] == 'stopped'
                vm.start()
                vm.wait_for_unit('multi-user.target')
                vm.succeed('test -e /var/lib/execution', 'test -d /var/lib/hydra-fleet-install/config')
                vm.fail('systemctl is-active hydra-worker')
                fleet.admin.succeed(f'rm /run/{name}.stopped')
                if vm == fleet.worker1:
                    fleet.admin.succeed(f'touch /run/{name}.offline')
                    assert self.command('scale')['waiting'] == 'ssm'
                    vm.fail('systemctl is-active hydra-worker')
                    fleet.admin.succeed(f'rm /run/{name}.offline')
                # Stand-in for the instance profile; never give credentials to controllers.
                secret(vm, 'aws', self.pub_creds)
                result = self.command('scale')
                fleet.actors[name] = fleet.invocation(vm)
                assert result == dict(worker=name, phase='admitted', invocation=fleet.actors[name])
                assert fleet.actors[name] != self.original[name]
                row = fleet.inspect_group()[name]
                assert row['directoryRevision'] == 2 and row['directoryWorker'] == fleet.actors[name], row
                if vm == fleet.worker1:
                    # Hold the first demo build at its sleep until the other guest
                    # boots, so simultaneous demand is independent of boot speed.
                    vm.wait_until_succeeds(BUSY, timeout=timedelta(seconds=75))
                    vm.succeed(f'kill -STOP $({BUSY})')
            fleet.machines.retry(
                lambda _: len(fleet.launch_rows("s.held AND l.state='claimed'")) == 2, timeout=timedelta(seconds=60)
            )
            assert {row[6] for row in fleet.launch_rows('s.held')} == set(fleet.actors.values())
            assert self.command('scale') == dict(active=2, desired=2, pending=2, charged=2, change=None)
            fleet.worker1.succeed(f'kill -CONT $({BUSY})')
            for lane, run in fleet.runs.items():
                assert run.wait(150) == fleet.outputs[lane]
                run.replay()
            fleet.machines.retry(lambda _: not fleet.launch_rows('s.held'), timeout=timedelta(seconds=60))
            fleet.admin.succeed(CMD + 'checkpoint', CMD + 'verify-settled')
            # Run separately, after proving actual uncached work on both cold machines.
            # A repeated canary must not submit a third pair of requests.
            canary = self.command('canary')
            assert canary['wireHistory'] == fleet.recoveries.history and canary == self.command('canary')
            self.probes = {}
            for lane, rid in zip(fleet.lanes, (2, 1002)):
                result = canary['runs'][lane]
                assert result['runId'] == rid and result['path'] == fleet.outputs[lane]
                probe = DemoRun(self.ingress, lane, result['triggerId'], force=True, expect_replay=True)
                assert (probe.epoch, probe.run_id, probe.wait(30)) == (result['epoch'], rid, fleet.outputs[lane])
                self.probes[lane] = probe
                fleet.runs[lane].replay()
            self.retained = {vm.name: self.store_witness(vm) for vm, _ in fleet.workers}
            assert set().union(*self.retained.values()) == {*fleet.drvs.values(), *fleet.outputs.values()}
            self.down(fleet.worker2)
            self.down(fleet.worker1)
            assert self.command('capacity') == dict(active=0, desired=0, pending=0, charged=0, change=None)
            calls = fleet.admin.succeed('cat /run/provider/power-actions').splitlines()
            assert calls == [
                'stop-instances worker2',
                'stop-instances worker1',
                'start-instances worker1',
                'start-instances worker2',
                'stop-instances worker2',
                'stop-instances worker1',
            ], calls
            self.prior_actions = calls
            print('Bounded capacity: 2 -> 0 -> 2 -> 0, two new actors, six unique power transitions', flush=True)

    def in_flight(self):
        # Identify this specific provider call still withholding its reply,
        # not a stale marker or another process sleeping on the same host.
        calls = self.fleet.admin.succeed('cat /run/provider/power-actions').splitlines()
        assert calls == [*self.prior_actions, 'start-instances worker1'], calls
        self.fleet.admin.succeed(
            'pid=$(cat /run/provider/request-accepted) && '
            'grep -Fq /hydra-capacity.service /proc/$pid/cgroup && '
            'pgrep -fx "/nix/store/[^ ]*/bin/sleep 40" | grep -Fx "$pid"'
        )

    def fail_over(self):
        fleet = self.fleet
        if fleet.failure == 'supervisor':
            self.window = SingleLoss(fleet, fleet.admin)
        with fleet.machines.subtest('Lose only the elected supervisor before a fresh trigger' if self.window else
                                    'Keep a controller and one listener per journal down, with accepted and new work'):
            # Keep the original all-controller canary acceptance above. The following
            # registrations are a NEW pair, not a weakened substitute for that canary.
            self.overflow('Standby')
            fleet.active = fleet.primary
            lost = {lane: f"v2-{self.binding['wireHistory']}-loss-{lane}" for lane in fleet.lanes}
            self.before = DemoRun(self.ingress, 'a', lost['a'], force=True)
            fleet.machines.retry(lambda _: self.command('capacity')['pending'] == 1, timeout=timedelta(seconds=90))
            # Fence only after the evaluation has selected its child and released
            # the producer. A listener replica cannot resume a killed producer.
            fleet.machines.retry(
                lambda _: (
                    fleet.dba(
                        'psql -XAt -d ledger_a -c "SELECT count(*) FROM hydra_resource_reserved.slot_grants WHERE held"'
                    ).strip()
                    == '0'
                ),
                timeout=timedelta(seconds=60),
            )
            if self.window:
                assert self.command('capacity') == dict(active=0, desired=1, pending=1, charged=0, change=None)
            else:
                fleet.control.crash()
                fleet.evaluator1.crash()
                fleet.evaluator2.crash()
                fleet.active = fleet.peer
                for operator_host in (fleet.admin, self.standby):
                    operator_host.succeed('touch /run/control.offline')
                self.overflow(SERVING_STATUS)
                fleet.peer.wait_until_succeeds("curl -fsS http://localhost:8082/api/v1/ready | jq -e .ready")
                self.before.replay()
                self.after = DemoRun(self.ingress, 'b', lost['b'], force=True)
                assert [self.before.run_id, self.after.run_id] == [3, 1003]
                fleet.machines.retry(lambda _: self.command('capacity')['pending'] == 2, timeout=timedelta(seconds=120))
                assert self.command('capacity') == dict(active=0, desired=2, pending=2, charged=0, change=None)
            self.standby.succeed('touch /run/worker1.stopped /run/worker2.stopped')
            # The replica still has the original two-running snapshot. No file copies
            # after track; power state comes only from the elected PostgreSQL journal.
            # Use the same NixOS service on both machines. No command on the
            # standby is necessary when the old writer and its forward disappear.
            replica_dir = '/var/lib/hydra-capacity'
            for host, src in ((fleet.admin, '/root/seed'), (self.standby, '/root/watch-seed')):
                host.succeed(f'mv {src} {replica_dir}', f'chown -R hydra-capacity:hydra-capacity {replica_dir}')
            fleet.admin.succeed(
                'chown hydra-capacity:hydra-capacity /run/provider/power-actions',
                'touch /run/drop-reply',
                'systemctl start hydra-capacity',
            )
            fleet.admin.wait_for_file('/run/provider/request-accepted', timeout=timedelta(seconds=100))
            assert fleet.admin.succeed('tail -1 /run/provider/power-actions').strip() == 'start-instances worker1'
            self.standby.succeed('systemctl start hydra-capacity')
            self.service_id = self.standby.succeed('systemctl show --value -p InvocationID hydra-capacity').strip()
            assert len(self.service_id) == 32
            self.wait_pass('.phase == "standby"', 30)
            self.standby.fail('test -e /run/provider/power-actions')
            self.in_flight()
            fleet.admin.crash()
            if self.window:
                self.window.check()
            print('Lost elected operator with one outstanding start; competing replica did not dispatch', flush=True)

    def fresh_after_takeover(self):
        # Withhold the simulated boot. The standby has to see the old intent
        # and both requests, without issuing the uncertain start again.
        assert self.window
        self.window.check()
        self.before.replay()
        self.after = DemoRun(self.ingress, 'b', f"v2-{self.binding['wireHistory']}-loss-b", force=True)
        assert [self.before.run_id, self.after.run_id] == [3, 1003]
        self.wait_pass('.change.worker == "worker1" and .change.phase == "starting" and .observed == "stopped" '
                       'and .pending == 2 and .desired == 2 and .charged == 0')
        self.standby.fail('test -e /run/provider/power-actions')
        self.window.check()

    def supervise(self):
        fleet = self.fleet
        with fleet.machines.subtest('Surviving replica observes the lost start and supervises the entire return to zero'):
            self.wait_pass('.change.worker == "worker1" and .change.phase == "starting" and .observed == "stopped"')
            self.standby.fail('test -e /run/provider/power-actions')
            # Emulate only the AWS boundary: respond to requests from the unmodified
            # systemd service. Never issue an operator scale command after owner loss.
            if self.window:
                self.fresh_after_takeover()
            self.resumed_actors = {}

            def provider_boot(machine):
                name = machine.name
                machine.start()
                machine.wait_for_unit('multi-user.target')
                machine.fail('systemctl is-active hydra-worker')
                assert self.store_witness(machine) == self.retained[name], name
                print('Verified the same Nix store paths and bytes before readmission:', name, flush=True)
                secret(machine, 'aws', self.pub_creds)
                self.standby.succeed(f'rm /run/{name}.stopped')
                self.wait_pass(f'.phase == "admitted" and .worker == "{name}"')
                actor = fleet.invocation(machine)
                self.wait_pass(f'.phase == "admitted" and .worker == "{name}" and .invocation == "{actor}"')
                assert actor not in {fleet.actors[name], self.original[name]}
                row = fleet.inspect_group()[name]
                assert row['directoryRevision'] == 3 and row['directoryWorker'] == actor, row
                self.resumed_actors[name] = actor

            provider_boot(fleet.worker1)
            restarted = [fleet.worker1]
            # Both outputs may already be in local stores. Demand can fall to one
            # or zero before the next pass; do not force an unnecessary second start.
            self.wait_pass(
                '(.phase == "starting" and .worker == "worker2") or (.phase == "stopping" and .worker == "worker1")', 270
            )
            first_effect = self.standby.succeed('cat /run/provider/power-actions').splitlines()
            if first_effect == ['start-instances worker2']:
                restarted.append(fleet.worker2)
                provider_boot(fleet.worker2)
            else:
                assert first_effect == ['stop-instances worker1'], first_effect
            starts = ['start-instances worker2'] if fleet.worker2 in restarted else []
            for lane, check in zip(fleet.lanes, (self.before, self.after)):
                try:
                    assert check.wait(180) == fleet.outputs[lane]
                except AssertionError:
                    # No further dispatch on a failed run. Inspect the exact held
                    # launch and origin reads without altering gates or cache trust.
                    print('Unsettled launch rows:', fleet.launch_rows('s.held'), flush=True)
                    for machine in restarted:
                        print(machine.name, 'store witness:', self.store_witness(machine), flush=True)
                        for server in (fleet.peer, self.spare):
                            for job in fleet.lanes:
                                count = server.execute(staged(server, fleet.narinfo(job), client=machine) + ' | wc -l')[1].strip()
                                print('Origin read count', server.name, machine.name, job, count, flush=True)
                    raise
                check.replay()
                fleet.runs[lane].replay()
                self.probes[lane].replay()
            fleet.machines.retry(lambda _: not fleet.launch_rows('s.held'), timeout=timedelta(seconds=60))
            for machine in reversed(restarted):
                name = machine.name
                self.wait_pass(f'.phase == "stopping" and .worker == "{name}"')
                if machine == restarted[-1]:
                    # The power effect has been requested but no guest has been
                    # shut down yet. Verify settlement independently of the service.
                    assert json.loads(self.standby.succeed(CMD + 'audit')) == dict(controller=fleet.active.name, settled=True)
                assert self.standby.succeed('tail -1 /run/provider/power-actions').strip() == 'stop-instances ' + name
                machine.fail('systemctl is-active hydra-worker')
                machine.shutdown()
                self.standby.succeed(f'touch /run/{name}.stopped')
                self.wait_pass(f'.phase == "stopped" and .worker == "{name}"')
            self.wait_pass('.active == 0 and .desired == 0 and .pending == 0 and .charged == 0 and .change == null')
            assert self.service_id == self.standby.succeed('systemctl show --value -p InvocationID hydra-capacity').strip()
            self.standby.succeed('systemctl stop hydra-capacity')
            assert self.standby.succeed('cat /run/provider/power-actions').splitlines() == starts + [
                'stop-instances ' + machine.name for machine in reversed(restarted)
            ]
            assert json.loads(self.standby.succeed(CMD + 'capacity')) == dict(
                active=0, desired=0, pending=0, charged=0, change=None
            )
            assert json.loads(self.standby.succeed(CMD + 'audit')) == dict(controller=fleet.active.name, settled=True)
            print('Same standby service invocation: observed, admitted, drained and returned to zero', flush=True)
            if self.window:
                self.window.check()
                self.overflow('Standby')
            else:
                self.overflow(SERVING_STATUS)
            assert self.gateway_id == self.spare.succeed('systemctl show --value -p InvocationID hydra-gateway')
            print('Survivor-only: old and new work, exact replay, fresh admissions and final settlement', flush=True)

    def recover_outputs(self):
        fleet = self.fleet
        with fleet.machines.subtest('Both powered-off workers left two independently recoverable signed outputs'):
            grant_receiver(fleet)
            # The three pairs share only two output paths. Give each pair a fresh
            # receiver disk. Never count a warm path as another cold verification.
            batches = [list(fleet.runs.values()), list(self.probes.values()), [self.before, self.after]]
            all_runs = [item for batch in batches for item in batch]
            assert [item.run_id for item in all_runs] == [1, 1001, 2, 1002, 3, 1003]
            wanted_runs = {item.run_id: (item.lane, item.trigger_id) for item in all_runs}
            fleet.jobs.update({item.trigger_id: item.lane for item in all_runs})
            assert len(fleet.jobs) == 6
            immutable = read_evidence(fleet.read_release_rows)
            chosen, open_holds = exact_evaluations(immutable, wanted_runs, None, shared=True)
            assert not immutable['lanes']['b']['attempts']
            assert {a[0] for a in immutable['lanes']['a']['attempts']} == wanted_runs.keys()
            print('One primary journal for all six evaluations across both jobsets; no spurious successor', flush=True)
            assert not open_holds and chosen == {item.run_id: fleet.drvs[item.lane] for item in all_runs}
            # Even a matching store path is not evidence for the correct assignment.
            # Check observed live service identities, not identities copied from SQL.
            by_child = {row[0]: row[1] for row in immutable['children']}
            by_claimant = {int(claimant): vm.name for vm, claimant in fleet.workers}
            authorized = assignments(immutable['builds'], managed=True)
            assert len(authorized) == 6
            for (child, attempt), row in authorized.items():
                assert attempt == 0 and row[2] == 'succeeded' and row[3] == row[4] and row[6] is False
                boots = self.resumed_actors if by_child[child] in (3, 1003) else fleet.actors
                assert row[8:11] == ['retired-claimed', boots[by_claimant[row[7]]].encode().hex(), b'whole-action-joined'.hex()]
            winners = [json.loads(line) for line in fleet.read_release_rows('managed', _WINNERS).splitlines()]
            receiver_boots = set()
            for index, batch in enumerate(batches):
                if index:
                    fleet.receiver.shutdown()
                receiver_boots.add(start_receiver(fleet, self.recv_creds))
                assert len(receiver_boots) == index + 1
                if self.window:
                    self.window.check()
                for run in batch:
                    if self.window:
                        run.replay()
                        assert run.wait(30) == fleet.outputs[run.lane]
                    run.recover(partial(recover, fleet))
                assert len(fleet.recoveries.confirmations) == 2 * (index + 1)
                print('Verified two cold signed recoveries with zero worker guests:', [item.run_id for item in batch], flush=True)
            fleet.recoveries.check(winners, immutable, wanted_runs, chosen, {item.run_id: item.output for item in all_runs})
            assert len({value[0] for value in fleet.recoveries.confirmations.values()}) == 6
            assert read_evidence(fleet.read_release_rows) == immutable
            print(
                'Six exact registrations, winning assignments and cold signed confirmations on three fresh receiver disks',
                flush=True,
            )
