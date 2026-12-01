import copy
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from standard_object_entries import entries_for_site, preflight_entries
from standard_sql_service_test import PROFILE, generate


class ObjectEntrances(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = json.loads((PROFILE / 'site-input.example.json').read_text())
        self.entries = {
            's3': {'origin': 'https://10.2.3.4:31304', 'nodePort': 31304},
            'minioConsole': {'origin': 'https://ops.private:31305', 'nodePort': 31305, 'nodeName': 'node-ops',
                             'sourceCIDRs': ['10.22.0.0/24']}}
        self.settings.update(consoleService={'type': 'NodePort', 'nodePort': 31303},
                             consolePublicOrigin='https://10.2.3.4:31303', objectEntrances=self.entries,
                             allowLabHTTPObjectStorage=True, kubeconfig=str(self.root / 'kubeconfig'))

    def site(self):
        config = generate(self.settings, self.root / 'site', PROFILE)
        values = {k: json.loads((config.parent / 'values' / (k + '.json')).read_text()) for k in ('control', 'core')}
        return SimpleNamespace(config=json.loads(config.read_text()), values=values, kube=Mock())

    def validate(self, entries):
        return entries_for_site(entries, 'site', self.settings['consoleService'], self.settings['consolePublicOrigin'],
                                {'type': 'NodePort', 'nodePort': 31306})

    def test_enabled_original_storage_and_receiver(self):
        site = self.site()
        entries = site.values['control']['objectEntrances']
        store = site.values['control']['objectStorage']
        self.assertEqual(store['existingSecret'], site.values['core']['minio']['productStorage']['existingSecret'])
        self.assertEqual(store['s3']['origin'], entries['s3']['origin'])
        self.assertEqual(store['s3']['serviceType'], 'ClusterIP')
        self.assertFalse(store['s3']['labHTTP'])
        self.assertEqual(site.values['core']['minio']['browserRedirectURL'], entries['minioConsole']['origin'])
        self.assertEqual(len({site.values['control']['web']['tlsSecret'], entries['s3']['tlsSecret'],
                              entries['minioConsole']['tlsSecret']}), 3)
        node = {'metadata': {'labels': {'kubernetes.io/hostname': 'node-ops'}},
                'status': {'addresses': [{'type': 'InternalIP', 'address': '10.2.3.7'}]}}
        site.kube.side_effect = lambda *args: node if 'node' in args else {'items': []}
        with patch('standard_object_entries.socket.getaddrinfo', return_value=[(None, None, None, None, ('10.2.3.7', 0))]):
            preflight_entries(site)
        with patch('standard_object_entries.socket.getaddrinfo', return_value=[(None, None, None, None, ('10.2.3.8', 0))]):
            with self.assertRaisesRegex(ValueError, 'InternalIP'):
                preflight_entries(site)
        site.kube.side_effect = lambda *args: {'items': [{'spec': {'healthCheckNodePort': 31305}}]}
        with self.assertRaisesRegex(RuntimeError, 'NodePort'):
            preflight_entries(site)

    def test_s3_independent_and_admin_cannot_reuse_cookie_host(self):
        self.settings['objectEntrances'] = {'s3': self.entries['s3']}
        site = self.site()
        self.assertNotIn('browserRedirectURL', site.values['core']['minio'])
        for role, change in [
                ('minioConsole', {'origin':'https://10.2.3.4:31305'}),
                ('minioConsole', {'sourceCIDRs':['0.0.0.0/0']}),
                ('minioConsole', {'sourceCIDRs':['10.1.2.3/24']}),
                ('s3', {'nodePort':31306, 'origin':'https://s3.private:31306'}),
                ('s3', {'origin':'https://s3.private:31304/extra'})]:
            edges = copy.deepcopy(self.entries)
            edges[role].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.validate(edges)

    def test_ops_only_leaves_tenant_feature_settings_unchanged(self):
        self.settings['objectEntrances'] = {'minioConsole': self.entries['minioConsole']}
        control = self.site().values['control']
        self.assertFalse(control['backendCredentials']['enabled'])
        self.assertFalse(control['objectStorage']['enabled'])

    def test_default_site_creates_no_object_nodeport(self):
        del self.settings['objectEntrances']
        site = self.site()
        self.assertNotIn('objectEntrances', site.values['control'])
        self.assertEqual(site.values['core']['minio']['service']['type'], 'ClusterIP')
        preflight_entries(site)
        site.kube.assert_not_called()
