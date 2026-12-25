"""Offline contract model. No EC2 mutations, timers or Hydra actuator.

The journal represents shared, fenced controller state, not a local daemon.
All provider observations come from the test. In particular, the model's
compare-and-apply fence is a requirement, NOT a property of AWS APIs.
"""
from copy import deepcopy
from dataclasses import dataclass, field

from capacity import targets
from termination import check_admission, check_binding, confirmed_instance, require


@dataclass(frozen=True)
class Grant:
    request: int
    generation: int
    assignment: int
    operation: str
    claimant: str
    instance: str
    invocation: str


@dataclass
class Seat:
    name: str
    pool: str
    claimant: str
    operation: str
    binding: dict | None = None
    draining: bool = False
    reachable: bool = False
    grant: Grant | None = None
    claimed: bool = False


@dataclass(frozen=True)
class Resize:
    epoch: int
    version: int
    pool: str
    desired: int
    remove: str | None = None


@dataclass
class Group:
    minimum: int
    maximum: int
    desired: int
    # Every arrival is scale-in protected BEFORE it can be advertised.
    # Unregistered arrivals also count towards both physical ceilings.
    instances: set = field(default_factory=set)


class Simulation:
    def __init__(self, pools, roster, identity):
        self.identity = identity
        self.seats = {name: Seat(name, roster['poolFor'][name], **roster['slots'][name])
                      for name in roster['placementOrder']}
        self.groups = {}
        for pool, bounds in pools.items():
            lo = max(bounds['min_nodes'], bounds['warm_workers'])
            hi = bounds['max_nodes']
            require(0 <= lo <= hi <= sum(s.pool == pool for s in self.seats.values()), 'invalid capacity')
            self.groups[pool] = Group(lo, hi, lo)
        self.epoch = self.version = 0
        self.bindings = {}  # immutable admission evidence retained after loss
        self.retired = set()
        self.warnings = set()
        self.pending = {}  # request -> next authorized assignment number
        self.finished = {}
        self.closed = {}  # retired grants -> reason and provider evidence
        self.receipts = []

    def elect(self):
        self.epoch += 1
        return self.epoch

    def leader(self, epoch):
        require(epoch and epoch == self.epoch, 'stale controller')

    def submit(self, request):
        if request not in self.finished and not any(s.grant and s.grant.request == request for s in self.seats.values()):
            if request not in self.pending:
                self.pending[request] = 0
                self.version += 1

    def targets(self, available):
        bounds = {pool: (g.minimum, g.maximum) for pool, g in self.groups.items()}
        charged = {pool: sum(s.pool == pool and s.grant is not None for s in self.seats.values())
                   for pool in self.groups}
        return targets(bounds, charged, len(self.pending), available)

    def resize(self, change):
        """Apply one fresh absolute plan, not a retryable increment/decrement."""
        self.leader(change.epoch)
        group = self.groups[change.pool]
        require(change.version == self.version, 'refresh after a change or unknown response')
        require(group.minimum <= change.desired <= group.maximum, 'capacity bound')
        if change.remove is not None:
            instance = change.remove
            require(instance in group.instances and change.desired == group.desired - 1, 'wrong scale-in')
            seat = self.lookup(instance)
            require(seat.draining and seat.grant is None, 'not drained')
            # Target this specific drained instance. Generic ASG scale-in
            # could select another worker; the provider may reply late.
            self.retired.add(instance)
        else:
            # Cancelling *unfilled* capacity never selects an instance.
            # Count every arrival, including pending and retiring ones;
            # the fence must cover any intervening inventory update.
            require(change.desired > group.desired or len(group.instances) <= change.desired < group.desired,
                    'target a drained instance for physical scale-in')
        group.desired = change.desired
        self.version += 1
        self.receipts.append(change)

    def arrived(self, pool, instance):
        group = self.groups[pool]
        if instance in group.instances:
            return
        require(instance not in self.retired and all(instance not in g.instances for g in self.groups.values()),
                'recycled or wrong instance')
        require(len(group.instances) < group.desired, 'no free physical capacity')
        group.instances.add(instance)
        self.version += 1

    def admit(self, epoch, name, proof, ready):
        """The independently authenticated instance binding is a test input."""
        self.leader(epoch)
        seat = self.seats[name]
        instance, invocation = proof['instanceId'], proof['invocation']
        require(instance in self.groups[seat.pool].instances and instance not in self.retired
                and instance not in self.warnings, 'not an eligible instance')
        require(ready and proof['claimant'] == seat.claimant, 'not ready or wrong slot')
        # Reuse the preflight's positive observation checks without inventing
        # a charged report. The current report is checked again on loss.
        member = check_admission(proof)
        require(all(proof[k] == self.identity[k] for k in ('region', 'account'))
                and all(proof['admission'][k] == self.identity[k] for k in ('scope', 'pool', 'history', 'wireHistory')),
                'foreign deployment')
        require(member['host'] == name and member['port'] == 20070, 'misrouted admission')
        if instance in self.bindings:
            require(seat.binding == proof and not seat.draining and not seat.grant, 'conflicting retry')
            return
        require(not seat.binding and all(b['invocation'] != invocation for b in self.bindings.values()),
                'occupied slot or reused invocation')
        self.bindings[instance] = seat.binding = deepcopy(proof)
        seat.reachable = True
        self.version += 1

    def lookup(self, instance):
        require(instance not in self.retired, 'retired incarnation')
        seats = [s for s in self.seats.values() if s.binding and s.binding['instanceId'] == instance]
        require(len(seats) == 1, 'unbound instance')
        return seats[0]

    def route(self, epoch, instance, live):
        self.leader(epoch)
        s = self.lookup(instance)
        s.reachable = s.binding['invocation'] == live
        self.version += 1

    def grant(self, epoch, request, instance):
        self.leader(epoch)
        s = self.lookup(instance)
        require(request in self.pending and not s.grant and s.reachable and not s.draining, 'not dispatchable')
        s.grant = Grant(request, 0, self.pending.pop(request), s.operation, s.claimant,
                        instance, s.binding['invocation'])
        self.version += 1
        return s.grant

    def claim(self, grant):
        s = self.lookup(grant.instance)
        require(grant == s.grant and not s.claimed, 'absent or duplicate claim')
        s.claimed = True
        self.version += 1

    def drain(self, epoch, instance):
        self.leader(epoch)
        s = self.lookup(instance)
        if not s.draining:
            s.draining = True
            self.version += 1

    def warning(self, epoch, instance):
        # Duplicate Spot warnings are hints to drain, never proof of death.
        self.leader(epoch)
        if instance not in self.retired:
            self.warnings.add(instance)
            if instance in self.bindings:
                self.drain(epoch, instance)

    def finish(self, grant):
        s = self.lookup(grant.instance)
        require(grant == s.grant and s.claimed and grant.request not in self.finished, 'late or unclaimed')
        self.finished[grant.request] = grant
        s.grant, s.claimed = None, False
        self.version += 1

    def lost(self, epoch, instance, provider, expected=None, current=None):
        """Positive observation and exact held assignment, never ASG absence."""
        self.leader(epoch)
        # An unregistered instance can be admitted, receive a grant and
        # start work while the *first* inventory read is in flight.
        version = self.version
        matches = [g for g in self.groups.values() if instance in g.instances]
        require(len(matches) == 1, 'not in inventory')
        binding = self.bindings.get(instance)
        if binding:
            seat = next(s for s in self.seats.values() if s.binding == binding)
            require(expected == seat.grant, 'assignment changed')
            if expected is not None:
                check_binding(binding, current)
        else:
            require(expected is None, 'unknown grant')
            binding = provider.inventory(instance)
            require(binding['instanceId'] == instance
                    and all(binding[k] == self.identity[k] for k in ('account', 'region')), 'wrong pending arrival')
        evidence = confirmed_instance(provider, binding)
        # Simulate the final compare-and-retire under a shared fence. An
        # authenticated reply is useless if the charged row changed meanwhile.
        self.leader(epoch)
        require(self.version == version, 'concurrent change')
        if instance in self.bindings:
            if expected is not None:
                self.closed[expected] = ('claimed' if seat.claimed else 'unused', evidence['requestId'])
                self.pending[expected.request] = expected.assignment + 1
            seat.grant = seat.binding = None
            seat.claimed = seat.draining = seat.reachable = False
        matches[0].instances.remove(instance)
        self.retired.add(instance)
        self.version += 1
