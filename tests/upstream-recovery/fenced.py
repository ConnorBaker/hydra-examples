"""Candidate-only readmission. Real PostgreSQL, RouteCheck and scheduler; no AWS or SSH."""
import hashlib
import os
import select
import shutil
import subprocess
import sys
from contextlib import closing
from multiprocessing import get_context
from pathlib import Path
from textwrap import dedent, indent

HERE = Path(__file__).resolve().parent
EC2 = HERE.parents[1] / 'modules/ec2'
sys.path[:0] = [str(HERE), str(EC2)]
import diagnose
from activation_setup import candidate
from coordination import Journal
from cutover import portion
from distributed import Capacity, Fleet
from fenced_activation import readmit
from observer import sections
from static_operator import canonical, decode, publish

del sys.path[:2]

WORKER, PEER = '127.0.0.1', '127.0.0.2'
OLD, NEW, COLD = (c * 32 for c in 'abc')
DB = 'hydra_resource_reserved'


def staged_fixture(source):
    # The staged fixture shares its fleet and registration schema with a
    # separate replan trial. Keep our single selected request and cold peer:
    # stop 20's RouteCheck server immediately after the seed/drain, not at exit.
    for begin, end in [('import HydraQueue.NamedEvaluationMaterialization.Codec', 'import HydraSqlPostgres.Service'),
                       ('private def snapshotReplanTables', 'def main (args :'),
                       ('    let some pin19 := pool19.store.lineage', '    let pool20 ← Managed.reopen')]:
        source = source.replace(portion(source, begin, end), '')
    startup = source[:source.index('      let actor20Ref ←')]
    config = portion(source, '        let mkCfg (port20', '        let port20 := port20.toNat')
    seed = portion(source, '        let port20 := port20.toNat', '          let cfg := mkCfg port20')
    probes = portion(source, '        -- Case 2:', '        -- H16 Case 1: replan-unused')
    # The replan registry reserved the low keys upstream. Use exactly the
    # request IDs independently checked by prepare() and verify() on both SHAs.
    probes = probes.replace('firstRealization + 10', 'firstRealization')
    probes = probes.replace('firstRealization + 11', 'firstRealization + 1')
    return (startup + '      let savedPort20 ← IO.mkRef (0 : Nat)\n' + indent(dedent(config), '      ')
            + '      serve (mkRouteServer fleet 20 actor20) fun port20 => do\n        savedPort20.set port20.toNat\n'
            + seed + '      let port20 ← savedPort20.get\n      let cfg := mkCfg port20\n\n'
            + indent(dedent(probes), '      ') + source[source.index('    IO.println "HostGroupFencedActivation:'):])


def driver(repo, revision=diagnose.ACTIVATION):
    """Retain upstream provision, servers, direct grant probes and real Start."""
    if revision not in (diagnose.ACTIVATION, diagnose.STAGED):
        raise ValueError('unsupported H16 revision')
    source = diagnose.output('git', '-C', repo, 'show', f'{revision}:lean-tests/control/HostGroupFencedActivation.lean')
    if revision == diagnose.STAGED:
        source = staged_fixture(source)
    startup = source[:source.index('      -- Case 2:')]
    startup = startup.replace('private def serve (callback', 'private def serve (ip : UInt8) (callback')
    startup = startup.replace('IPv4Addr.ofParts 127 0 0 1', 'IPv4Addr.ofParts 127 0 0 ip')
    startup = startup.replace('worker-19-boot-1', NEW).replace('worker-20-boot-1', COLD)
    startup = startup.replace('    serve (mkRouteServer fleet 19 actor19)', f'''
    let old ← IO.ofExcept (WorkerInstance.parse "{OLD}")
    let serving ← IO.mkRef old
    serve 1 (do mkRouteServer fleet 19 (← serving.get))''')
    startup = startup.replace('serve (mkRouteServer fleet 20', 'serve 2 (mkRouteServer fleet 20')
    refused = portion(source, '      let routes : Array', '      -- Direct Start/claim fence check runs after')
    refused = refused.replace('      pool19.store.reserve ⟨firstRealization, 0⟩\n', '')
    active = portion(source, '      let statusesAfter ←', '      -- Authoritative lost-reply')
    # Keep the independent upstream unactivated-claim control after recovery.
    negative = portion(source, '      -- Seed a second granted-but-unclaimed slot', '    IO.println "HostGroupFencedActivation:')
    src = (startup + (HERE / 'fenced.lean.inc').read_text() + refused + '      checkpoint "fenced"\n' + active +
           '      checkpoint "claimed"\n' + negative + source[source.index('  finally\n    Hydra.Sql.Postgres.closePool'):])
    assert src.count('pool19.store.reserve') == 2 and src.count('checkpoint "') == 3
    assert src.count('record_grant_request({firstRealization}, 0, 102, 19') == 1
    assert src.count('pool19.store.grant ⟨firstRealization, 0⟩ 101') == 3
    assert src.count('pool19.store.grant ⟨firstRealization + 1, 0⟩ 201') == 1
    assert src.count('serve 1 (do') == src.count('serve 2 (mkRouteServer') == 1 and src.count('pool19.claimAt') == 2
    return src.replace('claimant := 20, host := "127.0.0.1"', 'claimant := 20, host := "127.0.0.2"')


