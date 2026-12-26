"""Cross-check published profiles. Keep fresh tfvars distinct from module defaults."""
import json
import re
from pathlib import Path

from commands import APPS


def one(pattern, text):
    matches = re.findall(pattern, text, re.M)
    if len(matches) != 1:
        raise ValueError(f'expected one definition of {pattern}; found {matches}')
    return matches[0]


def scalar(key, text):
    # Only the literal numbers, booleans, strings and null used in the
    # examples, not a general HCL interpreter. Refuse unevaluated expressions.
    return json.loads(one(rf'\b{key}\s*=\s*([^,#\n]+)', text).strip())


def default(key, config):
    block = one(rf'^variable "{key}" {{\n([\s\S]*?)^}}', config)
    return scalar('default', block)


def word(number):
    names = 'zero one two three four five six seven eight nine ten eleven twelve'.split()
    return names[number] if 0 <= number < len(names) else str(number)


def require(text, phrase, label):
    if not re.search(r'(?<!\w)' + re.escape(phrase) + r'(?!\w)', text, re.I):
        raise ValueError(f'stale {label}: expected {phrase!r}')


def check_defaults(pages):
    readme = pages['README.md']
    nodes = json.loads(Path('flake.lock').read_text())['nodes']
    for key in ('hydra', 'hydra-fixed'):
        pin = nodes[nodes['root']['inputs'][key]]['locked']['rev'][:9]
        for doc in ('README.md', 'PLAN.md', 'WIP.md'):
            require(pages[doc], f'`{pin}`', f'{doc} {key} pin')

    demo = Path('modules/hydra/demo.nix').read_text()
    units = int(one(r'evaluationLimits = \[\s*{\s*name = "cpu";\s*maximum = (\d+);', demo))
    require(readme, f'{word(units)} evaluation units', 'demo admission')
    ec2 = pages['docs/ec2.md']
    layout = Path('modules/terraform/nixos-ec2/layout.tf').read_text()
    patroni = int(one(r'range\(local.patroni \? (\d+) : 0\)', layout))
    minimum = one(r'pool.count >= (\d+)', layout)
    maximum = one(r'worker.count <= (\d+)', layout)
    limits = f'{minimum}–{maximum}'
    require(readme, f'configurable to {limits}', 'worker limits')
    engine = scalar('engine_version', Path('modules/terraform/postgres/main.tf').read_text())
    for profile in ('nixos-ha', 'managed-ec2', 'eks-fleet'):
        path = Path('examples') / profile
        guide = pages[str(path / 'README.md')]
        row = one(rf'^\| .*\(examples/{profile}/README.md\).*', readme)
        fresh = (path / 'example.tfvars').read_text()
        config = (path / 'main.tf').read_text()
        if scalar('shared_evaluation', fresh) is not True or default('shared_evaluation', config) is not False:
            raise ValueError(f'{profile}: expected fresh shared and implicit paired routing')
        require(guide if profile == 'eks-fleet' else ec2, '`shared_evaluation = true`', profile)
        if profile != 'nixos-ha':
            for text in (guide, row):
                if set(re.findall(r'\bRDS PostgreSQL\b\s*(\d+(?:\.\d+)*)?', text)) != {engine}:
                    raise ValueError(f'{profile}: expected RDS PostgreSQL {engine} throughout')
        if profile == 'eks-fleet':
            check_eks(row, guide, fresh, config)
            continue

        counts, disk = {}, 0
        for role in ('control', 'evaluator', 'worker'):
            spec = one(rf'^\s+{role}\s*=\s*{{([^}}]+)}}', fresh)
            counts[role] = scalar('count', spec)
            disk += counts[role] * scalar('disk_gib', spec)
            require(ec2, f'| `{role}` | {counts[role]} |', f'{profile} {role} count')
        require(ec2, f'{disk} GiB', f'{profile} disk budget')
        require(guide, '`static_fleet = null`', f'{profile} legacy layout')
        require(guide, f'Choose {limits}', f'{profile} worker limits')
        require(ec2, f'`worker` | {counts["worker"]} | {limits} |', 'EC2 worker limits')
        require(guide, f'{word(counts["control"])} controllers', profile)
        require(guide, f'{word(counts["evaluator"])} evaluator listeners', profile)
        require(row, f'{word(counts["worker"])} workers', profile)
        total = sum(counts.values())
        if profile == 'nixos-ha':
            require(row, f'{total + patroni} EC2 machines', profile)
            require(row, f'{word(counts["control"])} controllers', profile)
            require(row, f'{word(counts["evaluator"])} evaluator listeners', profile)
            require(guide, f'{word(total + patroni)} EC2 machines', profile)
            require(guide, f'{word(counts["worker"])} independent workers', 'NixOS workers')
        else:
            require(row, f'{word(total)} application instances', profile)
            require(row, f'{word(total - counts["worker"])} controller/evaluator machines', profile)
            require(guide, f'{word(total)} NixOS machines', profile)
            warm = default('warm_workers', config)
            if warm != scalar('warm_workers', fresh):
                raise ValueError('managed-ec2 warm_workers default differs from example')
            claim = one(r'`warm_workers = (\d+)` keeps (\w+) workers? up when idle', guide)
            if claim != (str(warm), word(warm)):
                raise ValueError(f'stale warm_workers claim: {claim}')
            require(row, f'keep {word(warm)} warm by default', 'warm_workers')


