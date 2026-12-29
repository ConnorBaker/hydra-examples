"""Transport failures and pure guards. See release.py for actual Helm/Kubernetes state."""

import json
import os
import runpy
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

script, budget = sys.argv[1:3]
del sys.argv[1:]
control = runpy.run_path(script)
limits = json.loads(Path(budget).read_text())['maxReplicas']
namespace = 'hydra-fleet'


class Refusals(unittest.TestCase):
    def test_context_and_helm_transport(self):
        clients = control['clients']
        k3s = ['k3s', 'kubectl', '-n', namespace]
        context = ['kubectl', '--context', 'trial', '-n', namespace]
        with patch.dict(os.environ, HELM_KUBEAPISERVER='other'):
            self.assertRaisesRegex(ValueError, 'override', clients, context)
        self.assertRaisesRegex(ValueError, 'context', clients, context[:-1] + ['other'])
        with patch.dict(os.environ, KUBECONFIG=''):
            self.assertRaisesRegex(ValueError, 'K3s kubeconfig', clients, k3s)
        with (patch.dict(os.environ, KUBECONFIG='/etc/rancher/k3s/k3s.yaml', HYDRA_GROUPED_CHART='/chart'),
              patch('subprocess.run') as run):
            run.return_value.stdout = '[]'
            for cmd, flags in [(k3s, []), (context, ['--kube-context', 'trial'])]:
                _, helm = clients(cmd)
                self.assertEqual(helm('list'), [])
                self.assertEqual(run.call_args.args[0], ['helm', *flags, '-n', namespace, 'list'])
                self.assertEqual(run.call_args.kwargs['env']['HELM_DRIVER'], 'secret')
                self.assertTrue(run.call_args.kwargs['capture_output'] and run.call_args.kwargs['check'])
            run.side_effect = subprocess.CalledProcessError(1, 'helm', output='', stderr='Error: release: not found\n')
            self.assertIsNone(helm('history', 'hydra-network'))
            run.side_effect.output = '[]'
            self.assertRaises(subprocess.CalledProcessError, helm, 'history', 'hydra-network')

    def test_helm_history(self):
        history = control['history']
        name = 'hydra-gateway'
        rows = [dict(revision=i, status=state, chart='hydra-grouped-0.1.0')
                for i, state in enumerate(['superseded', 'deployed'], 1)]
        helm = Mock(return_value=rows)
        history(helm, name, 2)
        helm.assert_called_once_with('history', name, '--max', '3', '-o', 'json')
        for bad in ('pending-upgrade', 'deployed', 'unknown', 'failed', 'uninstalled', 'deleted'):
            with patch.dict(rows[0], status=bad):
                self.assertRaisesRegex(ValueError, 'history', history, helm, name, 2)
        for bad in (rows[1:], [rows[0], *rows], rows[::-1], []):
            helm.return_value = bad
            for revision in (0, 2):
                self.assertRaisesRegex(ValueError, 'history', history, helm, name, revision)

    def test_no_partial_or_ambiguous_inventory(self):
        for kind in ('deployments', 'hpa', 'replicasets,pods'):
            partial = Mock(return_value={'items': [], 'metadata': {'continue': 'next-page'}})
            self.assertRaisesRegex(ValueError, 'Incomplete', control['listing'], partial, kind)
        for kind in ('Deployment', 'HorizontalPodAutoscaler', 'ConfigMap'):
            duplicate = [{'kind': kind, 'metadata': {'name': 'gateway'}}] * 2
            for expected in (kind, None):
                self.assertRaisesRegex(ValueError, 'Ambiguous', control['objects'], duplicate, expected)

    def test_no_helm_adoption(self):
        for kind in ('Secret', 'Pod', 'Namespace', 'ConfigMap', 'Deployment'):
            foreign = {'kind': kind, 'metadata': {'name': 'worker-a', 'namespace': namespace}}
            self.assertRaises(ValueError, control['components'], {(kind, 'worker-a'): foreign}, ['gateway'], {}, limits)
        for state in ('pending-install', 'failed', 'uninstalled', 'superseded'):
            self.assertRaisesRegex(ValueError, 'incomplete Helm', control['release_revisions'],
                                   Mock(return_value=[dict(name='hydra-network', namespace=namespace, status=state)]),
                                   {}, {}, limits)

    def test_external_staging_preflight(self):
        verify = control['external_staging']
        key = 'test-1:' + 'A' * 43 + '='
        good = 'https://cache.example.invalid:8443/nix'
        verify(good, key)
        for url in ('http://staging-cache.hydra-fleet.svc.cluster.local:8081',
                    'https://staging-cache', 'https://staging-cache.HYDRA-fleet.:8081',
                    'https://staging-cache.hydra-fleet.svc', 'https://staging-cache.hydra-fleet.svc.cluster',
                    'https://staging-cache.hydra-fleet.svc.private:443', 'https://cache.example@staging-cache',
                    'https://staging-cache%2ehydra-fleet.svc.cluster.local', 'https://cache.example/?x'):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, 'independent HTTPS staging'):
                verify(url, key)
        for invalid in ('', 'test', key[:-1], key[:-2] + 'B=', key + ' '):
            self.assertRaisesRegex(ValueError, 'Nix public key', verify, good, invalid)


if __name__ == '__main__':
    unittest.main()