def connect(user):
    import psycopg2

    db = psycopg2.connect(dbname='managed', user=user, connect_timeout=5)
    db.autocommit = True
    return db


def current():
    # A different login session cannot see a supervisor's uncommitted writes.
    with closing(connect('hydra_capacity')) as db, db.cursor() as cur:
        cur.execute('SELECT version,document FROM fleet_capacity.current')
        [(version, state)] = cur.fetchall()
        cur.execute('SELECT invocation,evidence FROM fleet_capacity.openings')
        return version, state, cur.fetchall()


class LocalFleet:
    """Model the already-started EC2 instance; refuse all unrecognized commands."""
    managed = True
    control = 'controller'
    pins = ('test-controller', 'test-worker', 'test-peer')
    owner = '123456789012'
    listener = Fleet.listener

    def __init__(self, work, scheduler, stage, during_activation):
        self.during_activation = during_activation
        self.work, self.scheduler, self.stage = work, scheduler, stage
        self.policy = decode((work / 'policy').read_text())
        self.operator = self
        self.state = work / stage
        self.progress = self.state / 'progress.json'
        hosts, endpoints = {}, {}
        for index, m in enumerate(self.policy['members']):
            name = m['host']
            hosts[name] = {'role': 'worker', 'slot': index, 'instance_id': 'i-' + str(index + 1) * 17}
            endpoints[index] = {'host': name, 'port': m['port']}
        self.inventory = {'region': 'us-east-2', 'warm_workers': 0, 'hosts': hosts, 'endpoints': {'workers': endpoints}}
        self.model = {k: self.policy[k] for k in ('pool', 'history', 'wireHistory', 'scope', 'claimants')}
        self.model.update(claimant='19', host='0.0.0.0', port=endpoints[0]['port'])
        self.calls = []

    def checked(self):
        return self.policy

    def demand(self):
        with closing(connect('hydra_observer')) as db, db.cursor() as cur:
            cur.execute('SELECT row_to_json(c) FROM fleet_evidence.capacity c')
            return cur.fetchone()[0]

    def instance(self, name):
        assert name == WORKER
        return 'running'

    def connected(self, name):
        return name == WORKER

    def worker_context(self, name, renderer):
        assert (name, renderer) == (WORKER, self.control)
        return self.owner, self.model, None

    def boot_id(self, name):
        assert name == WORKER
        return 'new-boot'

    def actor(self, name):
        assert name == WORKER
        return NEW

    def inspect(self, renderer):
        assert renderer == self.control
        return decode(diagnose.output(*self.scheduler, 'inspect-managed-host-group', self.work / 'policy'))

    def apply(self, action, renderer):
        assert (action, renderer) == ('checkpoint', self.control)
        self.calls.append('checkpoint')

    def run(self, name, command, payload=None):
        if name == WORKER:
            if command == 'cat /run/hydra-fleet/worker.json':
                return canonical(self.model)
            assert command == 'systemctl start hydra-worker' or command.startswith('timeout 45 bash ')
            return ''
        assert name == self.control
        # Execute the real one_shot wrapper with only the remote paths relocated.
        cmd = command.replace('/run/hydra-capacity.', './hydra-capacity.')
        cmd = cmd.replace('/run/hydra-fleet/host-group.json', './policy')
        if 'activate-managed-host-group' in cmd:
            assert self.stage in ('lost-activation', 'standby', 'normal')
            version, state, [(actor, saved)] = current()
            context, proof = saved['context'], saved['proof']
            assert version == 4 and actor == state['change']['actor'] == proof['invocation'] == NEW
            assert state['change']['worker'] == context['worker'] == WORKER
            assert state['change']['boot'] == context['boot'] == 'new-boot'
            assert context['slots'] == state['slots'] and context['slots'][WORKER]['stopped_boot'] == 'old-boot'
            assert context['binding'] == state['binding']
            assert proof['account'] == self.owner and proof['region'] == self.inventory['region']
            assert proof['instanceId'] == self.inventory['hosts'][WORKER]['instance_id'] and proof['claimant'] == '19'
            assert state['change']['generation'] == context['generation'] == saved['charged'] == 0
            assert state['change']['opening'] == hashlib.sha256(canonical(saved).encode()).hexdigest()
            assert payload == proof['admission']['members'][0]['activationBinding']
            assert (payload['claimant'], payload['actor']) == ('19', NEW)
            assert (payload['generation'], payload['directoryRevision']) == (0, 2)
            assert (payload['host'], payload['port']) == (WORKER, self.model['port'])
            if self.stage == 'normal':
                self.during_activation(False)
        else:
            assert 'register-managed-host-group' in cmd and self.stage in ('lost-registration', 'normal')
            version, state, rows = current()
            assert version == 3 and not rows
            assert state['change'] == {'worker': WORKER, 'phase': 'admitting', 'actor': NEW, 'boot': 'new-boot', 'generation': 0}
        # Pass the production binary and its three immutable tool arguments via Bash positional parameters.
        cmd = cmd.replace('hydra-scheduler-postgres ', '"$@" ')
        raw = subprocess.check_output(['bash', '-c', cmd, 'controller', *self.scheduler],
                                      input=canonical(payload), text=True, cwd=self.work, timeout=30)
        reply = decode(raw)
        if 'register-managed-host-group' in cmd:
            assert reply['outcomeClass'] == 'pending_activation' and reply['held'] is False
            if self.stage == 'lost-registration':
                os._exit(71)  # Owner dies after the server write, before Capacity sees its reply.
            self.calls.append('registered')
            return raw
        if self.stage != 'standby':
            assert reply['replayed'] is False and reply['activatedGeneration'] == reply['currentGeneration'] == 0
            if self.stage == 'lost-activation':
                os._exit(73)
            self.during_activation(True)  # The server committed, the caller has not seen its reply.
            self.calls.append('activated')
            return raw
        assert reply['replayed'] is True and reply['activatedGeneration'] == 0 and reply['currentGeneration'] == 1
        self.calls.append('readback')
        return raw


