"""Safety controls at the provider, queue and gateway boundaries. No provider calls."""
import io
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, call, patch

import distributed as d
import ec2_boot
import grouped
import ingress
import observer
from static_operator import DATABASES, empty_progress, progress_witness


WIRE = 'b' * 64
ACTOR = '1' * 32
TRIGGER = 'v2-' + WIRE + '-build_1'
BASE = '/api/v1/jobsets/demo'


class Ingress(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from aiohttp.test_utils import TestClient, TestServer
        self.app = await self.enterAsyncContext(TestClient(TestServer(ingress.guard(WIRE))))
        self.post = BASE + '/a/trigger'
        self.lookup = self.post + '/lookup'
        self.message = dict(triggerId=TRIGGER, force=False)
        self.conn = Mock()
        self.conn.getresponse.return_value.status = 200
        self.conn.getresponse.return_value.read.return_value = b'{"ok":true}'
        self.client = self.enterContext(patch.object(ingress.http.client, 'HTTPConnection', return_value=self.conn))

    async def request(self, path, body, status=400, verb='POST', **changes):
        from yarl import URL
        headers = {'Content-Type': 'application/json'} | changes.pop('headers', {})
        async with self.app.request(verb, URL(path, encoded=True), data=body, headers=headers,
                                    allow_redirects=False, **changes) as reply:
            self.assertEqual(reply.status, status, (path, await reply.text()))

    async def test_only_local_history_and_exact_routes(self):
        good = json.dumps(self.message).encode()
        for path in (self.post, self.lookup):
            for data in [dict(triggerId=TRIGGER), dict(self.message, force=0), dict(self.message, force='false'),
                         dict(self.message, lane='a'), dict(self.message, epoch='21'), dict(self.message, runId=1),
                         *[dict(self.message, triggerId=v) for v in ['old', TRIGGER.upper(), TRIGGER + 'x' * 33,
                            'v2-' + WIRE + '-', 'v2-' + 'c' * 64 + '-other', 1]]]:
                await self.request(path, json.dumps(data).encode())
            for bad in (b'[', good[:-1] + b',"force":true}', b'\xff', b' ' * 1025):
                await self.request(path, bad)
            await self.request(path, good, chunked=True)
            await self.request(path + '?lane=b', good)
            await self.request(path.replace('/a/', '/%61/'), good)
            for headers in [{'Content-Encoding': 'gzip'}, {'Content-Type': 'text/plain'}]:
                await self.request(path, good, headers=headers)
            await self.request(path, b'', 404, 'GET')
            await self.request(path + '/', good, 404)
            await self.request(path.replace('/a/', '/c/'), good, 404)
        # An incomplete body never reaches the gateway.
        import asyncio
        reader, writer = await asyncio.open_connection(self.app.host, self.app.port)
        writer.write(f'POST {self.post} HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n'
                     'Content-Length: 777\r\n\r\n'.encode() + good)
        writer.write_eof()
        await asyncio.wait_for(reader.read(), 8)
        writer.close()
        await writer.wait_closed()
        for path in [self.post + '/restart', self.lookup + '/lookup', BASE + '/a/runs', '/api/v1/ready']:
            await self.request(path, good, 404)
        self.client.assert_not_called()
        self.conn.getresponse.return_value.status = 202
        await self.request(self.post, good, 202)
        self.client.assert_called_once_with('127.0.0.1', 8080, timeout=7)
        self.conn.request.assert_called_once_with('POST', self.post, good, {'Content-Type': 'application/json'})
        self.conn.getresponse.return_value.status = 200
        for lane in 'ab':
            path = BASE + '/' + lane + '/trigger/lookup'
            body = json.dumps(dict(self.message, force=lane == 'b'), separators=(',', ':')).encode()
            await self.request(path, body, 200)
            self.conn.request.assert_called_with('POST', path, body, {'Content-Type': 'application/json'})
        await self.request(BASE + '/b/runs/23456/1001', b'', 200, 'GET')
        await self.request('/api/v1/ready', b'', 200, 'GET')

    async def test_refusals_and_ambiguous_replies_never_retried(self):
        good = json.dumps(self.message).encode()
        response = self.conn.getresponse.return_value
        for path, wrong in [(self.post, 200), (self.lookup, 202)]:
            for status in (wrong, 307, 400, 404, 409, 503):
                self.conn.request.reset_mock()
                response.status = status
                await self.request(path, good, status if status >= 400 else 502)
                self.conn.request.assert_called_once()
        response.status = 200
        for error in (TimeoutError(), ingress.http.client.IncompleteRead(b'{"ok":true}')):
            self.conn.request.reset_mock()
            response.read.side_effect = error
            await self.request(self.lookup, good, 502)
            self.conn.request.assert_called_once()
        self.conn.request.reset_mock()
        self.conn.request.side_effect = TimeoutError()
        await self.request(self.post, good, 502)
        self.conn.request.assert_called_once()


class Delivery(unittest.TestCase):
    @patch.dict(os.environ, FLEET_HISTORY=WIRE, JOBSETS='https://demo.invalid' + BASE)
    @patch.object(grouped.OPENER, 'open')
    def test_batch_refuses_unknown_ids_and_preserves_exact_retry(self, send):
        self.message = dict(triggerId=TRIGGER, force=False)

        def record(i, **changes):
            return dict(messageId=i, body=json.dumps(dict(self.message, lane='b') | changes))

        class Response(io.BytesIO):
            status = 202
            headers = ingress.http.client.HTTPMessage()

        def receipt(run_id):
            body = dict(runId=run_id, epoch='21', durable=True, accepted=True, replayed=True)
            return Response(json.dumps(body).encode())

        send.side_effect = [TimeoutError(), receipt(1), receipt(1001)]
        bad = [record('wrong', triggerId='old'), record('lane', lane='hello'), record('force', force='true'),
               record('other', triggerId=TRIGGER.replace('b', 'c')), record('extra', url='x')]
        for batch in (bad[:3], bad[3:]):
            failed = [dict(itemIdentifier=r['messageId']) for r in batch]
            self.assertEqual(grouped.handler(dict(Records=batch), None)['batchItemFailures'], failed)
        send.assert_not_called()
        duplicate = dict(messageId='duplicate', body='{"lane":"b",' + record('x')['body'][1:])
        event = dict(Records=[record('lost'), duplicate, record('done', lane='a')])
        failed = grouped.handler(event, None)['batchItemFailures']
        self.assertEqual(failed, [dict(itemIdentifier=r['messageId']) for r in event['Records'][:-1]])
        self.assertEqual(grouped.handler(dict(Records=[record('lost')]), None)['batchItemFailures'], [])
        self.assertEqual(send.call_count, 3)
        for delivery, lane in zip(send.call_args_list, 'bab', strict=True):
            request = delivery.args[0]
            self.assertEqual(request.full_url, 'https://demo.invalid' + BASE + '/' + lane + '/trigger')
            self.assertEqual(json.loads(request.data), self.message)
        with self.assertRaises(ValueError):
            grouped.deliver(record('off'), BASE, 'inactive')


class Installer(unittest.TestCase):
    def test_only_unused_disk_permitted(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        def status():
            return subprocess.run(['sh', '-c', ec2_boot.fresh_disk(root)]).returncode
        self.assertEqual(status(), 0)
        for name in ('execution', 'staging', 'hydra-fleet-install', 'patroni', 'postgresql', 'etcd', 'hydra-secrets', 'hydra-cloud'):
            entry = root / name
            entry.mkdir()
            self.assertEqual(status(), 1)
            entry.rmdir()
            entry.symlink_to(root / 'missing')
            self.assertEqual(status(), 1)
            entry.unlink()
        self.assertEqual(status(), 0)


def instance_description(target, owner, zone):
    disk = dict(VolumeId='vol-1', Status='attached')
    vm = dict(InstanceId=target, PrivateIpAddress='10.42.0.60', ImageId='ami-1', RootDeviceType='ebs',
              RootDeviceName='/root', Placement=dict(AvailabilityZone=zone), MetadataOptions=dict(HttpTokens='required'),
              BlockDeviceMappings=[dict(Ebs=disk, DeviceName='/root')], State=dict(Name='running'))
    return disk, vm, dict(OwnerId=owner, Instances=[vm])


SUBSCRIPTION = '12345678-1234-1234-1234-123456789abc'
GROUP = f'/subscriptions/{SUBSCRIPTION}/resourceGroups/site/providers/'
AZURE = dict(provider='azure', region='eastus2', account=SUBSCRIPTION, image=GROUP + 'Microsoft.Compute/images/nixos',
             cache=dict(writer='aaaaaaaa-1111-2222-3333-bbbbbbbbbbbb', reader='bbbbbbbb-1111-2222-3333-aaaaaaaaaaaa'))
GCP = dict(provider='gcp', region='us-central1', account='test-project', image='projects/test-project/global/images/nixos',
           cache=dict(writer='writer@test-project.iam.gserviceaccount.com', reader='reader@test-project.iam.gserviceaccount.com'))
ARM = 'https://management.azure.com'
GCE = 'https://www.googleapis.com/compute/v1/'
ZONE = GCE + 'projects/test-project/zones/us-central1-a'


def native(provider, role='worker'):
    if provider['provider'] == 'azure':
        return dict(role=role, az='2', ip='10.11.0.42', resource=GROUP + 'Microsoft.Compute/virtualMachines/site-1',
                    instance_id='11112222-3333-4444-5555-666677778888', root_volume='site-disk',
                    disk_id='dddddddd-3333-4444-5555-666677778888')
    return dict(role=role, az='us-central1-a', ip='10.11.0.42', resource='site-1',
                instance_id='12345678901234567890', root_volume='site-disk', disk_id='12345678901234567891',
                source_image_id='12345678901234567892')


class Native(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ('identity', 'known_hosts', 'expected-account'):
            (self.state / name).touch(mode=0o600)
        self.cli = self.enterContext(patch.object(subprocess, 'check_output'))

    def fleet(self, provider, *, worker=False, **changes):
        (self.state / 'expected-account').write_text(provider['account'])
        ctl = native(provider, 'control') | changes
        hosts = {'ctl': ctl}
        pins = '10.11.0.42 ssh-ed25519 pin'
        if worker:
            hosts['worker'] = native(provider)
            ctl.update(ip='10.11.0.41', resource=ctl['resource'] + '-ctl', root_volume='site-ctl',
                       instance_id=ctl['instance_id'][:-1] + '2', disk_id=ctl['disk_id'][:-1] + '3')
            pins += '\n10.11.0.41 ssh-ed25519 ctl'
        (self.state / 'known_hosts').write_text(pins)
        inventory = dict(provider, profile='managed', databases={}, hosts=hosts, warm_workers=1,
                         writer='writer.test', endpoints={}, staging={})
        return d.Fleet(inventory, self.state)

    def observe(self, resources):
        self.cli.reset_mock()
        self.cli.side_effect = list(map(json.dumps, resources))

    def assert_reads_only(self):
        for req in self.cli.call_args_list:
            args = req.args[0]
            self.assertEqual(args[3], 'get' if args[0] == 'az' else 'describe')

    def reject_drift(self, fleet, resources, alterations):
        for obj, change in alterations:
            with self.subTest(change=change), patch.dict(obj, change), patch.object(fleet, 'run') as remote:
                self.observe(resources)
                with self.assertRaises((SystemExit, ValueError, KeyError)):
                    fleet.describe('ctl')
                remote.assert_not_called()
                self.assert_reads_only()

    def check_worker(self, provider, resources, alterations):
        from host_identity import machine
        fleet = self.fleet(provider, worker=True)
        self.observe(resources)
        self.assertEqual(fleet.instance('worker'), 'running')
        pins = machine(fleet.inventory, 'worker', fleet.owner)
        self.assertEqual(pins['disk_id'], native(provider)['disk_id'])
        self.assertEqual(pins['cache_writer'], provider['cache']['writer'])
        if provider == GCP:
            self.assertEqual(pins['source_image_id'], native(provider)['source_image_id'])
        policy = dict(wireHistory=WIRE, members=[dict(host='worker')])
        with patch.object(fleet, 'checked', return_value=policy), patch.object(fleet.operator, 'capture_admissions') as admit:
            ctrl = d.Capacity(fleet, Mock())
            for obj, change in alterations:
                with self.subTest(change=change), patch.dict(obj, change):
                    self.observe(resources)
                    with self.assertRaises(SystemExit):
                        ctrl.power('worker', 'stop')
                    ctrl.journal.save.assert_not_called()
                    self.assert_reads_only()
                    self.observe(resources)
                    with self.assertRaises(SystemExit):
                        fleet.admissions()
                    admit.assert_not_called()
                    self.assert_reads_only()

    def test_matching_deletion_and_held_route_required(self):
        slot = dict(host='worker', port=20070, claimant='19')
        active = dict(slot, held=False, action='keepServing', admitted=ACTOR, directoryWorker=ACTOR,
                      directoryRevision=1, directoryMatches=True, live=ACTOR, routeReachable=True)
        first = dict(status='ok', mode='inspect', pool='p', scope='s', history='h', wireHistory=WIRE, members=[active])
        lost = dict(active, held=True, live=None, routeReachable=False, action='keepHeld')
        uid = '11111111-2222-3333-4444-555555555555'
        for provider in (AZURE, GCP):
            fleet = self.fleet(provider, worker=True)
            pins = d.machine(fleet.inventory, 'worker', fleet.owner)
            binding = dict(pins, claimant='19', invocation=ACTOR, admission=first)
            if provider == GCP:
                entry = dict(name='operation-12', selfLink=ZONE + '/operations/operation-12',
                             operationType='delete', status='DONE', targetLink=ZONE + '/instances/site-1',
                             targetId=pins['instanceId'], endTime='2026-12-27T12:13:14Z')
                bad = [entry | change for change in [dict(targetId='1'), dict(operationType='stop'),
                       dict(status='TERMINATED'), dict(error={}), dict(httpErrorStatusCode=404),
                       dict(targetLink='other'), dict(selfLink='other'), dict(status='RUNNING')]]
            else:
                before = dict(id=pins['resource'], vmId=pins['instanceId'], diskId=pins['disk_id'], clientRequestId=uid)
                event = dict(resourceId=pins['resource'], subscriptionId=SUBSCRIPTION, eventDataId=uid,
                             eventTimestamp='2026-12-27T12:13:14Z', httpRequest=dict(clientRequestId=uid),
                             operationName=dict(value='Microsoft.Compute/virtualMachines/delete'),
                             status=dict(value='Succeeded'), subStatus=dict(value='OK'))
                entry = dict(before=before, event=event)
                bad = [dict(before=before | change, event=event) for change in
                       (dict(vmId=uid), dict(diskId=uid), dict(clientRequestId=SUBSCRIPTION))]
                bad += [dict(before=before, event=event | change) for change in
                        (dict(status=dict(value='Failed')), dict(subStatus=dict(value='Accepted')),
                         dict(subStatus=dict(value='NoContent')), dict(resourceId='other'),
                         dict(operationName=dict(value='Microsoft.Compute/virtualMachines/deallocate/action')))]
            with patch.object(fleet, 'select'), patch.object(fleet, 'checked', return_value=first), \
                    patch.object(fleet.operator, 'inspect', return_value=dict(first, members=[lost])) as inspect:
                self.assertEqual(fleet.check_loss(binding, entry)['instanceId'], pins['instanceId'])
                for evidence in bad:
                    with self.subTest(evidence=evidence), self.assertRaises(SystemExit):
                        fleet.check_loss(binding, evidence)
                with self.assertRaisesRegex(SystemExit, 'disk binding'):
                    fleet.check_loss(dict(binding, disk_id='other'), entry)
                with patch.object(fleet, 'checked', return_value=dict(first, scope='other')), \
                        self.assertRaisesRegex(SystemExit, 'worker policy'):
                    fleet.check_loss(binding, entry)
                inspect.return_value = dict(first, members=[dict(lost, directoryRevision=2)])
                with self.assertRaisesRegex(ValueError, 'route or revision'):
                    fleet.check_loss(binding, entry)
        self.cli.assert_not_called()

    def test_azure_identity_uses_arm_model_and_nic(self):
        fleet = self.fleet(AZURE)
        resource = native(AZURE)['resource']
        nic_id = GROUP + 'Microsoft.Network/networkInterfaces/site-nic'
        disk = dict(name='site-disk', createOption='FromImage', managedDisk=dict(id=GROUP + 'Microsoft.Compute/disks/site-disk'))
        storage = dict(osDisk=disk, imageReference=dict(id=AZURE['image']))
        vm = dict(vmId=native(AZURE)['instance_id'], provisioningState='Succeeded',
                  networkProfile=dict(networkInterfaces=[dict(id=nic_id)]),
                  storageProfile=storage, instanceView=dict(statuses=[dict(code='PowerState/running')]))
        model = dict(id=resource, properties=vm, location='eastus2', zones=['2'])
        ip = dict(privateIPAddress='10.11.0.42', privateIPAllocationMethod='Static')
        nic = dict(id=nic_id, properties=dict(virtualMachine=dict(id=resource), ipConfigurations=[dict(properties=ip)]))
        managed = dict(id=disk['managedDisk']['id'], managedBy=resource, properties=dict(uniqueId=native(AZURE)['disk_id']))
        resources = [model, managed, nic]
        writer = dict(clientId=AZURE['cache']['writer'])
        identity = dict(type='UserAssigned', userAssignedIdentities={'writer': writer})
        self.observe(resources)
        self.assertEqual(fleet.instance('ctl'), 'running')
        for req, path in zip(self.cli.call_args_list, [resource + '?api-version=2024-11-01&$expand=instanceView',
                                                       managed['id'] + '?api-version=2024-03-02',
                                                       nic_id + '?api-version=2024-05-01'], strict=True):
            self.assertEqual(req.args[0], ['az', 'rest', '--method', 'get', '--url', ARM + path,
                                           '--subscription', SUBSCRIPTION, '--output', 'json', '--only-show-errors'])
        self.reject_drift(fleet, resources, [
            (model, dict(identity=identity)), (model, dict(identity=dict(type='SystemAssigned'))),
            (storage, dict(dataDisks=[{}])), (managed, dict(id='peer')), (managed, dict(managedBy='peer')),
            (managed, dict(managedByExtended=['peer'])), (managed['properties'], dict(uniqueId=SUBSCRIPTION)),
            (model, dict(id=resource.replace(SUBSCRIPTION, 'foreign'))), (model, dict(location='westus')),
            (model, dict(zones=['1'])), (vm, dict(vmId=SUBSCRIPTION)), (storage, dict(imageReference=dict(id='other'))),
            (vm, dict(provisioningState='Failed')), (disk, dict(createOption='Attach')),
            (disk, dict(managedDisk=dict(id='other'))), (disk, dict(diffDiskSettings=dict(option='Local'))),
            (vm, dict(networkProfile=dict(networkInterfaces=[dict(id=nic_id + '?other')]))),
            (ip, dict(privateIPAddress='10.11.0.43')), (ip, dict(publicIPAddress=dict(id='public'))),
            (nic['properties'], dict(virtualMachine=dict(id='peer'))),
            (vm, dict(instanceView=dict(statuses=[dict(code='PowerState/running')] * 2)))])
        for state, expected in [('stopped', 'allocated'), ('deallocating', 'stopping'), ('deallocated', 'stopped')]:
            vm['instanceView']['statuses'] = [dict(code='PowerState/' + state)]
            self.observe(resources)
            self.assertEqual(fleet.instance('ctl'), expected)
        vm['instanceView']['statuses'] = [dict(code='PowerState/running')]
        model['identity'] = identity
        self.check_worker(AZURE, resources, [
            (model, dict(identity=None)), (identity, dict(type='SystemAssigned, UserAssigned')),
            (identity, dict(principalId=SUBSCRIPTION)),
            (writer, dict(clientId=AZURE['cache']['reader'])), (identity['userAssignedIdentities'], dict(extra=writer)),
            (managed['properties'], dict(uniqueId=SUBSCRIPTION))])

    def test_gcp_identity_includes_actual_boot_disk(self):
        fleet = self.fleet(GCP)
        self.assertTrue(fleet.managed)
        nic = dict(networkIP='10.11.0.42')
        boot = dict(boot=True, type='PERSISTENT', mode='READ_WRITE', source=ZONE + '/disks/site-disk')
        model = dict(id=native(GCP)['instance_id'], name='site-1', selfLink=ZONE + '/instances/site-1', zone=ZONE,
                     status='TERMINATED', networkInterfaces=[nic], disks=[boot])
        disk = dict(name='site-disk', status='READY', selfLink=boot['source'], users=[model['selfLink']],
                    sourceImage=GCE + GCP['image'], id=native(GCP)['disk_id'], sourceImageId=native(GCP)['source_image_id'])
        resources = [model, disk]
        account = dict(email=GCP['cache']['writer'])
        self.observe(resources)
        self.assertEqual(fleet.instance('ctl'), 'stopped')
        for req, kind, name in zip(self.cli.call_args_list, ['instances', 'disks'], ['site-1', 'site-disk'], strict=True):
            self.assertEqual(req.args[0], ['gcloud', 'compute', kind, 'describe', name, '--zone', 'us-central1-a',
                                          '--project', 'test-project', '--quiet', '--format=json'])
        model['status'] = 'RUNNING'
        self.reject_drift(fleet, resources, [
            (model, dict(serviceAccounts=[account])), (model, dict(disks=[boot, dict(boot=False)])),
            (disk, dict(id='42')), (disk, dict(sourceImageId='42')),
            (model, dict(id='42')), (model, dict(name='peer')), (model, dict(zone=ZONE + 'b')),
            (model, dict(selfLink=model['selfLink'].replace('test-project', 'other-project'))),
            (nic, dict(networkIP='10.11.0.43')), (nic, dict(accessConfigs=[{}])), (model, dict(disks=[boot] * 2)),
            (boot, dict(source=boot['source'] + '-other')), (boot, dict(type='SCRATCH')), (boot, dict(mode='READ_ONLY')),
            (disk, dict(users=['other'])), (disk, dict(sourceImage=GCE + GCP['image'] + '-other'))])
        self.observe(resources)
        self.assertEqual(fleet.instance('ctl'), 'running')
        model['serviceAccounts'] = [account]
        self.check_worker(GCP, resources, [
            (model, dict(serviceAccounts=[])), (model, dict(serviceAccounts=[account, account])),
            (account, dict(email=GCP['cache']['reader'])), (disk, dict(id='42')), (disk, dict(sourceImageId='42'))])

    def test_bad_input_before_provider_or_transport(self):
        for provider in (GCP, AZURE):
            fleet = self.fleet(provider)
            for account in ('wrong-owner', provider['account'] + '\n'):
                (self.state / 'expected-account').write_text(account)
                with self.assertRaises(SystemExit):
                    d.Fleet(fleet.inventory, self.state)
            for change in [dict(disk_id='bad'), dict(disk_id=123), dict(instance_id='i-' + 'a' * 17),
                           dict(ip='127.0.0.1'), dict(ip='192.0.2.1'), dict(resource='--project=other'),
                           dict(resource='site-1/other'), dict(az='1;false')]:
                with self.subTest(change=change), self.assertRaises(SystemExit):
                    self.fleet(provider, **change)
            host = fleet.inventory['hosts']['ctl']
            for key in ('disk_id', 'source_image_id') if provider == GCP else ('disk_id',):
                with self.subTest(key=key), patch.dict(host), self.assertRaisesRegex(SystemExit, 'invalid VM ' + key):
                    del host[key]
                    d.cloud_vm.validate(fleet.inventory)
            for bad in ({}, dict(provider['cache'], reader=provider['cache']['writer'])):
                with self.assertRaisesRegex(SystemExit, 'invalid cache writer'):
                    self.fleet(dict(provider, cache=bad))
            with self.assertRaisesRegex(SystemExit, 'host pins'):
                self.fleet(provider, ip='10.11.0.43')
            with self.assertRaisesRegex(SystemExit, 'invalid VM fleet'):
                self.fleet(dict(provider, provider='unknown'))
        for bad in ('0', '012', '18446744073709551616', 17):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                self.fleet(GCP, source_image_id=bad)
        self.cli.assert_not_called()

    def test_replicas_refuse_conflicting_pins_across_roles(self):
        for provider in (GCP, AZURE):
            fleet = self.fleet(provider, worker=True)
            ctl = fleet.inventory['hosts']['ctl']
            with patch.dict(ctl, disk_id=native(provider)['disk_id']), self.assertRaisesRegex(SystemExit, 'duplicate'):
                d.cloud_vm.validate(fleet.inventory)
            if provider == GCP:
                with patch.dict(ctl, source_image_id='42'), self.assertRaisesRegex(SystemExit, 'source image'):
                    d.cloud_vm.validate(fleet.inventory)
        self.cli.assert_not_called()

    def test_no_automatic_power_outside_managed_workers(self):
        for provider in (GCP, AZURE):
            for profile, role in [('nixos-ha', 'worker'), ('managed', 'control'), ('managed', 'database')]:
                with self.assertRaisesRegex(SystemExit, 'invalid power request'):
                    d.cloud_vm.power(dict(provider, profile=profile), native(provider, role), 'stop')
        self.cli.assert_not_called()

    def test_native_bootstrap_checks_controller_before_admin_login(self):
        fleet = self.fleet(GCP)
        with patch.object(fleet, 'instance', side_effect=SystemExit('replaced')) as check, \
                patch.object(d.Transport, 'bootstrap') as admin, patch.object(observer, 'create_login') as create, \
                self.assertRaisesRegex(SystemExit, 'replaced'):
            fleet.operator.apply('bootstrap')
        check.assert_called_once_with('ctl')
        admin.assert_not_called()
        create.assert_not_called()

    def test_native_readiness_is_pinned_ssh_not_tcp_alone(self):
        fleet = self.fleet(AZURE)
        with patch.object(fleet, 'instance', return_value='running') as read, \
                patch.object(d.socket, 'create_connection') as connect, patch.object(subprocess, 'run') as ssh:
            ssh.return_value.returncode = 0
            self.assertTrue(fleet.connected('ctl'))
            connect.assert_called_once_with(('10.11.0.42', 22), timeout=5)
            args = ssh.call_args.args[0]
            self.assertEqual(args[-2:], ['root@10.11.0.42', 'true'])
            self.assertFalse(any('ProxyCommand' in arg for arg in args))
            self.assertIn('StrictHostKeyChecking=yes', args)
            ssh.return_value.returncode = 255
            with self.assertRaisesRegex(SystemExit, 'failed'):
                fleet.select()
            connect.side_effect = TimeoutError()
            self.assertFalse(fleet.connected('ctl'))
            read.side_effect = SystemExit('changed ID')
            with self.assertRaisesRegex(SystemExit, 'changed ID'):
                fleet.select()
            self.assertEqual(ssh.call_count, 2)
        self.cli.assert_not_called()


class ClosureTransfer(unittest.TestCase):
    dependency = '/nix/store/' + 'b' * 32 + '-runtime'

    def setUp(self):
        self.state = state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = state / 'deployment'
        d.publish(settings, dict(ssh_public_key='ssh-ed25519 synthetic'))
        self.enterContext(patch.dict(os.environ, HYDRA_SETTINGS=str(settings)))
        self.target = target = 'i-' + '1' * 17
        self.closure = closure = '/nix/store/' + 'a' * 32 + '-nixos-system-control1-test'
        node = dict(role='control', ip='10.42.0.60', az='zone', root_volume='vol-1', instance_id=target)
        inventory = dict(hosts={'control1': node}, databases={}, profile='managed-ec2', region='us-east-2',
                         ami='ami-1', endpoints={}, writer='writer.test', cache={}, staging={})
        for name, data in [('identity', 'fixture'), ('expected-account', '123456789012'),
                           ('known_hosts', f'{target} ssh-ed25519 pin')]:
            (state / name).write_text(data)
            (state / name).chmod(0o600)
        self.io = d.Fleet(inventory, state)
        self.disk, self.host, reservation = instance_description(target, self.io.owner, 'zone')
        self.io.provider = Mock(return_value=dict(Reservations=[reservation]))
        descriptor = dict(name='control1', registration='registration-v2', host=node, endpoints={},
                          writer='writer.test', cache={}, staging={})
        self.validity = f'nix-store --check-validity {closure}'
        self.switch = (f'nix-env -p /nix/var/nix/profiles/system --set {closure} && '
                       f'{closure}/bin/switch-to-configuration switch')
        self.io.run = Mock(side_effect=['', '', '', '', closure, json.dumps(descriptor)])
        self.sp = self.enterContext(patch.object(ec2_boot, 'subprocess'))
        self.sp.check_output.side_effect = ['ssh-ed25519 synthetic', closure, f'{self.dependency}\n{closure}\n']
        self.source = self.sp.Popen.return_value.__enter__.return_value
        self.source.returncode = 0
        self.enterContext(patch('sys.stdout', io.StringIO()))

    def assert_stream(self, tx, name, closure, index=0):
        self.assertEqual(self.sp.Popen.call_args_list[index],
                         call(['nix-store', '--export', self.dependency, closure], stdout=self.sp.PIPE))
        args = tx.ssh.command(tx.targets[name], 'nix-store --import >/dev/null', transfer=True)
        self.assertEqual(self.sp.run.call_args_list[index],
                         call(args, cwd=tx.state, stdin=self.source.stdout, check=True, timeout=3600))
        key, build, _ = self.sp.check_output.call_args_list[3 * index:3 * index + 3]
        self.assertEqual(key.args[0][-1], str(tx.state / 'identity'))
        self.assertEqual(build.kwargs['env']['HYDRA_HOST'], name)

    def assert_application_attempt(self, *commands):
        self.sp.Popen.assert_called_once()
        self.assert_stream(self.io, 'control1', self.closure)
        self.sp.run.assert_called_once()
        self.assertEqual(self.io.run.call_args_list,
                         [call('control1', cmd) for cmd in (ec2_boot.fresh_disk(), *commands)])

    def run_install(self, fleet, target):
        argv = ['operator', 'ec2', str(self.state), 'install', target]
        with patch.multiple(d.sys, argv=argv, stdin=io.StringIO('{}')), patch.object(d.os, 'umask'), \
                patch.object(d, 'Fleet', return_value=fleet):
            d.main()

    def test_install_stream_before_revalidation_and_one_switch(self):
        def transfer(*args, **kwargs):
            self.io.provider.assert_called_once_with('describe-instances', self.target)
            self.io.run.assert_called_once_with('control1', ec2_boot.fresh_disk())

        self.sp.run.side_effect = transfer
        self.run_install(self.io, 'control1')
        self.assertEqual(self.io.provider.call_args_list, [call('describe-instances', self.target)] * 2)
        self.assert_application_attempt(self.validity, ec2_boot.fresh_disk(), self.switch,
                                        'readlink -f /run/current-system', 'hydra-fleet-install describe')

    def database(self):
        db = self.state / 'database'
        db.mkdir(mode=0o700)
        self.members = ('db1', 'db2', 'db3')
        self.disks, self.hosts, reservations, nodes = {}, {}, {}, {}
        for i, name in enumerate(self.members, 2):
            target = 'i-' + str(i) * 17
            disk, host, reservation = instance_description(target, self.io.owner, 'zone')
            disk['VolumeId'] = 'vol-' + str(i)
            host['PrivateIpAddress'] = '10.42.0.3' + str(i)
            self.disks[name], self.hosts[name], reservations[target] = disk, host, reservation
            nodes[name] = dict(instance_id=target, ip=host['PrivateIpAddress'], az='zone', root_volume=disk['VolumeId'])
        (db / 'identity').touch(mode=0o600)
        (db / 'known_hosts').write_text(''.join(f'{target} ssh-ed25519 pin{i}\n' for i, target in enumerate(reservations)))
        (db / 'known_hosts').chmod(0o600)
        fleet = d.Fleet(dict(self.io.inventory, profile='nixos-ha', databases=nodes), self.state)
        fleet.provider = lambda _, target: dict(Reservations=[reservations[target]])
        fleet.run = Mock(side_effect=AssertionError('unexpected application transport'))
        fleet.db.run = Mock(return_value='')
        self.closures = {name: self.closure.replace('control1', name) for name in self.members}
        self.sp.check_output.side_effect = [value for closure in self.closures.values() for value in
                                            ('ssh-ed25519 synthetic', closure, f'{self.dependency}\n{closure}\n')]
        self.bundle = self.enterContext(patch.object(ec2_boot, 'database_bundle', return_value=b'bundle'))
        return fleet

    def test_native_ha_rechecks_vm_after_import(self):
        db = self.state / 'database'
        db.mkdir(mode=0o700)
        (db / 'identity').touch(mode=0o600)
        (db / 'known_hosts').write_text('10.11.0.43 ssh-ed25519 other')
        (db / 'known_hosts').chmod(0o600)
        (self.state / 'known_hosts').write_text('10.11.0.42 ssh-ed25519 pin')
        (self.state / 'expected-account').write_text(GCP['account'])
        ctl = native(GCP, 'control')
        node = dict(ctl, role='database', resource='site-db', ip='10.11.0.43', instance_id='1234', disk_id='1235', root_volume='disk-db')
        inventory = dict(GCP, hosts={'control1': ctl}, databases={'db1': node}, profile='nixos-ha')
        fleet = d.Fleet(inventory, self.state)
        self.assertFalse(fleet.managed)
        self.assertEqual(fleet.db.targets, dict(db1='10.11.0.43'))
        with self.assertRaisesRegex(SystemExit, 'power scaling'), fleet.coordinate():
            self.fail('self-managed database cannot use automatic scaling')
        with patch.object(d.cloud_vm, 'instance', side_effect=['running', SystemExit('VM changed')]) as observe, \
                patch.object(fleet.db, 'run') as command, \
                self.assertRaisesRegex(SystemExit, 'VM changed'):
            ec2_boot.stage(fleet, 'db1')
        self.assertEqual(observe.call_args_list, [call(inventory, node)] * 2)
        self.assertEqual(command.call_args_list, [call('db1', ec2_boot.fresh_disk()), call('db1', self.validity)])
        self.sp.Popen.assert_called_once()
        self.sp.run.assert_called_once()
        self.assert_stream(fleet.db, 'db1', self.closure)
        args = self.sp.run.call_args.args[0]
        self.assertEqual(args[-2], 'root@10.11.0.43')
        self.assertFalse(any('ProxyCommand' in arg for arg in args))
        (db / 'known_hosts').write_text('10.11.0.43 ssh-ed25519 pin')
        with self.assertRaisesRegex(SystemExit, 'reused SSH'):
            d.Fleet(inventory, self.state)

    def test_late_voter_failure_blocks_all_writes(self):
        fleet = self.database()
        for resource, change, reason in (
                (self.hosts['db3'], dict(InstanceId=self.target), 'unexpected EC2 host'),
                (self.disks['db3'], dict(VolumeId='vol-other'), 'unexpected EC2 host'),
                (self.hosts['db3'], dict(State=dict(Name='stopped')), 'wrong EC2 state'),
                ({}, {}, 'host key mismatch'), ({}, {}, 'disk no longer fresh')):
            with self.subTest(change=change, reason=reason), patch.dict(resource, change):
                fleet.db.run.side_effect = None if change else ['', '', SystemExit(reason)]
                with self.assertRaisesRegex(SystemExit, reason):
                    ec2_boot.install(fleet, 'databases')
                expected = self.members[:2] if change else self.members
                self.assertEqual(fleet.db.run.call_args_list, [call(n, ec2_boot.fresh_disk()) for n in expected])
                fleet.db.run.reset_mock()
                self.sp.check_output.assert_not_called()
                self.sp.Popen.assert_not_called()
                self.sp.run.assert_not_called()
                self.bundle.assert_not_called()
                self.assertFalse((self.state / 'databases-started.json').exists())

    def test_database_cohort(self):
        import threading
        fleet = self.database()
        with self.assertRaisesRegex(SystemExit, 'application host'):
            ec2_boot.install(fleet, 'db1')
        with patch.dict(fleet.inventory, databases={'db1': {}}), self.assertRaisesRegex(SystemExit, 'three-member'):
            ec2_boot.install(fleet, 'databases')
        quorum = threading.Barrier(3, timeout=5)
        tx = fleet.db

        def activate(transport, name, value):
            self.assertIs(transport, tx)
            self.assertEqual(value, self.closures[name])
            self.assertEqual(self.sp.run.call_count, 6)
            quorum.wait()  # A serial switch cannot get past the first voter.
            if name == 'db3':
                raise ValueError('lost switch reply')

        with patch.object(ec2_boot, 'switch', side_effect=activate) as switch, \
                patch.object(d, 'locked', wraps=d.locked) as lock, self.assertRaisesRegex(ValueError, 'lost switch reply'):
            self.run_install(fleet, 'databases')
        lock.assert_called_once_with(self.state)
        self.assertEqual(switch.call_count, 3)
        self.assertEqual(self.sp.Popen.call_count, 3)
        self.bundle.assert_called_once_with(self.state)
        for i, name in enumerate(self.members):
            self.assert_stream(tx, name, self.closures[name], i)
            send = self.sp.run.call_args_list[i + 3]
            self.assertEqual(send.args[0][-2], 'root@' + tx.targets[name])
            self.assertEqual(send.kwargs, dict(cwd=tx.state, input=b'bundle', check=True, timeout=90))

    def test_late_invalid_closure_blocks_all_bundles_and_switches(self):
        fleet = self.database()

        def check(name, command):
            if command == 'nix-store --check-validity ' + self.closures['db3']:
                raise SystemExit('invalid closure')

        fleet.db.run.side_effect = check
        with patch.object(ec2_boot, 'switch') as switch, self.assertRaisesRegex(SystemExit, 'invalid closure'):
            ec2_boot.install(fleet, 'databases')
        self.bundle.assert_not_called()
        self.assertEqual(self.sp.run.call_count, 3)
        switch.assert_not_called()
        with self.assertRaisesRegex(SystemExit, 'already started'):
            ec2_boot.install(fleet, 'databases')
        self.assertEqual(self.sp.run.call_count, 3)

    def test_first_voter_changed_during_last_import_blocks_all_secrets(self):
        fleet = self.database()

        def transfer(*args, **kwargs):
            if self.sp.run.call_count == 3:
                self.disks['db1']['VolumeId'] = 'vol-other'

        self.sp.run.side_effect = transfer
        with self.assertRaisesRegex(SystemExit, 'unexpected EC2 host: db1'):
            ec2_boot.install(fleet, 'databases')
        self.bundle.assert_not_called()
        self.assertEqual(self.sp.run.call_count, 3)

    def test_interrupted_bundle_never_retries_or_switches(self):
        fleet = self.database()
        self.sp.run.side_effect = [None] * 4 + [subprocess.TimeoutExpired('db2', 90)]
        with patch.object(ec2_boot, 'switch') as switch, self.assertRaises(subprocess.TimeoutExpired):
            ec2_boot.install(fleet, 'databases')
        switch.assert_not_called()
        with self.assertRaisesRegex(SystemExit, 'already started'):
            ec2_boot.install(fleet, 'databases')
        self.assertEqual(self.sp.run.call_count, 5)

    def test_database_changed_before_activation(self):
        fleet = self.database()

        def transfer(*args, **kwargs):
            if self.sp.run.call_count == 6:
                self.hosts['db2']['State']['Name'] = 'stopped'

        self.sp.run.side_effect = transfer
        with patch.object(ec2_boot, 'switch') as switch, self.assertRaisesRegex(SystemExit, 'changed before activation'):
            ec2_boot.install(fleet, 'databases')
        switch.assert_not_called()

    def test_wrong_instance_stops_before_transfer(self):
        self.host['InstanceId'] = 'i-' + '2' * 17
        with self.assertRaisesRegex(SystemExit, 'unexpected EC2 host'):
            ec2_boot.install(self.io, 'control1')
        self.io.run.assert_not_called()
        self.sp.Popen.assert_not_called()
        self.sp.run.assert_not_called()

    def test_wrong_client_key_or_untrusted_host_stops_before_transfer(self):
        self.sp.check_output.side_effect = ['ssh-ed25519 other']
        with self.assertRaisesRegex(SystemExit, 'not be authorized'):
            ec2_boot.install(self.io, 'control1')
        self.io.run.assert_not_called()
        self.sp.check_output.side_effect = ['ssh-ed25519 synthetic', self.closure, self.closure]
        self.io.run.side_effect = SystemExit('host key mismatch')
        with self.assertRaisesRegex(SystemExit, 'host key mismatch'):
            ec2_boot.install(self.io, 'control1')
        self.sp.Popen.assert_not_called()
        self.sp.run.assert_not_called()

    def test_failed_import_never_retries_or_switches(self):
        self.sp.run.side_effect = subprocess.CalledProcessError(1, 'import')
        with self.assertRaises(subprocess.CalledProcessError):
            ec2_boot.install(self.io, 'control1')
        self.assert_application_attempt()

    def test_interrupted_import_never_retries_or_switches(self):
        self.sp.run.side_effect = subprocess.TimeoutExpired('import', 3600)
        with self.assertRaises(subprocess.TimeoutExpired):
            ec2_boot.install(self.io, 'control1')
        self.assert_application_attempt()

    def assert_stops_after_transfer(self, reason, *commands):
        with self.assertRaisesRegex(SystemExit, reason):
            ec2_boot.install(self.io, 'control1')
        self.assert_application_attempt(*commands)

    def test_failed_export_never_retries_or_switches(self):
        self.source.returncode = 1
        self.assert_stops_after_transfer('export failed')

    def test_interrupted_export_never_retries_or_switches(self):
        self.source.returncode = -15  # SIGTERM
        self.assert_stops_after_transfer('export failed')

    def test_changed_volume_blocks_activation(self):
        self.sp.run.side_effect = lambda *args, **kwargs: self.disk.update(VolumeId='vol-2')
        self.assert_stops_after_transfer('unexpected EC2 host', self.validity)

    def test_changed_instance_blocks_activation(self):
        self.sp.run.side_effect = lambda *args, **kwargs: self.host.update(InstanceId='i-' + '2' * 17)
        self.assert_stops_after_transfer('unexpected EC2 host', self.validity)

    def test_stopped_instance_blocks_activation(self):
        self.sp.run.side_effect = lambda *args, **kwargs: self.host['State'].update(Name='stopped')
        self.assert_stops_after_transfer('EC2 host changed', self.validity)

    def test_reoccupied_disk_blocks_activation(self):
        self.io.run.side_effect = ['', '', SystemExit('disk no longer fresh')]
        self.assert_stops_after_transfer('disk no longer fresh', self.validity, ec2_boot.fresh_disk())

    def test_wrong_active_generation_is_not_success_or_permission_to_repeat(self):
        self.io.run.side_effect = ['', '', '', '', self.closure + '-other']
        self.assert_stops_after_transfer('wrong active system', self.validity, ec2_boot.fresh_disk(), self.switch,
                                         'readlink -f /run/current-system')


class Grants(unittest.TestCase):
    def setUp(self):
        self.state = state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(observer, '__file__', str(state / 'observer.py')))
        (state / 'postgres').mkdir()
        for name in ('postgres/fleet-observer.sql', 'postgres/fleet-binding.sql', 'postgres/fleet-delivery.sql', 'grant-capacity.sql'):
            (state / name).touch()
        self.io = Mock(state=state, managed=True)
        self.io.database_env.return_value = dict(PGSSLMODE='verify-full', PGHOSTADDR='127.0.0.1', PGPORT='15432')
        op = self.io.operator
        op.controls = ['ctl1', 'ctl2']
        op.completed, op.progress = state / 'completed.json', state / 'progress.json'
        saved = dict(group=WIRE)
        op.verified.return_value = (saved, {})
        self.io.observe.return_value = {'roster': 'original'}
        d.publish(op.completed, dict(record=saved, roster=self.io.observe.return_value))
        d.publish(op.progress, observer.initial_progress(saved))
        (state / 'inputs').mkdir(mode=0o700)
        self.final = state / 'inputs/observer-password'
        for name in ['observer-password', *(f'inputs/password-{role}' for role in ['eval-a', 'eval-b', 'control'])]:
            file = state / name
            file.write_text(name)
            file.chmod(0o600)

    owners = dict(managed='hydra_control', source_a='hydra_control', source_b='hydra_control', ledger_a='hydra_control',
                  ledger_b='hydra_control', journal_a='hydra_eval_a', journal_b='hydra_eval_b')

    def owner_session(self, db):
        login = self.owners[db]
        args = ['psql', '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-U', login, '-d', db]
        env = self.io.database_env() | {'PGPASSWORD': 'inputs/password-' + login[6:].replace('_', '-'),
                                        'PGOPTIONS': '-c statement_timeout=15000 -c lock_timeout=5000'}
        return args, dict(env=env, text=True, timeout=45)

    def test_observer_query_never_uses_owner_credentials(self):
        with patch.object(d.subprocess, 'check_output', return_value='{}') as query:
            with self.assertRaises(FileNotFoundError):
                d.Fleet.observer_query(self.io, 'managed', 'SELECT 1')
            query.assert_not_called()
            self.final.hardlink_to(self.state / 'observer-password')
            self.assertEqual(d.Fleet.observer_query(self.io, 'managed', 'SELECT 1'), {})
            env = self.io.database_env() | {'PGPASSWORD': 'observer-password',
                                            'PGOPTIONS': '-c default_transaction_read_only=on -c statement_timeout=10000'}
            query.assert_called_once_with(['psql', '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-U', 'hydra_observer',
                                           '-d', 'managed', '-c', 'SELECT 1'], env=env, text=True, timeout=30)

    def check_owner_sessions(self, managed):
        self.io.managed = managed
        self.io.observe.side_effect = [self.io.observe.return_value, {db: [] for db in self.owners} | {'directory': {}}]

        def transaction(command, **options):
            self.assertEqual(probes.call_count, 7)
            self.assertFalse(self.final.exists())
            db = tuple(self.owners)[write.call_count - 1]
            args, expected = self.owner_session(db)
            sql = options.pop('input')
            self.assertIn("current_database() = :'fleet_database' " + r'\gset', sql)
            self.assertIn('GRANT CONNECT ON DATABASE :"fleet_database" TO hydra_observer;', sql)
            self.assertEqual(options, dict(expected, check=True))
            args.extend(['-1', '-v', f'fleet_database={db}', '-v', 'fleet_observer=hydra_observer',
                         '-v', 'fleet_kind=' + db.split('_')[0], '-f', '-',
                         '-f', str(self.state / 'postgres/fleet-observer.sql')])
            if managed and db == 'managed':
                args.extend(['-f', str(self.state / 'grant-capacity.sql')])
            self.assertEqual(command, args)

        with patch.object(observer.subprocess, 'check_output', return_value='t') as probes, \
                patch.object(observer.subprocess, 'run', side_effect=transaction) as write:
            observer.install(self.io)
            self.assertEqual(write.call_count, 7)
            self.assertEqual(self.io.observe.call_args_list, [call('owner-roster'), call('progress')])
            self.assertTrue(self.final.samefile(self.state / 'observer-password'))
            self.io.operator.require_released.assert_called_once_with()
            self.io.demand.assert_not_called()

    def test_managed_owner_sessions(self):
        self.check_owner_sessions(True)

    def test_unmanaged_owner_sessions(self):
        self.check_owner_sessions(False)

    def test_partial_evidence_does_not_establish_freshness(self):
        self.io.observe.side_effect = [self.io.observe.return_value, {'managed': []}]
        with patch.object(observer.subprocess, 'check_output', return_value='t'), \
                patch.object(observer.subprocess, 'run'), self.assertRaisesRegex(SystemExit, 'did not see a fresh group'):
            observer.install(self.io)
        self.io.operator.require_released.assert_not_called()

    def test_all_grants_readable_before_writes(self):
        with patch.object(observer.subprocess, 'check_output', return_value='t'), \
                patch.object(observer.subprocess, 'run') as write:
            for name in ('fleet-observer.sql', 'fleet-binding.sql', 'fleet-delivery.sql'):
                path = self.state / 'postgres' / name
                path.unlink()
                with self.assertRaisesRegex(SystemExit, 'missing grant file: ' + name):
                    observer.install(self.io)
                path.touch()
            (self.state / 'grant-capacity.sql').write_bytes(b'\xff')
            with self.assertRaises(UnicodeDecodeError):
                observer.install(self.io)
            write.assert_not_called()
            self.assertFalse((self.state / 'grants-started.json').exists())
            self.assertFalse(self.final.exists())

    def test_refused_login_and_interrupted_install(self):
        with patch.object(observer.subprocess, 'check_output', side_effect=['t'] * 6 + ['f']) as probes, \
                patch.object(observer.subprocess, 'run') as write:
            with self.assertRaisesRegex(SystemExit, 'not a fresh observer installation: journal_b'):
                observer.install(self.io)
            for call, db in zip(probes.call_args_list, self.owners, strict=True):
                args, options = self.owner_session(db)
                self.assertEqual(call.args[0][:-1], [*args, '-c'])
                self.assertIn("to_regnamespace('hydra_fleet_observer') IS NULL", call.args[0][-1])
                self.assertIn("has_function_privilege('pg_catalog.pg_control_system()', 'EXECUTE')", call.args[0][-1])
                self.assertEqual(call.kwargs, options)
            write.assert_not_called()
            self.assertFalse((self.state / 'grants-started.json').exists())
            probes.side_effect, probes.return_value = None, 't'
            write.side_effect = [None, TimeoutError()]
            with self.assertRaises(TimeoutError):
                observer.install(self.io)
            self.assertFalse(self.final.exists())
            with self.assertRaisesRegex(SystemExit, 'grant installation started'):
                observer.install(self.io)
            self.assertEqual(write.call_count, 2)
            self.io.operator.require_released.assert_not_called()


class TestJournal:
    """Local stand-in for the SQL boundary; VM tests use real concurrent sessions."""
    def __init__(self, state):
        self.path = state / 'capacity.json'
        self.interlock = Mock()

    def load(self):
        return d.decode(d.read(self.path))

    def save(self, state, *, initial):
        d.publish(self.path, state, advance=not initial)


class Power(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.io = obj = Mock(state=Path(tmp), managed=True, owner='123456789012', pins=[], control='ctl',
                             targets={'w': 'i-1'}, inventory={'warm_workers': 0})
        self.gate = dict(host='w', port=20070, claimant='19', expectedWorker=None, directoryRevision=1,
                         generation=1, directoryHost='w', directoryPort=20070, readyForLaunch=True, blockingReasons=[],
                         drainRequested=False, directoryDraining=False, held=False, admitted=ACTOR, live=ACTOR,
                         directoryWorker=ACTOR, directoryMatches=True, routeReachable=True, action='keepServing')
        obj.checked.return_value = dict(pool='pool', history='history', wireHistory=WIRE, scope='scope',
                                        members=[dict(host='w', port=20070, claimant='19')])
        self.view = dict(pending=0, charged=0, selected=1, unreserved=0, pulse=3, singleStatementSnapshot=True,
                         routes=[['19', '1', ACTOR, 'w', 20070, False]])
        obj.operator.inspect.return_value = dict(obj.checked(), mode='inspect', status='ok', members=[self.gate],
                                                 demand=self.view, pulse=3, epoch=1)
        obj.instance.return_value = 'running'
        obj.connected.return_value = True
        obj.boot_id.return_value = 'old-boot'
        obj.shrink_wait.return_value = None
        obj.operator.actor.return_value = ACTOR
        self.journal = TestJournal(obj.state)
        obj.coordinate.side_effect = lambda **kw: nullcontext(self.journal)
        self.ctrl = d.Capacity(obj, self.journal)
        self.ctrl.slots = {'w': dict(running=True, revision=1, actor=ACTOR)}
        self.ctrl.save(initial=True)

    def restart_step(self):
        # Resume only from the durable journal, not the previous controller's memory.
        return d.Capacity(self.io, self.journal).step()

    def test_slow_tracking_proves_one_session_and_one_roster(self):
        state = self.io.state
        self.journal.path.unlink()
        policy = self.io.checked()
        policy.update(allowReopen=False, allowDrain=True)
        report = self.io.operator.inspect.return_value
        names = [f'w{i}' for i in range(32)]
        actors = {name: f'{i:032x}' for i, name in enumerate(names, 1)}
        hosts, endpoints, models = {}, {}, {}
        policy['members'], report['members'], self.view['routes'] = [], [], []
        claimants = [str(i) for i in range(1, 33)]
        for i, (name, who) in enumerate(zip(names, claimants), 1):
            actor = actors[name]
            hosts[name] = dict(native(AZURE), slot=name, ip=f'10.11.0.{i}')
            endpoints[name] = dict(host=name, port=20070)
            policy['members'].append(dict(endpoints[name], claimant=who, drainRequested=False))
            report['members'].append(dict(self.gate, host=name, directoryHost=name, claimant=who,
                                          live=actor, admitted=actor, directoryWorker=actor))
            self.view['routes'].append([who, '1', actor, name, 20070, False])
            models[name] = dict(pool='pool', history='history', scope='scope', wireHistory=WIRE,
                                claimant=who, claimants=claimants, port=20070)
            d.publish(state / f'register-{who}.json', dict(worker=name, invocation=actor))
        (state / 'expected-account').touch(mode=0o600)
        (state / 'expected-account').write_text(SUBSCRIPTION)
        fleet = d.Fleet.__new__(d.Fleet)
        fleet.inventory = dict(AZURE, hosts=hosts | {'ctl': native(AZURE, 'control')}, databases={},
                               endpoints=dict(workers=endpoints), warm_workers=1)
        fleet.state, fleet.owner, fleet.pins = state, SUBSCRIPTION, []
        fleet.managed, fleet.control, fleet.controls = True, 'ctl', ['ctl']
        fleet.targets = {n: h['ip'] for n, h in fleet.inventory['hosts'].items()}
        fleet.select = Mock()
        fleet.ssh = Mock(command=lambda target, cmd: (target, cmd))
        fleet.database_env = Mock(return_value={})
        fleet.operator = d.Operator(fleet, state)
        (state / 'inputs').mkdir(mode=0o700)
        d.publish(state / 'inputs/observer-password', 'independent')
        d.publish(state / 'public.json', {})
        completed = dict(record={}, roster=[dict(lane=k, scope=k) for k in 'ab'])
        d.publish(fleet.operator.completed, completed)
        d.publish(fleet.operator.progress, progress_witness(completed, empty_progress()))
        projections = {n: {'worker.json': m} for n, m in models.items()}
        files = projections | {'ctl': {'host-group.json': policy}}
        fleet.operator.plan = Mock(side_effect=lambda n, phase, payload: {
            'installation': {}, 'expected': projections, 'files': files[n]}[phase])
        events, proofs = [], []
        now = 0
        restart = False

        def query(cmd, *, timeout, **kwargs):
            nonlocal now
            now += timeout - 1
            db, _, sql = cmd[-3:]
            if 'observer.progress' in sql:
                return json.dumps(dict(facts=[], directory={}))
            return json.dumps(dict(db=db, kind=db.split('_')[0], oid=DATABASES.index(db) + 1,
                                   sysId='123', scope=db[-1]))

        def instance(inventory, node):
            nonlocal now
            now += 135  # three serial 45s ARM reads
            return 'running'

        def ssh(args, **kwargs):
            nonlocal now
            now += kwargs['timeout'] - 1
            ip, cmd = args
            name = next(n for n in names + ['ctl'] if fleet.targets[n] == ip)
            if 'gate-interlock' in cmd or cmd == 'cat /run/hydra-fleet/host-group.json':
                raw = json.dumps(policy)
            elif cmd.endswith('worker.json'):
                raw = json.dumps(models[name])
            else:
                events.append(name)
                raw = json.dumps(report) if name == 'ctl' else actors[name]
                if restart and name == names[-1] and 'ctl' in events:
                    raw = 'c' * 32
            return subprocess.CompletedProcess(args, 0, raw)

        cursor = Mock()
        cursor.execute.side_effect = lambda *args: proofs.append(now)
        cursor.fetchone.return_value = (True,)
        journal = d.coordination.Journal(fleet, cursor)
        journal.interlock, journal.save = Mock(), Mock()
        elected = self.enterContext(patch.object(d.coordination, 'elected', return_value=nullcontext(journal)))
        self.enterContext(patch.object(d.time, 'monotonic', side_effect=lambda: now))
        provider = self.enterContext(patch.object(d.cloud_vm, 'instance', side_effect=instance))
        self.enterContext(patch.object(subprocess, 'run', side_effect=ssh))
        observer_reads = self.enterContext(patch.object(subprocess, 'check_output', side_effect=query))
        self.enterContext(patch.object(d.Transport, 'describe'))
        result = d.capacity_round(fleet, 'track')
        self.assertEqual(list(result['admissions']), names)
        self.assertEqual(events, [*names, 'ctl', *names, 'ctl'])
        # One controller policy, one worker batch and one final checkpoint.
        self.assertEqual(provider.call_count, 32 + 3)
        self.assertEqual(observer_reads.call_count, 3 * 16)
        self.assertEqual(fleet.operator.plan.call_count, 32 + 5)
        self.assertEqual(proofs[0], 0)
        self.assertLessEqual(max(b - a for a, b in zip(proofs, proofs[1:] + [now])), 270)
        journal.save.assert_called_once()
        journal.save.reset_mock()
        journal.interlock.reset_mock()
        for lost, error in [((False,), SystemExit), (ConnectionError(), ConnectionError)]:
            cursor.fetchone.side_effect = [(True,), (True,), lost]
            with self.assertRaises(error):
                d.capacity_round(fleet, 'track')
            self.assertIsNone(fleet.tracking)
            journal.interlock.assert_not_called()
            journal.save.assert_not_called()
        self.assertEqual(elected.call_count, 3)
        cursor.fetchone.side_effect = None
        events.clear()
        with patch.dict(files[names[-1]], {'worker.json': {'wrong': True}}), \
                self.assertRaisesRegex(SystemExit, 'configuration differs'):
            d.capacity_round(fleet, 'track')
        self.assertEqual(events, [])
        # Even the last actor has to be the same after the shared inspection.
        restart = True
        with self.assertRaisesRegex(SystemExit, 'worker restarted'):
            d.capacity_round(fleet, 'track')
        journal.save.assert_not_called()

    def test_tracking_lost_proof_or_insert_never_reconnects(self):
        self.journal.path.unlink()
        self.io.operator.progress = self.io.state / 'progress.json'
        d.publish(self.io.operator.progress, {})
        connect = self.enterContext(patch.object(d.coordination, 'connect'))
        self.enterContext(patch.object(d.coordination, 'forward', return_value=nullcontext()))
        db = connect.return_value
        cursor = db.cursor.return_value.__enter__.return_value
        for replies in [[(True,), ConnectionError()], [(True,), (True,), ConnectionError()]]:
            connect.reset_mock()
            cursor.fetchone.side_effect = replies
            with self.assertRaises(ConnectionError), d.coordination.elected(self.io) as journal:
                journal.prove()
                journal.interlock()
                journal.save(dict(binding=WIRE), initial=True)
            connect.assert_called_once_with(self.io)
            db.close.assert_called_once()
            sql = [cmd.args[0] for cmd in cursor.execute.call_args_list]
            self.assertEqual(sum('pg_try_advisory_lock' in q for q in sql), 1)
            self.assertEqual(sum('INSERT' in q for q in sql), len(replies) - 2)
            self.assertFalse(self.journal.path.exists())

    def test_replica_is_minimal_and_never_overwrites_a_witness(self):
        source = self.io.state
        destination = source / 'copy'
        inputs = source / 'inputs'
        inputs.mkdir(mode=0o700)
        expected = {'identity', 'known_hosts', 'expected-account', 'completed.json', 'public.json',
                    'inputs/observer-password', 'inputs/ca.pem', 'capacity-password', 'progress.json', 'capacity.json'}
        for key in (expected - {'capacity.json'}) | {'admin-password', 'inputs/artifacts', 'inputs/password-control'}:
            d.publish(source / key, {'key': key})
        d.coordination.seed(source, destination, self.io.inventory)
        self.assertEqual({str(p.relative_to(destination)) for p in destination.rglob('*') if p.is_file()}, expected | {'inventory.json'})
        self.assertEqual(d.decode(d.read(destination / 'inventory.json')), self.io.inventory)
        for name in expected:
            self.assertEqual(d.read(destination / name), d.read(source / name))
        d.publish(destination / 'capacity.json', {'new': True}, advance=True)
        with self.assertRaises(FileExistsError):
            d.coordination.seed(source, destination, self.io.inventory)
        self.assertEqual(d.decode(d.read(destination / 'capacity.json')), {'new': True})

    def test_gate_interlock_never_disables_timers_after_uncertain_write(self):
        self.io.operator.controls = ['a', 'b']
        calls = []

        def run(host, cmd, *_):
            calls.append((host, cmd))
            if 'hydra-scheduler-postgres' in cmd:
                raise SystemExit('lost gate reply')

        self.io.run.side_effect = run
        with self.assertRaisesRegex(SystemExit, 'lost gate reply'):
            self.ctrl.step()
        self.journal.interlock.assert_called_once_with()
        self.assertFalse(any('hydra-host-group.timer' in cmd for _, cmd in calls))
        self.assertFalse(any('stop hydra-host-group.service' in cmd for _, cmd in calls))
        with self.assertRaisesRegex(SystemExit, 'cannot confirm idle drain'):
            self.restart_step()
        self.assertEqual(sum('hydra-scheduler-postgres' in cmd for _, cmd in calls), 1)
        self.io.provider.assert_not_called()

    def test_no_provider_request_on_drift(self):
        for key, value in {'directoryWorker': None, 'host': 'other', 'live': None, 'port': 1,
                           'routeReachable': False, 'directoryMatches': False, 'directoryRevision': True,
                           'admitted': 'a' * 32, 'drainRequested': True, 'held': True}.items():
            with self.subTest(key=key), patch.dict(self.gate, {key: value}), self.assertRaises(SystemExit):
                self.restart_step()
        for key, value in {'pending': False, 'selected': 1.0, 'unreserved': 1, 'pulse': 4, 'charged': 1,
                           'singleStatementSnapshot': 1, 'routes': []}.items():
            with patch.dict(self.view, {key: value}), self.assertRaises(SystemExit):
                self.ctrl.step()
        self.io.operator.require_delivery.side_effect = SystemExit('missing delivery')
        with self.assertRaisesRegex(SystemExit, 'missing delivery'):
            self.ctrl.step()
        self.io.run.assert_not_called()
        self.io.provider.assert_not_called()

    def test_missing_admitted_worker_only_wakes_independent_capacity(self):
        self.io.targets['z'] = 'i-2'
        peer = 'e' * 32
        self.io.checked.return_value['members'].append(dict(host='z', port=20070, claimant='20'))
        cold = dict(self.gate, host='z', directoryHost='z', claimant='20', admitted=None, live=None, directoryWorker=peer,
                    directoryMatches=False, routeReachable=False, action='waitClosed')
        self.io.operator.inspect.return_value['members'].append(cold)
        self.view['routes'].append(['20', '1', peer, 'z', 20070, False])
        ctrl = d.Capacity(self.io, self.journal)
        ctrl.slots = dict(self.ctrl.slots, z=dict(running=False, revision=1, actor=peer, stopped_boot='old'))
        ctrl.save()
        original = ctrl.slots['w'].copy()
        self.gate.update(live=None, routeReachable=False, action='keepHeld')
        self.assertEqual(ctrl.step(), dict(active=0, desired=0, pending=0, charged=0, change=None,
                                           unreachable=['w'], waiting='worker-route'))
        self.io.operator.require_released.assert_not_called()
        self.io.provider.assert_not_called()
        self.view.update(pending=2, charged=1)
        self.gate.update(held=True)
        for bad in (dict(routeReachable=True), dict(directoryMatches=False), dict(live=peer),
                    dict(action='waitClosed'), dict(admitted=peer), dict(directoryRevision=2)):
            with self.subTest(change=bad), patch.dict(self.gate, bad), self.assertRaises(SystemExit):
                ctrl.step()
        self.io.provider.assert_not_called()
        self.io.instance.return_value = 'stopped'
        self.io.provider.return_value = dict(StartingInstances=[dict(InstanceId='i-2',
            PreviousState=dict(Name='stopped'), CurrentState=dict(Name='pending'))])
        self.assertEqual(ctrl.step(), dict(worker='z', phase='starting'))
        self.assertEqual(self.journal.load()['slots']['w'], original)
        result = self.restart_step()
        self.assertEqual((result['charged'], result['unreachable'], result['observed']), (1, ['w'], 'stopped'))
        self.io.provider.assert_called_once_with('start-instances', 'i-2')
        self.io.run.assert_not_called()

    def test_charge_changed_during_probe_only_resamples_reads(self):
        self.view.update(pending=1, charged=1)
        first = self.io.operator.inspect.return_value
        second = dict(first, members=[dict(self.gate, held=True, action='keepHeld')])
        self.io.operator.inspect.side_effect = [first, second]
        self.assertEqual(self.ctrl.step()['charged'], 1)
        self.assertEqual(self.io.operator.inspect.call_count, 2)
        self.io.demand.assert_not_called()
        self.io.run.assert_not_called()
        self.io.provider.assert_not_called()
        self.io.operator.inspect.side_effect = [first] * 3
        with self.assertRaisesRegex(SystemExit, 'inconsistent charge'):
            self.ctrl.step()
        self.io.run.assert_not_called()
        self.io.provider.assert_not_called()

    def test_held_and_pending_do_not_power_down(self):
        self.view['pending'] = 3
        self.assertEqual(self.ctrl.step()['desired'], 1)
        self.view.update(pending=0, charged=1)
        self.gate.update(held=True, action='keepHeld')
        self.assertEqual(self.ctrl.step()['desired'], 1)
        self.io.provider.assert_not_called()

    def native_worker(self, provider):
        self.io.inventory.update(provider, profile='managed', hosts={'w': native(provider)})
        self.io.owner = provider['account']
        self.io.targets['w'] = '10.11.0.42'
        self.ctrl = d.Capacity(self.io, self.journal)
        self.ctrl.slots = dict(w=dict(running=False, revision=1, actor=ACTOR, stopped_boot='old-boot'))
        self.gate.update(action='waitClosed', admitted=None, directoryMatches=False, live=None, routeReachable=False)
        self.io.instance.return_value = 'stopped'
        self.view.update(pending=1)
        self.ctrl.save()

    def test_native_power_uses_exact_target_and_never_infers_completion(self):
        self.native_worker(AZURE)
        self.io.instance.return_value = 'running'
        with patch.object(subprocess, 'check_output', return_value='') as cli:
            self.assertEqual(self.ctrl.power('w', 'stop'), dict(worker='w', phase='stopping'))
            self.assertEqual(cli.call_args.args[0], ['az', 'rest', '--method', 'post', '--url',
                ARM + native(AZURE)['resource'] + '/deallocate?api-version=2024-11-01',
                '--subscription', SUBSCRIPTION, '--output', 'json', '--only-show-errors'])
            for state in ('running', 'allocated', 'stopping'):
                self.io.instance.return_value = state
                self.assertEqual(self.restart_step()['observed'], state)
            self.io.instance.return_value = 'stopped'
            self.assertEqual(self.restart_step()['phase'], 'stopped')
            self.assertEqual(self.restart_step()['phase'], 'starting')
            self.assertIn(ARM + native(AZURE)['resource'] + '/start?api-version=2024-11-01', cli.call_args.args[0])
            self.assertEqual(cli.call_count, 2)
        self.io.provider.assert_not_called()

    def test_gce_power_checks_the_async_operation_not_the_requested_name_alone(self):
        self.native_worker(GCP)
        operation = dict(targetLink=ZONE + '/instances/site-1', targetId=native(GCP)['instance_id'],
                         operationType='start', status='DONE')
        for change in [dict(targetId='42'), dict(targetLink=ZONE + '/instances/site-2'), dict(operationType='stop'),
                       dict(error={'errors': ['failed']})]:
            self.ctrl.save()
            with patch.object(subprocess, 'check_output', return_value=json.dumps([operation | change])) as cli:
                with self.assertRaisesRegex(SystemExit, 'observe only'):
                    self.restart_step()
                self.assertEqual(self.restart_step()['observed'], 'stopped')
                cli.assert_called_once()
        self.ctrl.save()
        with patch.object(subprocess, 'check_output', return_value=json.dumps([operation])) as cli:
            self.assertEqual(self.restart_step()['phase'], 'starting')
            self.assertEqual(cli.call_args.args[0], ['gcloud', 'compute', 'instances', 'start', 'site-1', '--async',
                                                  '--zone', 'us-central1-a', '--project', 'test-project', '--quiet', '--format=json'])
            self.assertEqual(self.restart_step()['observed'], 'stopped')
            self.io.connected.return_value = False
            self.io.instance.return_value = 'running'
            self.assertEqual(self.restart_step()['waiting'], 'ssh')
            self.io.listener.assert_not_called()
            cli.assert_called_once()

        self.ctrl.save()
        operation.update(operationType='stop', status='PENDING')
        with patch.object(subprocess, 'check_output', return_value=json.dumps([operation])) as cli:
            self.assertEqual(self.ctrl.power('w', 'stop')['phase'], 'stopping')
            self.assertEqual(cli.call_args.args[0][2:6], ['instances', 'stop', 'site-1', '--async'])
            self.assertEqual(self.restart_step()['observed'], 'running')
            cli.assert_called_once()

    def test_native_lost_reply_preserves_intent_and_never_replays(self):
        for provider in (AZURE, GCP):
            self.native_worker(provider)
            def dispatch(*args, **kwargs):
                self.assertEqual(self.journal.load()['change'], dict(worker='w', phase='starting'))
                self.assertEqual(kwargs['timeout'], 45)
                raise TimeoutError()
            with patch.object(subprocess, 'check_output', side_effect=dispatch) as cli:
                before = self.journal.path.read_bytes()
                with patch.object(self.io, 'instance', side_effect=SystemExit('VM changed')), \
                        self.assertRaisesRegex(SystemExit, 'VM changed'):
                    self.restart_step()
                self.assertEqual(self.journal.path.read_bytes(), before)
                cli.assert_not_called()
                with self.assertRaises(TimeoutError):
                    self.restart_step()
                saved = self.journal.path.read_bytes()
                for state in ('stopped', 'pending'):
                    self.io.instance.return_value = state
                    self.assertEqual(self.restart_step()['observed'], state)
                self.io.instance.return_value = 'running'
                with self.assertRaisesRegex(SystemExit, 'no new boot'):
                    self.restart_step()
                self.assertEqual(self.journal.path.read_bytes(), saved)
                cli.assert_called_once()
                self.io.listener.assert_not_called()

    def test_ambiguous_power_effect_is_only_observed(self):
        def drain(*args):
            self.gate.update(action='waitClosed', admitted=None, directoryMatches=False)
            return dict(self.io.checked(), elected=True, status='reconciled',
                        members=[dict(self.gate, action='closeIdle', closed=True)])
        self.io.provider.side_effect = TimeoutError()
        with patch.object(d, 'one_shot', drain), self.assertRaises(TimeoutError):
            self.ctrl.step()
        self.gate.update(routeReachable=False, live=None)
        for state in ('running', 'stopping', 'terminated'):
            self.io.instance.return_value = state
            self.assertEqual(self.restart_step()['observed'], state)
        self.io.instance.return_value = 'stopped'
        self.assertEqual(self.restart_step()['phase'], 'stopped')
        self.io.provider.assert_called_once_with('stop-instances', 'i-1')
        self.view['pending'] = 1
        with self.assertRaises(TimeoutError):
            self.restart_step()
        self.assertEqual(self.restart_step()['observed'], 'stopped')
        self.io.instance.return_value = 'running'
        self.io.connected.return_value = False
        self.assertEqual(self.restart_step()['waiting'], 'ssm')
        self.io.listener.assert_not_called()
        self.io.connected.return_value = True
        self.io.listener.return_value = ACTOR
        # Stale EC2 state across a session loss is not a new boot. A delayed
        # stop must still see a closed gate, even with a different actor.
        with self.assertRaisesRegex(SystemExit, 'no new boot'):
            self.restart_step()
        self.io.listener.assert_not_called()
        self.io.boot_id.return_value = 'new-boot'
        with self.assertRaisesRegex(SystemExit, 'replayed invocation'):
            self.restart_step()
        self.assertEqual(self.io.provider.call_count, 2)
        self.view['routes'][0][3] = 'other'
        with self.assertRaisesRegex(SystemExit, 'changed directory'):
            self.restart_step()

    def test_listener_lost_before_and_after_start_only_observes(self):
        # Production preflight reads must precede the listening intent. No
        # start on a transient preflight failure, no replay on an absent
        # or mismatched actor after the SSH request may have been sent.
        self.ctrl.slots['w'].update(running=False, stopped_boot='old')
        self.ctrl.save(dict(worker='w', phase='starting'))
        self.gate.update(action='waitClosed', admitted=None, directoryMatches=False, live=None, routeReachable=False)
        self.io.listener.side_effect = lambda *a, **kw: d.Fleet.listener(self.io, *a, **kw)
        self.io.operator.worker_context.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.ctrl.step()
        self.assertEqual(self.journal.load()['change']['phase'], 'starting')
        self.io.run.assert_not_called()
        self.io.operator.worker_context.side_effect = None
        self.io.operator.worker_context.return_value = (None, {'test': 1}, None)
        commands = []
        def run(name, command, *_args):
            commands.append(command)
            if 'systemctl start' in command:
                self.assertEqual(self.journal.load()['change']['phase'], 'listening')
                raise TimeoutError()
            if 'timeout 45' in command and len(commands) == 2:
                raise SystemExit('not yet listening')
            return '{"test":1}'
        self.io.run.side_effect = run
        with patch.object(d, 'checked_route', return_value=self.gate):
            with self.assertRaises(TimeoutError):
                self.ctrl.step()
            with self.assertRaisesRegex(SystemExit, 'not yet listening'):
                self.restart_step()
            self.assertEqual(self.journal.load()['change']['phase'], 'listening')
            self.io.operator.actor.return_value = 'd' * 32
            with patch.object(d, 'one_shot', side_effect=TimeoutError()), self.assertRaises(TimeoutError):
                self.restart_step()
        self.assertEqual(self.journal.load()['change']['phase'], 'admitting')
        self.assertEqual(sum('systemctl start' in x for x in commands), 1)
        self.assertEqual(sum('timeout 45' in x for x in commands), 2)
        self.io.provider.assert_not_called()

    def test_watch_restarts_from_intent_without_retrying_a_lost_start(self):
        self.ctrl.slots['w']['running'] = False
        self.ctrl.save()
        self.gate.update(action='waitClosed', admitted=None, directoryMatches=False, live=None, routeReachable=False)
        self.view['pending'] = 1
        self.io.instance.return_value = 'stopped'
        self.io.provider.side_effect = TimeoutError('lost start response')
        with patch.object(d.time, 'sleep', side_effect=AssertionError('continued after ambiguous write')), \
                self.assertRaisesRegex(TimeoutError, 'lost start response'):
            d.watch(self.io)
        saved = self.journal.path.read_bytes()
        self.assertEqual(d.decode(saved)['change'], dict(worker='w', phase='starting'))
        self.io.instance.side_effect = ['stopped', 'pending', 'running', SystemExit('identity changed')]
        self.io.connected.return_value = False
        with patch.object(d.time, 'sleep') as pause, patch('sys.stdout', new_callable=io.StringIO) as output, \
                self.assertRaisesRegex(SystemExit, 'identity changed'):
            d.watch(self.io)
        steps = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([r['observed'] for r in steps], ['stopped', 'pending', 'running'])
        self.assertEqual(steps[-1]['waiting'], 'ssm')
        self.assertEqual([c.args for c in pause.call_args_list], [(15,)] * 3)
        self.assertEqual(self.journal.path.read_bytes(), saved)
        self.io.provider.assert_called_once_with('start-instances', 'i-1')
        self.io.listener.assert_not_called()

    def test_in_flight_evaluation_defers_drain(self):
        zero = dict(unfinished=0, held=0, unpaired=0)
        self.io.shrink_wait.side_effect = lambda n: d.Fleet.shrink_wait(self.io, n)
        idle = dict.fromkeys(d.LEDGERS, zero)
        for rows, wait in [([idle | {'ledger_b': dict(zero, held=1)}], 'in-flight-ledger_b'),
                           ([idle, dict(source_a=['a'*64], source_b=['b'*64])], 'unselected-registration')]:
            self.io.observe.side_effect = rows
            self.assertEqual(self.ctrl.step()['waiting'], wait)
        self.io.observe.side_effect = [idle | {'managed': dict(zero, unpaired=1)}]
        with self.assertRaisesRegex(SystemExit, 'unpaired grants'):
            self.ctrl.step()
        self.io.run.assert_not_called()
        self.io.provider.assert_not_called()
        self.io.operator.apply.assert_not_called()

    def test_ssm_readiness_binds_target(self):
        self.io.inventory['region'] = 'us-east-2'
        for status, expected in [('notconnected', False), ('connected', True)]:
            raw = json.dumps(dict(Target='i-1', Status=status))
            with patch.object(d.subprocess, 'check_output', return_value=raw):
                self.assertIs(d.Fleet.connected(self.io, 'w'), expected)
        for target, status in [('i-2', 'connected'), ('i-1', 'other')]:
            with patch.object(d.subprocess, 'check_output', return_value=json.dumps(dict(Target=target, Status=status))), \
                    self.assertRaisesRegex(SystemExit, 'invalid SSM readiness'):
                d.Fleet.connected(self.io, 'w')

    def test_each_controller_can_be_lost_but_not_both(self):
        self.io.operator.controls = ['ctl', 'peer']
        for live in (['ctl'], ['peer'], ['ctl', 'peer']):
            self.io.connected.side_effect = lambda n: n in live
            d.Fleet.select(self.io)
            self.assertEqual((self.io.control, self.io.controls), (live[0], live))
        self.io.connected.side_effect = lambda _: False
        with self.assertRaisesRegex(SystemExit, 'no connected controller'):
            d.Fleet.select(self.io)
        self.io.provider.assert_not_called()

    def test_standby_cannot_reconcile_or_write(self):
        self.io.coordinate.side_effect = lambda **kw: nullcontext(None)
        for action in ('scale', 'watch'):
            self.assertEqual(d.capacity_round(self.io, action), {'phase': 'standby'})
        with self.assertRaisesRegex(SystemExit, 'capacity writer busy'):
            d.capacity_round(self.io, 'track')
        self.io.operator.inspect.assert_not_called()
        self.io.provider.assert_not_called()
        self.io.run.assert_not_called()

    def test_fence_lost_before_write_or_gate(self):
        with patch.object(self.journal, 'save', side_effect=ConnectionError()), self.assertRaises(ConnectionError):
            self.ctrl.step()
        self.journal.interlock.assert_called_once_with()
        self.io.run.assert_not_called()
        self.io.provider.assert_not_called()
        self.assertIsNone(self.journal.load()['change'])

    def test_wrong_identity_or_config_refused(self):
        with patch.dict(self.io.inventory, warm_workers=1), self.assertRaisesRegex(SystemExit, 'foreign capacity state'):
            self.restart_step()
        self.io.managed = False
        with self.assertRaisesRegex(SystemExit, 'managed-ec2 only'):
            d.Capacity(self.io, self.journal)
        self.io.provider.assert_not_called()

    def test_instance_binding(self):
        self.io.inventory.update(hosts={'w': dict(ip='10.42.0.60', instance_id='i-1', az='z', root_volume='vol-1')},
                                 databases={}, ami='ami-1')
        disk, vm, reservation = instance_description('i-1', self.io.owner, 'z')
        self.io.provider.return_value = dict(Reservations=[reservation])
        self.assertEqual(d.Fleet.instance(self.io, 'w'), 'running')
        for obj, key in [(disk, 'VolumeId'), (disk, 'Status'), (vm, 'ImageId'), (vm, 'InstanceId'), (vm, 'RootDeviceType'),
                         (vm, 'PrivateIpAddress'), (vm['Placement'], 'AvailabilityZone'), (vm['MetadataOptions'], 'HttpTokens'),
                         (reservation, 'OwnerId')]:
            with patch.dict(obj, {key: 'other'}), self.assertRaisesRegex(SystemExit, 'unexpected EC2 host'):
                d.Fleet.instance(self.io, 'w')

    def test_db_bundle_excludes_ca_and_application_keys(self):
        directory = self.io.state / 'pki'
        directory.mkdir(mode=0o700)
        for name in (*ec2_boot.DB_FILES, 'ca.key', 'admin-password', 'artifacts'):
            path = directory / name
            path.write_text('value')
            path.chmod(0o600)
        with ec2_boot.tarfile.open(fileobj=io.BytesIO(ec2_boot.database_bundle(self.io.state))) as archive:
            self.assertEqual(set(archive.getnames()), {'admin', 'replication', 'server.crt', 'server.key'})
            self.assertTrue(all(f.mode == 0o600 for f in archive))
