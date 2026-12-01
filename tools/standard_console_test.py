import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import urllib.request
from types import SimpleNamespace
from unittest.mock import Mock

from standard_console import NoLoginRedirect, console_client, console_identity, install_console_certificate
from standard_sql_service_test import PROFILE, generate, load_tool


class ConsoleTLS(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.service = {'type': 'NodePort', 'nodePort': 31443}
        self.origin = 'https://10.42.18.2:31443'
        self.identity = console_identity(self.origin, self.service, 'example')

    def test_site_binds_origin_tls_values_and_secure_cookies(self):
        settings = json.loads((PROFILE / 'site-input.example.json').read_text())
        settings.update(consoleService=self.service, consolePublicOrigin=self.origin,
                        allowLabHTTPObjectStorage=True, kubeconfig=str(self.root / 'kubeconfig'))
        site_path = generate(settings, self.root / 'out', PROFILE)
        self.assertEqual(json.loads(site_path.read_text())['consolePublicOrigin'], self.origin)
        control = json.loads((site_path.parent / 'values/control.json').read_text())
        self.assertEqual(control['web']['tlsSecret'], console_identity(self.origin, self.service, settings['name'])['secret'])
        self.assertIs(control['api']['cookieSecure'], True)
        self.assertEqual(control['service']['port'], 443)

    def test_ip_dns_and_invalid_origins(self):
        self.assertEqual(self.identity['san'], 'IP:10.42.18.2')
        for host, san in [('Console.Internal', 'DNS:console.internal'), ('[fd12::8]', 'IP:fd12::8')]:
            self.assertEqual(console_identity('https://' + host + ':31443', self.service, 'example')['san'], san)
        for origin in ['http://example:31443', 'https://bad:pw@example:31443', 'https://example:31443/path',
                       'https://example:31443?x', 'https://example:31443#x', 'https://example:99999',
                       'https://127.0.0.1:31443', 'https://example:31444', 'https://example:31443\n',
                       'https://[::1]outside:31443', 'https://1.2.3.999:31443']:
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                console_identity(origin, self.service, 'example')

    def test_certificate_chain_and_client_bind_to_one_install(self):
        site = SimpleNamespace(state=self.root, config={'name': 'example'}, report={})
        site.command = lambda *args: subprocess.check_output(args, stderr=subprocess.PIPE, timeout=15)
        site.rootCA = lambda name: load_tool('standard-site').Site.rootCA(site, name)
        site.secret = Mock(return_value={'metadata': {'uid': 'original-uid'}})
        site.save = Mock()
        install_console_certificate(site, self.identity)
        name, material = site.secret.call_args.args
        self.assertEqual(set(material), {'tls.key', 'tls.crt'})
        self.assertTrue(site.secret.call_args.kwargs['immutable'])
        self.assertEqual(name, self.identity['secret'])
        site.report.update(site='example', createdResources=[
            {'namespace': 'product', 'kind': 'Secret', 'name': name, 'uid': 'original-uid'}])
        receipt = self.root / 'receipt.json'
        receipt.write_text(json.dumps(site.report))
        values = {'web': {'tlsSecret': name}, 'api': {'cookieSecure': True}, 'service': self.service}
        kube = Mock(side_effect=AssertionError('Unexpected API bypass'))
        entry = {'namespace': 'product', 'release': 'control'}
        base, _, opener = console_client(receipt, values, entry, kube)
        self.assertEqual(base, self.origin)
        self.assertTrue(any(isinstance(handler, NoLoginRedirect) for handler in opener.handlers))
        handler = next(h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler))
        self.assertTrue(handler._context.check_hostname)
        self.assertEqual(len(handler._context.get_ca_certs()), 1)
        wrongly_bound = copy.deepcopy(site.report)
        wrongly_bound['consoleAccess']['secretUID'] = 'different-install'
        receipt.write_text(json.dumps(wrongly_bound))
        with self.assertRaisesRegex(RuntimeError, 'identity differs'):
            console_client(receipt, values, entry, kube)
        receipt.write_text(json.dumps(site.report))
        (self.root / 'pki/console-root.crt').write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError, 'CA changed'):
            console_client(receipt, values, entry, kube)

    def test_legacy_site_uses_its_existing_internal_api(self):
        receipt = self.root / 'receipt.json'
        receipt.write_text('{}')
        kube = Mock(return_value={'spec': {'clusterIP': 'fd00::1', 'ports': [{'port': 8788}]}})
        base, _, _ = console_client(receipt, {'web': {}}, {'namespace': 'db', 'release': 'cp'}, kube)
        self.assertEqual(base, 'http://[fd00::1]:8788')
        kube.assert_called_once_with('-n', 'db', 'get', 'service', 'cp-api')