def check_eks(readme, guide, fresh, config):
    state = one(r'^\s*STATE_DIR="([^"\n]+)"', APPS)
    require(guide, f'default is `{state}`', 'EKS operator directory')
    service = default('service_instance_type', config)
    require(guide, f'On-Demand `{service}` service nodes', 'fixed EKS profile')
    if default('manage_metrics_server', config) or default('control_cpu_targets', config) is not None:
        raise ValueError('implicit EKS profile is not fixed')
    for name in ('service_instance_type', 'control_cpu_targets', 'manage_metrics_server'):
        setting = one(rf'^{name}\s*=\s*(.+)$', fresh)
        if one(rf'^{name}\s*=\s*(.+)$', guide) != setting:
            raise ValueError(f'stale elastic EKS setting: {name}')
    overlay = Path('examples/eks-fleet/control-scaling.nix').read_text()
    replicas = int(one(r'listener && !scaled\) { replicas = (\d+);', overlay))
    if replicas != int(one(r'minReplicas = (\d+);', overlay)) or default('listener_cpu_targets', config) is not None:
        raise ValueError('expected fixed listeners unless growth enabled')
    require(guide, f'By default both evaluator pools stay at {word(replicas)}', 'elastic listeners')
    for role, target in re.findall(r'([\w-]+) = (\d+)', one(r'^control_cpu_targets\s*= (.*)', fresh)):
        require(one(rf'^\| `{role}` .*', guide), f'| {target}%', f'{role} CPU target')
    slots, maximum, idle = {}, {}, 0
    for name, kind in [('steady', 'ON_DEMAND'), ('burst', 'SPOT')]:
        body = one(rf'^  {name} = {{([^}}]+)}}', fresh)
        if scalar('capacity_type', body) != kind:
            raise ValueError(f'wrong EKS capacity type: {name}')
        slots[name] = scalar('worker_slots', body)
        maximum[name] = scalar('max_nodes', body)
        idle += max(scalar('min_nodes', body), scalar('warm_workers', body))
        require(guide, f'{word(slots[name])} `{name}`', 'EKS worker slots')
    require(readme, f"{word(sum(slots.values()))} logical slots ({word(slots['steady'])} On-Demand, "
                    f"{word(slots['burst'])} Spot), {word(idle)} warm", 'EKS capacity')
    require(guide, 'all cold at idle' if idle == 0 else f'{word(idle)} warm at idle', 'EKS idle capacity')
    disk = default('execution_disk_gib', config)
    require(guide, f'{disk} GiB default', 'EKS disk')
    require(guide, f"{maximum['steady']} On-Demand + {maximum['burst']} Spot instances and "
                   f'{sum(maximum.values()) * disk} GiB', 'EKS builder budget')