class Cut(Journal):
    def save(self, state, **kwargs):
        if self.io.stage == 'archive' and 'opening' in (state['change'] or {}):
            os._exit(72)  # Retention committed but no activation intent or reply yet.
        if self.io.stage == 'late-transaction' and 'opening' in (state['change'] or {}):
            self.cursor.execute('BEGIN')
        super().save(state, **kwargs)


def supervisor(work, scheduler, stage, during_activation=None):
    io = LocalFleet(work, scheduler, stage, during_activation)
    with closing(connect('hydra_capacity')) as db, db.cursor() as cur:
        journal = Cut(io, cur)
        assert journal.elect()
        if stage == 'seed':
            capacity = Capacity(io, journal)
            capacity.slots = {WORKER: {'actor': OLD, 'revision': 1, 'running': False, 'stopped_boot': 'old-boot'},
                              PEER: {'actor': COLD, 'revision': 1, 'running': False, 'stopped_boot': 'peer-boot'}}
            capacity.save({'worker': WORKER, 'phase': 'starting'}, initial=True)
            return
        if stage in ('transaction', 'late-transaction'):
            if stage == 'transaction':
                cur.execute('BEGIN')
            try:
                readmit(io, journal)
            except ValueError as exc:
                assert str(exc) == 'open capacity transaction' and not io.calls
                if stage == 'late-transaction':
                    assert journal.version == 4 and current()[0] == 3
                return
            raise AssertionError('accepted uncommitted activation evidence')
        result = readmit(io, journal)
        expected = {'normal': ['registered', 'activated', 'checkpoint'], 'standby': ['readback', 'checkpoint']}
        assert io.calls == expected[stage]
        assert result == {'worker': WORKER, 'phase': 'admitted', 'invocation': NEW}


