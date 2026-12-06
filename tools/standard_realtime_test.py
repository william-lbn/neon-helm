import copy
from types import SimpleNamespace
import unittest

from standard_console import console_identity
from standard_realtime import configure, credential_namespace, validate_site


class RealtimeSiteTest(unittest.TestCase):
    def setUp(self):
        self.config = {'name': 'fixture', 'namespaces': {'workload': 'workload', 'platform': 'neon-control-platform'},
                       'consolePublicOrigin': 'https://console.example.invalid:30123'}
        service = {'type': 'NodePort', 'nodePort': 30123, 'port': 443}
        tls_secret = console_identity(self.config['consolePublicOrigin'], service, self.config['name'])['secret']
        self.control = {'service': service, 'web': {'tlsSecret': tls_secret},
                        'api': {'cookieSecure': True, 'pgTLSMode': 'verify-full', 'pgCASecret': 'writer-ca'},
                        'worker': {'enabled': True}, 'backendCredentials': {'enabled': False},
                        'realtime': {'enabled': False}}
        self.catalog = {'releases': [{'creation': {'postgres_version': major, 'vm': {'generic_guest': {'protocol_version': 2}}}}
                                     for major in (17, 18)]}
        self.policy = {'subscriptionLimit': 32, 'sourceLimit': 8, 'slotWALKeepMiB': 128}

    def configure(self):
        configure(self.control, self.config, self.catalog, self.policy)

    def site(self, existing=None, created=()):
        return SimpleNamespace(values={'control': self.control}, config=self.config,
                               ns=self.config['namespaces'], report={'createdResources': created},
                               get=lambda kind, name: existing)

    def test_realtime_only_owns_keyring_and_covers_pg17_and_pg18(self):
        self.configure()
        self.assertTrue(self.control['backendCredentials']['enabled'])
        self.assertEqual(self.control['backendCredentials']['existingSecret'], 'neon-backend-keyring')
        self.assertEqual(self.control['realtime']['credentialNamespace'], self.config['namespaces']['realtime'])
        self.assertEqual([release['creation']['slot_wal_keep_mib'] for release in self.catalog['releases']], [128, 128])
        validate_site(self.site(), self.catalog)

    def test_preserves_existing_s3_keyring(self):
        self.control['backendCredentials'].update(enabled=True, existingSecret='neon-object-backend-keyring')
        self.configure()
        self.assertEqual(self.control['backendCredentials']['existingSecret'], 'neon-object-backend-keyring')

    def test_default_disabled_is_unchanged(self):
        before = copy.deepcopy((self.control, self.config, self.catalog))
        validate_site(self.site(), self.catalog)
        self.assertEqual((self.control, self.config, self.catalog), before)

    def test_limits_are_explicit_positive_integers(self):
        original = self.policy.copy()
        for key, bad in (('subscriptionLimit', True), ('sourceLimit', 0), ('slotWALKeepMiB', 2**31), ('misspelling', 1)):
            with self.subTest(key=key, bad=bad):
                self.policy = dict(original, **{key: bad})
                with self.assertRaises(ValueError):
                    self.configure()
        self.assertNotIn('realtime', self.config)

    def test_rejects_untrusted_console_or_sql(self):
        self.config['consolePublicOrigin'] = 'http://console.example.invalid:30123'
        with self.assertRaises(ValueError):
            self.configure()
        self.config['consolePublicOrigin'] = 'https://console.example.invalid:30123'
        self.control['api']['pgTLSMode'] = 'require'
        with self.assertRaises(ValueError):
            self.configure()

    def test_does_not_override_nonmatching_frozen_writer_policy(self):
        self.catalog['releases'][-1]['creation']['slot_wal_keep_mib'] = 512
        with self.assertRaisesRegex(ValueError, 'finite WAL budget'):
            self.configure()
        self.assertNotIn('slot_wal_keep_mib', self.catalog['releases'][0]['creation'])

    def test_preflight_rejects_frozen_policy_drift_and_foreign_namespace(self):
        self.configure()
        existing = {'metadata': {'uid': 'original'}}
        namespace = self.config['namespaces']['realtime']
        created = [{'kind': 'Namespace', 'name': namespace, 'uid': 'original'}]
        validate_site(self.site(existing, created), self.catalog)
        with self.assertRaisesRegex(ValueError, 'must be created'):
            validate_site(self.site(existing), self.catalog)
        self.control['realtime']['sourceLimit'] += 1
        with self.assertRaisesRegex(ValueError, 'differs'):
            validate_site(self.site(existing, created), self.catalog)

    def test_long_names_remain_distinct_and_dns_safe(self):
        one, two = (credential_namespace('a' * 62 + end) for end in '12')
        self.assertNotEqual(one, two)
        self.assertLessEqual(len(one), 63)
        self.assertRegex(one, r'^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?$')
