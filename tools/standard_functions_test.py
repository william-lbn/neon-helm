"""Pure site contract checks. Runtime qualification must use actual site evidence."""
import copy
import unittest
from types import SimpleNamespace

from standard_console import console_identity
from standard_functions import address, configure, platform_input, validate_site


class FunctionSiteTest(unittest.TestCase):
    def setUp(self):
        self.config = dict(name='test', namespaces=dict(workload='apps'), clusterDomain='site.internal',
                           releases=dict(control=dict(release='tenant'), core=dict(release='core')),
                           registry='registry.invalid:5000', imageProject='site/project',
                           consolePublicOrigin='https://console.example.invalid:30123',
                           allowLabHTTPObjectStorage=False, objectStorageTransport='site-tls')
        service = dict(type='NodePort', nodePort=30123, port=443)
        secret = console_identity(self.config['consolePublicOrigin'], service, self.config['name'])['secret']
        self.control = dict(service=service, web=dict(tlsSecret=secret),
                            api=dict(cookieSecure=True, replicaCount=1, pgTLSMode='verify-full',
                                     pgCASecret='proxy-ca', proxyHost='proxy.apps.svc.site.internal', proxyPort=5440),
                            worker=dict(enabled=True, replicaCount=1),
                            objectStorage=dict(enabled=True, existingSecret='private',
                                               internalTLS=dict(caSecret='ca', minioDNS='minio.apps.svc.site.internal')),
                            functions=dict(enabled=False))
        self.site = SimpleNamespace(config=self.config, values=dict(
            control=self.control, core=dict(proxy=dict(service=dict(port=5440)))))
        self.core = self.site.values['core']
        self.core['minio'] = dict(existingSecret='administrator',
                                  productStorage=dict(enabled=True, existingSecret='private', bucket='products'),
                                  internalTLS=dict(caSecret='ca', serverDNS='minio.apps.svc.site.internal'))
        self.policy = dict(image='registry.invalid:5000/site/project/control-functions-vm@sha256:' + 'a'*64,
                           dnsService=dict(namespace='infrastructure', name='dns'))
        self.proxy = dict(metadata=dict(name='proxy', namespace='apps', uid='p', annotations={
            'meta.helm.sh/release-name': 'core', 'meta.helm.sh/release-namespace': 'apps'}),
            spec=dict(clusterIP='172.21.0.12', selector=dict(app='proxy'), ports=[dict(port=5440, name='postgres')]))
        self.dns = dict(metadata=dict(name='dns', namespace='infrastructure', uid='d'),
                        spec=dict(clusterIP='10.89.1.8', ports=[dict(protocol=p, port=53) for p in ('UDP','TCP')]))

    def test_opt_in_and_trust_separation(self):
        self.assertEqual(validate_site(self.site), set())
        configure(self.control, self.config, self.policy, self.core)
        self.assertEqual(validate_site(self.site), {self.policy['image']})
        settings = self.control['functions']
        self.assertEqual(settings['objectEvents'], dict(enabled=True, privateOnly=True))
        self.assertEqual(settings['proxyCASecret'], self.control['api']['pgCASecret'])
        self.assertNotEqual(settings['existingConfigSecret'], settings['existingIssuerSecret'])
        settings['existingConfigSecret'] = settings['existingIssuerSecret']
        with self.assertRaises(ValueError):
            validate_site(self.site)

    def test_runtime_uses_bound_services(self):
        configure(self.control, self.config, self.policy, self.core)
        runtime = platform_input(self.control, self.config, self.proxy, self.dns, 'test')
        self.assertEqual(runtime['vm_image'], self.policy['image'])
        self.assertEqual(runtime['node_name'], '')
        self.assertEqual(runtime['proxy_address'], '172.21.0.12:5440')
        self.assertEqual(runtime['proxy_hostname'], self.control['api']['proxyHost'])
        self.assertEqual(runtime['artifact_origin'], 'https://tenant-control-functions-artifact.apps.svc.site.internal:8790')
        self.assertEqual(runtime['dns_address'], '10.89.1.8')
        self.assertEqual({k for k, v in runtime.items() if str(v).startswith('/run/functions-issuer/')},
                         {'guest_key_file', 'artifact_certificate_file', 'artifact_key_file'})

    def test_unbound_image_or_operator_override(self):
        for changes in (dict(nodeName='test'), dict(dnsService=dict(name='dns', namespace='other/path')),
                        dict(image=self.policy['image'].replace('/site/', '/elsewhere/')),
                        dict(image=self.policy['image'].replace('control-functions-vm', 'control-api')),
                        dict(image=self.policy['image'].split('@')[0] + ':latest')):
            with self.assertRaises(ValueError):
                configure(self.control, self.config, dict(self.policy, **changes), self.core)
        self.assertNotIn('functions', self.config)

    def test_reject_insecure_or_unfenced_policy(self):
        for group, field, value in [('api', 'pgTLSMode', 'require'), ('api', 'replicaCount', True),
                                    ('worker', 'replicaCount', 2), ('objectStorage', 'internalTLS', {}),
                                    ('functions', 'edge', dict(enabled=True)),
                                    ('functions', 'publicHTTP', dict(origin='https://other.invalid'))]:
            control = copy.deepcopy(self.control)
            control[group][field] = value
            with self.assertRaises(ValueError):
                configure(control, self.config, self.policy, self.core)
        self.assertNotIn('functions', self.config)

    def test_proxy_identity_and_ports(self):
        configure(self.control, self.config, self.policy, self.core)
        for section, field, value in [('metadata','annotations', {}), ('metadata','deletionTimestamp','now'),
                                      ('spec','selector',{}), ('spec','ports',[dict(port=5440, name='metrics')])]:
            changed = copy.deepcopy(self.proxy)
            changed[section][field] = value
            with self.assertRaises(ValueError):
                platform_input(self.control, self.config, changed, self.dns, 'test')
        self.control['api']['proxyPort'] += 1
        with self.assertRaises(ValueError):
            validate_site(self.site)

    def test_dns_private_address_and_transports(self):
        required = {('UDP', 53), ('TCP', 53)}
        for bad in ['0.0.0.0','127.0.0.1','192.0.2.1','169.254.1.1','::1','None','9.9.9.9']:
            invalid = copy.deepcopy(self.dns)
            invalid['spec']['clusterIP'] = bad
            with self.assertRaises(ValueError):
                address(invalid, 'infrastructure', 'dns', required)
        self.dns['spec']['ports'].pop()
        with self.assertRaises(ValueError):
            address(self.dns, 'infrastructure', 'dns', required)

    def test_binding_drift(self):
        configure(self.control, self.config, self.policy, self.core)
        self.config['functions']['dnsService']['name'] = 'replacement'
        self.assertEqual(self.policy['dnsService']['name'], 'dns')
        with self.assertRaises(ValueError):
            validate_site(self.site)

    def test_disabled_registry_diagnosis(self):
        self.site.values = {}
        self.assertEqual(validate_site(self.site), set())

    def test_explicit_request_without_control(self):
        self.site.values = {}
        self.config['functions'] = self.policy
        with self.assertRaisesRegex(ValueError, 'requires control values'):
            validate_site(self.site)

    def test_private_store_without_s3_entrance(self):
        storage = self.control['objectStorage']
        storage.update(enabled=False, existingSecret='', s3=dict(enabled=False, origin=''))
        before = copy.deepcopy(storage['s3'])
        configure(self.control, self.config, self.policy, self.core)
        self.assertEqual(validate_site(self.site), {self.policy['image']})
        bound = self.control['objectStorage']
        self.assertTrue(bound['enabled'])
        self.assertEqual(bound['existingSecret'], self.core['minio']['productStorage']['existingSecret'])
        self.assertEqual(bound['s3'], before)
        self.assertNotIn('objectEntrances', self.control)

    def test_private_store_keeps_existing_entry(self):
        s3 = dict(enabled=True, origin='https://storage.example.invalid')
        self.control['objectStorage']['s3'] = dict(s3)
        configure(self.control, self.config, self.policy, self.core)
        self.assertEqual(self.control['objectStorage']['s3'], s3)
        self.assertEqual(validate_site(self.site), {self.policy['image']})

    def test_private_store_rejects_root_or_disabled_product(self):
        for changes in (dict(existingSecret='administrator'), dict(enabled=False), dict(bucket=''), dict(existingSecret='')):
            core = copy.deepcopy(self.core)
            core['minio']['productStorage'].update(changes)
            with self.assertRaises(ValueError):
                configure(self.control, self.config, self.policy, core)
        self.assertNotIn('functions', self.config)

    def test_private_store_requires_matching_tls_identity(self):
        for changes in (dict(caSecret='foreign'), dict(serverDNS='somewhere.invalid')):
            core = copy.deepcopy(self.core)
            core['minio']['internalTLS'].update(changes)
            with self.assertRaises(ValueError):
                configure(self.control, self.config, self.policy, core)
        self.assertNotIn('functions', self.config)

    def test_private_store_rejects_drift(self):
        configure(self.control, self.config, self.policy, self.core)
        self.control['objectStorage']['existingSecret'] = 'other'
        with self.assertRaises(ValueError):
            validate_site(self.site)
        with self.assertRaises(ValueError):
            configure(self.control, self.config, self.policy, self.core)

    def test_private_store_rejected_policy_is_atomic(self):
        self.control['objectStorage'].update(enabled=False, existingSecret='')
        self.control['functions']['schedules'] = dict(enabled=True)
        before = copy.deepcopy(self.control)
        with self.assertRaises(ValueError):
            configure(self.control, self.config, self.policy, self.core)
        self.assertEqual(self.control, before)
        self.assertNotIn('functions', self.config)