def start(work, scheduler, stage, code=0):
    state = work / stage
    # No later owner gets a local copy of the previous owner's updated files.
    if stage == 'seed':
        state.mkdir()
        publish(state / 'progress.json', {'generation': 0})
    else:
        shutil.copytree(work / 'seed', state)
    proc = get_context('spawn').Process(target=supervisor, args=(work, scheduler, stage))
    proc.start()
    proc.join(timeout=80)
    if proc.is_alive():
        proc.kill()
        proc.join()
    assert proc.exitcode == code, (stage, proc.exitcode)


def prepare(work, services):
    history, wire, scope, first, second = (work / 'fleet').read_text().splitlines()
    members = [{'host': host, 'port': int(port), 'claimant': who, 'drainRequested': False}
               for host, port, who in [(WORKER, first, '19'), (PEER, second, '20')]]
    publish(work / 'policy', {'pool': 'warm', 'history': history, 'wireHistory': wire, 'scope': scope,
                              'postgres': {'service': 'h16_barrier', 'serviceFile': str(services)},
                              'resourceLimits': [{'name': 'cpu', 'maximum': 8}], 'claimants': ['19', '20'],
                              'members': members, 'allowReopen': False, 'allowDrain': True, 'workerActivationBarrier': True})
    with closing(connect('lab')) as db, db.cursor() as cur:
        # Only the selected request key is synthetic. Demand, grants and the
        # directory are read from the real fleet through the deployed view.
        cur.execute(f'''
            CREATE ROLE hydra_managed_owner NOLOGIN;
            CREATE ROLE hydra_capacity LOGIN NOINHERIT;
            CREATE ROLE hydra_observer LOGIN NOINHERIT;
            CREATE SCHEMA fleet_evidence;
            GRANT USAGE ON SCHEMA fleet_evidence TO hydra_observer;
            CREATE SCHEMA hydra_realization_registration;
            CREATE TABLE hydra_realization_registration.bindings AS
                SELECT request_id FROM {DB}.recoverable_requests WHERE request_id=9223372036854775808;
        ''')
        cur.execute(dict(sections((EC2 / 'grant-capacity.sql').read_text()))['managed'])
        cur.execute((EC2 / 'activation-evidence.sql').read_text())
        for name in ('hydra_capacity', 'hydra_observer', 'hydra_managed_owner'):
            cur.execute('''SELECT has_table_privilege(%s,'fleet_capacity.openings',p)
                           FROM unnest(ARRAY['SELECT','INSERT','DELETE','UPDATE','TRUNCATE']) p''', (name,))
            access = name == 'hydra_capacity'
            assert [v for v, in cur] == [access, access, False, False, False]


def verify(activated, claimed, *, reset=False):
    with closing(connect('lab')) as db, db.cursor() as cur:
        cur.execute(f'''SELECT claimant,opening_seq,activated,activated_generation,activated_revision
                        FROM {DB}.warm_worker_activations ORDER BY claimant''')
        assert cur.fetchall() == [(19, 2, activated, 0 if activated else None, 2 if activated else None),
                                  (20, 1, False, None, None)]
        cur.execute(f"""SELECT request_id,generation,assignment,state,convert_from(instance,'UTF8')
                        FROM {DB}.launches""")
        assert cur.fetchall() == ([(2**63, 0, 0, 'claimed', NEW)] if claimed else [])
        cur.execute('SELECT selected,pending,charged FROM fleet_evidence.capacity')
        assert cur.fetchall() == [(1, 1, int(claimed) + int(reset))]
        cur.execute(f'''SELECT request_id,generation,operation,claimant,assignment,held,charges
                        FROM {DB}.recoverable_grants FULL JOIN {DB}.slot_grants USING (request_id,generation,operation)
                        ORDER BY request_id''')
        grants = cur.fetchall()
        cur.execute(f'''SELECT request_id,generation,state,winning_operation
                        FROM {DB}.recoverable_requests ORDER BY request_id,generation''')
        verify_charges(grants, cur.fetchall(), claimed, reset)


def verify_charges(grants, requests, claimed, reset):
    # A held row contributes to the observer's count even if its charge is wrong.
    expected = [(2**63, 0, 101, 19, 0, True, [1])] if claimed else []
    winners = [(2**63, 0, 'pending', 101 if claimed else None)]
    if reset:
        expected.append((2**63 + 1, 0, 201, 19, 0, True, [1]))
        winners.append((2**63 + 1, 0, 'pending', 201))
    assert grants == expected, grants
    assert requests == winners, requests


