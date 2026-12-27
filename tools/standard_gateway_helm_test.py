"""Only parsing and typed identity checks. No Helm, cluster, or subprocess."""
import unittest
import standard_gateway_helm as adapter


class GatewayInputs(unittest.TestCase):
    def test_identity_rejects_cli_options_and_path_segments(self):
        self.assertEqual(adapter._name('blue-2'), 'blue-2')
        for name in ('-n', '..', 'ns/release', 'test/', 'a' * 64, 'sp ace', ''):
            self.assertRaises(ValueError, adapter._name, name)

    def test_values_reject_duplicate_keys_and_nonfinite_fields(self):
        value = {'gateway': {'image': 'example.invalid/test'}}
        self.assertEqual(adapter._decode(adapter._wire(value)), value)
        for bad in (b'{"a":{"i":0,"i":1}}', b'{"size":1e900}', b'{"size":NaN}'):
            self.assertRaises(ValueError, adapter._decode, bad)

    def test_inventory_requires_complete_typed_same_namespace_lists(self):
        row = dict(metadata=dict(namespace='area'))
        args = ('v1', 'Service', 'area')
        data = dict(kind='ServiceList', apiVersion='v1', items=[row], metadata=dict(resourceVersion='1'))
        checked = adapter._inventory(data, *args)
        self.assertEqual(checked['items'][0]['kind'], 'Service')
        for change in (dict(kind='List'), dict(apiVersion='v2'),
                       dict(items=[dict(row, metadata=dict(namespace='other'))]),
                       dict(items=[dict(row, kind='Pod')]),
                       dict(metadata=dict(resourceVersion='1', remainingItemCount=1)),
                       dict(metadata={'resourceVersion': '1', 'continue': 'next'}),
                       dict(metadata={})):
            self.assertRaises(ValueError, adapter._inventory, dict(data, **change), *args)

    def test_history_requires_untruncated_deployed_head(self):
        row = dict(revision=1, chart=adapter.gw.CHART, status='deployed')
        self.assertEqual(adapter._revision([row], 1), 1)
        self.assertRaises(ValueError, adapter._revision, [row], 2)
        self.assertRaises(ValueError, adapter._revision, [dict(row, revision=2)], 1)
        self.assertRaises(ValueError, adapter._revision, [dict(row, status='pending-upgrade')], 1)
        self.assertRaises(ValueError, adapter._revision, [row], True)

    def test_rollout_and_rollback_use_separate_write_budget(self):
        io = object.__new__(adapter.GatewayHelm)
        io.timeout = 13
        self.assertEqual(io._duration(True), 13)
        self.assertEqual(io._options(write=True), io._options())
        io.write_timeout = 137
        self.assertEqual(io._duration(False), 13)
        self.assertEqual(io._duration(True), 137)
        self.assertEqual(io._options(), ['--no-hooks', '--wait', '--timeout', '13s', '--history-max', '0'])
        self.assertEqual(io._options(write=True),
                         ['--no-hooks', '--wait', '--timeout', '137s', '--history-max', '0'])

    def test_unconfirmed_revision_cannot_be_used_as_a_deployed_head(self):
        row = dict(revision=1, chart=adapter.gw.CHART, status='deployed')
        previous = dict(row, status='superseded')
        for status in ('failed', 'pending-upgrade', 'pending-rollback'):
            self.assertRaises(ValueError, adapter._revision, [previous, dict(row, revision=2, status=status)], 1)
        self.assertEqual(adapter._revision([previous, dict(row, revision=2)], 1), 2)


class GatewayHelmPreviewCI(unittest.TestCase):
    """CI only. Exercise the real preview and evidence path using local response bytes."""

    def setUp(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        class Preview(adapter.GatewayHelm):
            def __init__(self, work):
                self.name, self.ns, self.work = 'gateway', 'area', work
                self.timeout = 30
                self.lock = dict(clusterUID='cluster', namespaceUID='namespace')
                self.tools = {'helm': {'sha256': 'c'*64}}
                self._prepared = None

            def _identity(self):
                return dict(self.lock)

            def _history(self):
                return [dict(revision=i, chart=adapter.gw.CHART, status='deployed' if i == 4 else 'superseded')
                        for i in range(1, 5)]

            def _helm(self, *args, body=None, write=False):
                if write or args[0] != 'upgrade' or '--dry-run=server' not in args or body != self.expected:
                    raise AssertionError('Unexpected Helm operation')
                return self.reply

        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.io = Preview(Path(tmp.name).resolve())
        self.chart = {'Chart.yaml': b'name: example\n', adapter.gw.TEMPLATE: b'# example\n'}
        self.values = dict(enabled=True, limits={'workers': 1})
        self.io.expected = adapter._wire(self.values)
        self.release = dict(name=self.io.name, namespace=self.io.ns, version=5,
                            config={'limits': {'workers': 1}, 'enabled': True},
                            manifest='apiVersion: v1\nkind: Service\nmetadata: {name: gateway}\n')

    def preview(self, release):
        # Preserve response field order to exercise canonical comparison.
        import json
        self.io.reply = json.dumps(release).encode()
        return self.io.preview('labels', self.chart, self.values)

    def reject(self, release):
        self.assertIsNotNone(self.io._prepared)
        with self.assertRaises(ValueError):
            self.preview(release)
        self.assertIsNone(self.io._prepared)

    def test_uses_next_revision_and_exact_user_config(self):
        result = self.preview(self.release)
        self.assertEqual(self.io._prepared['revision'], 5)
        self.assertEqual(self.io._prepared['valuesSHA256'], adapter.gw.digest(self.values))
        self.assertEqual(result['evidenceSHA256'], adapter.gw.digest(self.io._prepared))
        self.assertEqual(result['manifest'], self.release['manifest'].encode())

    def test_rejects_missing_stale_skipped_and_untyped_revision(self):
        for version in (None, True, '5', 5.0, 4, 6):
            with self.subTest(version=version):
                self.preview(self.release)
                self.reject(dict(self.release, version=version))
        self.preview(self.release)
        self.reject({k: v for k, v in self.release.items() if k != 'version'})

    def test_rejects_config_drift_even_with_identical_manifest(self):
        for value in (None, [], {}, dict(self.values, extra=False), dict(self.values, enabled=1),
                      dict(self.values, limits={'workers': 1.0}), dict(self.values, limits={'workers': 2})):
            with self.subTest(config=value):
                self.preview(self.release)
                self.reject(dict(self.release, config=value))
        self.preview(self.release)
        self.reject({k: v for k, v in self.release.items() if k != 'config'})
