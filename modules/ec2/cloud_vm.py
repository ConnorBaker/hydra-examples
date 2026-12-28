"""Native VM observations and one-shot power requests for the grouped operator.

Use trusted, non-interactive az/gcloud profiles for the public clouds. Exclude
concurrent management (including rename, delete/recreate, disk or image swaps
and automatic power actions): neither provider's power API accepts a VM-ID
precondition. Resource paths pin attachments, not disk/image incarnations;
independently retain and verify those identities. No state here proves loss.
"""
import ipaddress
import os
import re
import subprocess

from host_identity import IDENTITY, PROJECT, UUID
from static_operator import decode, require


ARM = 'https://management.azure.com'
COMPUTE = 'https://compute.googleapis.com/compute/v1/'
NAME = r'[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?'
GROUP = rf'/subscriptions/({UUID})/resourceGroups/[a-z0-9_()-][a-z0-9_.()-]*/providers/'
ARM_NAME = r'[a-z0-9_][a-z0-9_.-]*'
PRIVATE = tuple(map(ipaddress.ip_network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')))


def validate(inventory):
    # Also used by replicas reading a protected summary directly, not via Nix.
    require(inventory['provider'] in ('azure', 'gcp') and inventory['profile'] in ('nixos-ha', 'managed')
            and bool(inventory['databases']) == (inventory['profile'] == 'nixos-ha'), 'invalid VM fleet')
    azure = inventory['provider'] == 'azure'
    account, region = inventory['account'], inventory['region']
    owner, location, identity = IDENTITY[inventory['provider']]
    require(re.fullmatch(owner, account) and re.fullmatch(location, region), 'invalid VM owner or region')
    image = GROUP + r'Microsoft\.Compute/images/' + ARM_NAME if azure else rf'projects/{PROJECT}/global/images/{NAME}'
    require(re.fullmatch(image, inventory['image'], (re.I | re.ASCII) if azure else 0), 'invalid pinned image')
    nodes = inventory['hosts'] | inventory['databases']
    require(len(nodes) == len(inventory['hosts']) + len(inventory['databases']), 'ambiguous VM name')
    for key in ('ip', 'resource', 'instance_id', 'root_volume'):
        values = [h[key] for h in nodes.values()]
        require(all(isinstance(v, str) and v for v in values), 'invalid VM ' + key)
        if azure and key == 'root_volume':
            values = [v.rsplit('/', 1)[-1] for v in values]
        require(len(set(map(str.lower, values))) == len(values), 'duplicate VM ' + key)
    for node in nodes.values():
        require(re.fullmatch(identity, node['instance_id']), 'invalid VM identity')
        ip = ipaddress.IPv4Address(node['ip'])
        require(str(ip) == node['ip'] and any(ip in subnet for subnet in PRIVATE), 'expected private IPv4')
        if azure:
            vm = re.fullmatch(GROUP + r'Microsoft\.Compute/virtualMachines/' + ARM_NAME, node['resource'], re.I | re.ASCII)
            require(vm and vm[1].lower() == account and re.fullmatch('[1-9]', node['az']), 'invalid Azure VM identity')
            disk = rf'(?:{GROUP}Microsoft\.Compute/disks/)?{ARM_NAME}'
            require(re.fullmatch(disk, node['root_volume'], re.I | re.ASCII), 'invalid Azure OS disk')
        else:
            require(re.fullmatch(NAME, node['resource']) and re.fullmatch(NAME, node['root_volume'])
                    and re.fullmatch(region + '-[a-z]', node['az']), 'invalid GCE identity')


def _az(account, resource, *, post=False, nic=False):
    # Use raw ARM fields (including the machine-readable power code), not
    # localized `az vm show -d` display strings. POST returns 200/202, no body.
    url = ARM + resource + '?api-version=' + ('2024-05-01' if nic else '2024-11-01')
    if not (post or nic):
        url += '&$expand=instanceView'
    output = subprocess.check_output(['az', 'rest', '--method', 'post' if post else 'get', '--url', url,
                                      '--subscription', account, '--output', 'json', '--only-show-errors'],
                                     stdin=subprocess.DEVNULL, text=True, timeout=45)
    if post:
        require(not output.strip(), 'uncertain Azure response; observe only')
        return
    return decode(output)


def _azure(inventory, node):
    resource = node['resource']
    vm = _az(inventory['account'], resource)
    props = vm['properties']
    storage = props['storageProfile']
    root = storage['osDisk']
    disk = root['managedDisk']['id']
    group = resource.lower().split('/providers/')[0] + '/providers/'
    require(vm['id'].lower() == resource.lower() and props['vmId'].lower() == node['instance_id']
            and vm['location'] == inventory['region'] and vm['zones'] == [node['az']]
            and storage['imageReference']['id'].lower() == inventory['image'].lower()
            and root['createOption'] == 'FromImage' and not root.get('diffDiskSettings')
            and disk.lower() == group + 'microsoft.compute/disks/' + root['name'].lower()
            and node['root_volume'].lower() in (root['name'].lower(), disk.lower()), 'unexpected Azure VM or OS disk')
    [interface] = props['networkProfile']['networkInterfaces']
    nic_id = interface['id']
    require(re.fullmatch(re.escape(group) + r'microsoft\.network/networkinterfaces/' + ARM_NAME, nic_id.lower()),
            'unexpected Azure NIC')
    nic = _az(inventory['account'], nic_id, nic=True)
    [config] = nic['properties']['ipConfigurations']
    ip = config['properties']
    require(nic['id'].lower() == nic_id.lower() and nic['properties']['virtualMachine']['id'].lower() == resource.lower()
            and ip['privateIPAddress'] == node['ip'] and ip['privateIPAllocationMethod'] == 'Static'
            and not ip.get('publicIPAddress'), 'unexpected Azure VM address')
    [code] = [s['code'] for s in props['instanceView']['statuses'] if s['code'].startswith('PowerState/')]
    if props['provisioningState'] == 'Updating':
        return 'updating'
    require(props['provisioningState'] == 'Succeeded', 'Azure VM not provisioned')
    # Stopped (allocated) is NOT a completed deallocation.
    return {'PowerState/running': 'running', 'PowerState/deallocated': 'stopped',
            'PowerState/stopped': 'allocated', 'PowerState/starting': 'pending',
            'PowerState/deallocating': 'stopping', 'PowerState/stopping': 'stopping'}[code]


def _gcloud(inventory, node, *args):
    return decode(subprocess.check_output(
        ['gcloud', 'compute', *args, '--zone', node['az'], '--project', inventory['account'], '--quiet', '--format=json'],
        stdin=subprocess.DEVNULL, text=True, timeout=45,
        env=dict(os.environ, CLOUDSDK_API_ENDPOINT_OVERRIDES_COMPUTE=COMPUTE)))


def _link(url, path):
    return url in (path, COMPUTE + path, 'https://www.googleapis.com/compute/v1/' + path)


def _zone(inventory, node):
    return f"projects/{inventory['account']}/zones/{node['az']}"


def instance(inventory, node):
    if inventory['provider'] == 'azure':
        return _azure(inventory, node)
    require(inventory['provider'] == 'gcp', 'invalid VM provider')
    zone = _zone(inventory, node)
    name, volume = node['resource'], node['root_volume']
    vm = _gcloud(inventory, node, 'instances', 'describe', name)
    [nic] = vm['networkInterfaces']
    [boot] = [d for d in vm['disks'] if d['boot'] is True]
    require(vm['id'] == node['instance_id'] and vm['name'] == name and _link(vm['zone'], zone)
            and _link(vm['selfLink'], zone + '/instances/' + name) and nic['networkIP'] == node['ip']
            and not nic.get('accessConfigs') and not nic.get('ipv6AccessConfigs')
            and boot['type'] == 'PERSISTENT' and boot['mode'] == 'READ_WRITE'
            and _link(boot['source'], zone + '/disks/' + volume),
            'unexpected GCE VM or boot disk')
    # initializeParams is an input, not proof of the attached disk's image.
    disk = _gcloud(inventory, node, 'disks', 'describe', volume)
    [user] = disk['users']
    require(disk['name'] == volume and _link(disk['selfLink'], zone + '/disks/' + volume)
            and _link(user, zone + '/instances/' + name) and _link(disk['sourceImage'], inventory['image'])
            and disk['status'] == 'READY', 'unexpected GCE disk or image')
    # GCE TERMINATED means stopped; the VM still exists and can restart.
    return {'RUNNING': 'running', 'TERMINATED': 'stopped', 'PROVISIONING': 'pending', 'STAGING': 'pending',
            'PENDING_STOP': 'stopping', 'STOPPING': 'stopping'}[vm['status']]


def power(inventory, node, action):
    """Exactly one CLI invocation AFTER durable intent. Never infer resulting state."""
    require(inventory['provider'] in ('azure', 'gcp') and inventory['profile'] == 'managed'
            and action in ('start', 'stop') and node['role'] == 'worker', 'invalid power request')
    if inventory['provider'] == 'azure':
        verb = 'deallocate' if action == 'stop' else 'start'
        return _az(inventory['account'], node['resource'] + '/' + verb, post=True)
    [op] = _gcloud(inventory, node, 'instances', action, node['resource'], '--async')
    require(op['targetId'] == node['instance_id'] and op['operationType'] == action
            and _link(op['targetLink'], _zone(inventory, node) + '/instances/' + node['resource'])
            and op['status'] in ('PENDING', 'RUNNING', 'DONE') and not op.get('error') and not op.get('httpErrorStatusCode'),
            'uncertain GCE response; observe only')