def exercise(work, scheduler, process, recovery):
    def checkpoint(label):
        assert select.select([process.stdout], [], [], 90)[0], f'timeout waiting for {label}'
        received = process.stdout.readline().strip()
        assert received == label, (label, received)

    def resume(label):
        process.stdin.write(label + '\n')
        process.stdin.flush()

    def probe(active):
        # The Lean pool uses an independent database connection. Hold the
        # normal supervisor at each side of the RPC while it attempts work.
        verify(active, False)
        resume('fenced' if active else 'reserved')
        checkpoint('claimed' if active else 'fenced')
        verify(active, active)

    checkpoint('reserved')
    prepare(work, work / 'services')
    start(work, scheduler, 'seed')
    initial = current()
    assert initial[0] == 1 and initial[2] == []
    if recovery:
        start(work, scheduler, 'transaction')
        assert current() == initial
        start(work, scheduler, 'lost-registration', 71)
        version, intent, rows = current()
        assert version == 3 and rows == []
        assert intent['change'] == {'worker': WORKER, 'phase': 'admitting', 'actor': NEW, 'boot': 'new-boot', 'generation': 0}
        probe(False)
        print('H16: lost registration, both routes disabled; queued grant and direct grant refused', flush=True)
        start(work, scheduler, 'archive', 72)
        version, unchanged, archive = current()
        assert version == 3 and unchanged == intent and len(archive) == 1 and archive[0][0] == NEW
        verify(False, False)
        start(work, scheduler, 'late-transaction')
        assert current() == (3, intent, archive)
        verify(False, False)
        start(work, scheduler, 'lost-activation', 73)
        version, armed, retained = current()
        assert version == 4 and retained == archive and armed['change']['opening']
        probe(True)
        print('H16: archived proof survived owner loss; committed intent preceded activation and Start', flush=True)
        start(work, scheduler, 'standby')
    else:
        shutil.copytree(work / 'seed', work / 'normal')
        supervisor(work, scheduler, 'normal', probe)
        _, _, archive = current()
        assert len(archive) == 1 and archive[0][0] == NEW
    version, final, retained = current()
    assert version == 5 and retained == archive and final['change'] is None
    assert final['slots'] == {**initial[1]['slots'], WORKER: {'actor': NEW, 'revision': 2, 'running': True}}
    verify(True, True)
    resume('claimed')
    assert process.wait(timeout=30) == 0 and not process.stdout.read()
    # Only now did the private Lean control force activation off via SQL.
    verify(False, True, reset=True)
    assert current() == (version, final, archive)
    outcome = 'standby replayed generation 0 at 1' if recovery else 'normal activation'
    print(f'H16: {outcome}, exact charge preserved, cold peer unchanged', flush=True)
    print('H16 control: activation reset, two charges retained, second claim refused', flush=True)


def trial(repo, tools, recovery, *, revision=diagnose.ACTIVATION):
    with diagnose.cluster() as (work, psql):
        services = work / 'services'
        with services.open('w') as settings:
            for name, db in [('h16_plain', 'plain'), ('h16_barrier', 'managed')]:
                subprocess.run(['createdb', db], check=True, timeout=20)
                settings.write(f'[{name}]\nhost={work}\nport=5432\ndbname={db}\nuser=lab\n')
        fixture = work / 'fenced.lean'
        fixture.write_text(driver(repo, revision))
        scheduler = [tools / 'hydra-scheduler-postgres', psql, shutil.which('nix'), shutil.which('nix-store')]
        cmd = [tools / 'hydra-lean', '-DwarningAsError=true', '--run', fixture, psql, services, work / 'fleet']
        with subprocess.Popen(cmd, cwd=work, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            try:
                exercise(work, scheduler, proc, recovery)
            finally:
                if proc.poll() is None:
                    proc.kill()


def main():
    repo, revision = candidate(__doc__)
    tools = diagnose.library(repo, revision)
    print(f'H16 candidate {revision}, tools {tools}', flush=True)
    trial(repo, tools, recovery=True, revision=revision)
    trial(repo, tools, recovery=False, revision=revision)


if __name__ == '__main__':
    main()
