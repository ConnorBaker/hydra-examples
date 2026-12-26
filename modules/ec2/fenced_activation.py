"""Experimental managed EC2 readmission, deliberately absent from deploy-ec2.

Requires an activation-enabled installation, the elected capacity session, a
previously stopped persistent slot and activation-evidence.sql. No bootstrap,
first registration, scaling decision, termination or provider write here.
"""
import hashlib

from activation_evidence import confirm, pending, preflight
from coordination import GATE, OWNER
from distributed import Capacity, one_shot
from host_identity import member, require
from static_operator import canonical, decode, matches


def _digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _fence(cur):
    from psycopg2.extensions import TRANSACTION_STATUS_IDLE
    require(cur.connection.autocommit, 'activation requires independent committed writes')
    # Do not reconnect or reacquire the election after observing a change.
    cur.execute('''SELECT current_setting('synchronous_commit'), current_setting('fsync'), count(*)
                     FROM pg_locks WHERE pid=pg_backend_pid() AND locktype='advisory'
                     AND granted AND mode='ExclusiveLock' AND classid=0 AND objsubid=1
                     AND objid IN (%s,%s)''', (OWNER, GATE))
    require(cur.connection.get_transaction_status() == TRANSACTION_STATUS_IDLE, 'open capacity transaction')
    require(cur.fetchone() == ('on', 'on', 2), 'capacity election, gate or durable writes unavailable')


def _load(cur, actor):
    cur.execute('SELECT evidence::text FROM fleet_capacity.openings WHERE invocation=%s', (actor,))
    row = cur.fetchone()
    return decode(row[0]) if row else None


def _generation(row):
    value = row.get('generation')
    require(type(value) is int and 0 <= value < 2**63, 'invalid registration generation')
    return value


def _charged(report):
    # Called only after validating every member, including the boolean held flag.
    return sum(row['held'] for row in report['members'])


class _Readmission(Capacity):
    def save(self, change=None, *, initial=False):
        # Capacity.resume writes this intent before sending registration. Pin
        # the count from the last closed observation, not the registration reply.
        if change and change['phase'] == 'admitting' and 'opening' not in change:
            closed = self.members[change['worker']]
            require(closed['held'] is False and closed['admitted'] is None and
                    closed['activationRequired'] is True and closed['activated'] is False,
                    'expected closed fenced worker')
            change = dict(change, generation=_generation(closed))
        super().save(change, initial=initial)

    def sample(self, validate):
        # As in Capacity.snapshot, a grant may land between the two reads.
        # Never retry malformed evidence or repeat an RPC on a charge mismatch.
        for _ in range(3):
            report = self.io.operator.inspect(self.io.control)
            view = self.io.demand()
            require(all(type(view.get(k)) is int and view[k] >= 0 for k in ('pending', 'charged')),
                    'invalid capacity observation')
            result = validate(report, view['routes'])
            if _charged(report) == view['charged']:
                return result, view
        raise SystemExit('inconsistent charge observation; inspect again')

    def run(self):
        require(self.policy.get('workerActivationBarrier') is True, 'requires activation-enabled fleet')
        self.journal.interlock()
        _fence(self.journal.cursor)
        state = self.journal.load()
        self.slots, self.change = state['slots'], state['change']
        require(state['binding'] == self.binding and self.slots.keys() == self.workers.keys(), 'foreign capacity state')
        require(self.change and self.change['phase'] in ('starting', 'listening', 'admitting'),
                'expected a pending readmission')
        name = self.change['worker']
        require(self.slots[name]['running'] is False and self.io.instance(name) == 'running'
                and self.io.connected(name), 'worker not ready to resume')
        self.snapshot()
        if self.change['phase'] == 'admitting':
            # Never repeat registration on an uncertain reply, even if closed.
            return self.finish_resume(name)
        # Inherit the deployed new-boot, listener and explicit registration
        # checks, including saving the exact actor BEFORE opening the gate.
        return self.resume(name, recovering=self.change['phase'] == 'listening')

    def identity(self, name):
        io = self.io
        boot = self.change['boot']
        require(io.instance(name) == 'running' and io.boot_id(name) == boot != self.slots[name]['stopped_boot']
                and io.operator.actor(name) == self.change['actor'], 'changed instance, boot or invocation')
        account, model, _ = io.operator.worker_context(name, io.control)
        require(account == io.owner and matches(io.checked(), self.policy)
                and matches(decode(io.run(name, 'cat /run/hydra-fleet/worker.json')), model),
                'changed owner or projection')
        require(io.operator.actor(name) == self.change['actor'] and io.boot_id(name) == boot
                and io.instance(name) == 'running', 'worker changed during verification')
        return model

    def finish_resume(self, name):
        io, cur = self.io, self.journal.cursor
        model = self.identity(name)
        actor, who = self.change['actor'], self.workers[name]['claimant']
        generation = _generation(self.change)

        def opening(report, routes):
            proof = pending(io.inventory, name, model, io.owner, actor, report, self.policy, self.slots, routes)
            require(_generation(member(report, who)) == generation, 'changed registration generation')
            return proof

        context = {'binding': self.binding, 'worker': name, 'boot': self.change['boot'], 'model': _digest(model),
                   'slots': self.slots, 'generation': generation}
        saved = _load(cur, actor)
        if saved is None:
            require('opening' not in self.change, 'lost admission archive')
            proof, view = self.sample(opening)
            require(matches(self.identity(name), model), 'worker changed across inspection')
            saved = {'context': context, 'routes': view['routes'], 'charged': view['charged'], 'proof': proof}
            _fence(cur)
            cur.execute('INSERT INTO fleet_capacity.openings (invocation,evidence) VALUES (%s,%s::jsonb)',
                        (actor, canonical(saved)))
            require(matches(_load(cur, actor), saved), 'admission readback failed')
        require(matches(saved['context'], context), 'foreign worker opening')
        proof = saved['proof']
        require(matches(proof, opening(proof['admission'], saved['routes'])) and
                matches(saved.get('charged'), _charged(proof['admission'])),
                'invalid retained admission')
        binding = member(proof['admission'], who)['activationBinding']
        marker = _digest(saved)
        # A crash between INSERT and the versioned checkpoint leaves an orphan
        # proof, not permission to reconstruct it from a later inspection.
        row, _ = self.sample(lambda report, routes: preflight(proof, report, self.policy, self.slots, routes))
        require(not row['activated'] or 'opening' in self.change, 'activation without committed intent')
        if 'opening' not in self.change:
            self.save(dict(self.change, opening=marker))
        require(self.change['opening'] == marker and matches(self.identity(name), model), 'changed activation intent')
        _fence(cur)
        # one_shot writes stdin to a private temporary file. Never pass the
        # activation token in argv; the installed config is verified above.
        reply = one_shot(io, binding, 'activate-managed-host-group /run/hydra-fleet/host-group.json '
                                      '--binding "$cfg" --once')

        def readback(report, routes):
            confirm(proof, report, self.policy, self.slots, routes, reply)
            return member(report, who)

        verified, _ = self.sample(readback)
        if row['activated']:
            require(reply['replayed'] and reply['currentGeneration'] >= row['generation'], 'stale activation reply')
        require(matches(self.identity(name), model), 'worker changed after activation')
        self.members[name] = verified
        return super().finish_resume(name)


def readmit(io, journal):
    """Consume one persisted resume intent under the *existing* owner session."""
    require(journal.io is io, 'foreign capacity session')
    return _Readmission(io, journal).run()
