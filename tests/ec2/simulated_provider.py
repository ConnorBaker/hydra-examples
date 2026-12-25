"""No AWS calls. Mutate a local inventory independently of the lab controller."""
from copy import deepcopy
from types import SimpleNamespace


class Provider:
    """No epochs, version checks or idempotency. Can deliver after takeover."""
    meta = SimpleNamespace(region_name='us-east-2')
    auto = True
    state = 'terminated'

    def __init__(self, spec):
        self.groups = {p: dict(g, desired=g['min_nodes'], instances=[]) for p, g in spec.items()}
        self.sent, self.completed = [], {}

    def snapshot(self):
        return deepcopy(self.groups)

    def send(self, ticket, command):
        self.sent.append((ticket, deepcopy(command)))
        if not self.auto:
            raise TimeoutError('no reply')
        self.deliver()

    def deliver(self):
        ticket, action = self.sent[-1]
        group = self.groups[action['group']]
        if 'instanceId' in action:
            instance, = [i for i in group['instances'] if i['id'] == action['instanceId']]
            group['instances'].remove(instance)
            group['desired'] -= 1
        else:
            group['desired'] = action['desired']
        self.completed[ticket] = dict(ticket=ticket, command=action, complete=True)

    def audit(self, ticket):
        return self.completed.get(ticket)

    def describe_instances(self, *, InstanceIds):
        instance, = InstanceIds
        item = dict(InstanceId=instance, State=dict(Name=self.state, Code=48 if self.state == 'terminated' else 16))
        return dict(Reservations=[dict(OwnerId='123456789012', Instances=[item])],
                    ResponseMetadata=dict(HTTPStatusCode=200, RequestId=f'observed-{instance}'))
