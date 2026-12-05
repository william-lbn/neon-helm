import hashlib
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import Mock

from standard_control_carrier_recovery import check_resume, check_suspension, recovery_inputs, suspension_query


class CarrierRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.target = 'ep_' + 'a' * 16
        self.healthy = 'ep_' + 'b' * 16
        self.identity = dict(clusterUID='cluster', namespaceUID='namespace', release='neon')
        self.previous_catalog = dict(uid='original-secret', sha256='0' * 64)
        self.preview = dict(scope='catalog-only', candidateCatalog={'changed': True},
                            original=dict(self.identity, revision=4, manifestDigest='manifest',
                                          catalogUID=self.previous_catalog['uid'], catalogSHA256=self.previous_catalog['sha256']))
        self.sql = {ep: dict(rows=10, tls='verify-full', dataSHA256='1' * 64, identitySHA256='2' * 64, caSHA256='3' * 64)
                    for ep in (self.target, self.healthy)}
        self.last = dict(stage='maintenance-exit-recorded', targetRevision=4, original=self.identity.copy(),
                         verified=dict(revision=4, manifestDigest='manifest', sql=self.sql), originalSQL=self.sql,
                         catalogs={'candidate': self.previous_catalog})
        self.old = dict(endpoint=self.target, project='prj_'+'a'*16, branch='br_'+'b'*16, suspension='op_'+'c'*32,
                        vmUID='302abd60-44c6-4f9e-969c-b4662988a022', runnerUID='492922bb-7a4a-43f3-9fd4-ed41028a5501')
        self.contract = dict(forwardMigrations=[], carrierRecovery={'endpoints': [self.old]},
                             businessSQL=[dict(endpoint=ep, expectedRows=10, tenant='a'*32, timeline='b'*32) for ep in self.sql])
        self.closed = dict(self.old, operation=self.old['suspension'], state='suspended', drainResourceVersion='7',
                           tenant='a'*32, timeline='b'*32, namespace='data', vmName='compute')

    def inputs(self):
        raw = json.dumps(self.last).encode()
        self.contract['carrierRecovery']['previousReceiptSHA256'] = hashlib.sha256(raw).hexdigest()
        return recovery_inputs(self.contract, self.preview, raw)

    def test_retained_scope_uses_all_historical_sql(self):
        baseline, selected = self.inputs()
        self.assertEqual(baseline, self.sql)
        self.assertEqual(selected, {self.target: self.old})

    def test_rejects_broader_deployment(self):
        self.preview['scope'] = 'control-release'
        with self.assertRaisesRegex(ValueError, 'only the site runtime Catalog'):
            self.inputs()

    def test_rejects_other_revision(self):
        self.last['verified']['revision'] = 3
        with self.assertRaisesRegex(ValueError, 'different revision'):
            self.inputs()

    def test_rejects_omitting_a_protected_sql_endpoint(self):
        self.contract['businessSQL'].pop()
        with self.assertRaisesRegex(ValueError, 'protected business SQL scope'):
            self.inputs()

    def test_rejects_duplicate_source(self):
        self.contract['carrierRecovery']['endpoints'].append(self.old)
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            self.inputs()

    def test_only_exact_finished_native_suspension_qualifies(self):
        checks = self.contract['businessSQL'][0]
        self.assertEqual(check_suspension(self.old, self.closed, checks), self.closed)
        with self.assertRaisesRegex(ValueError, 'drain'):
            check_suspension(self.old, dict(self.closed, state='active'), checks)
        with self.assertRaisesRegex(ValueError, 'drain'):
            check_suspension(self.old, dict(self.closed, timeline='c'*32), checks)

    def test_operation_input_is_not_sql(self):
        with self.assertRaisesRegex(ValueError, 'query identity'):
            suspension_query(dict(self.old, suspension="op_' OR TRUE"))

    def test_default_legacy_flavor_still_requires_exact_new_images(self):
        runner = 'local/product/runner@sha256:'+'1'*64
        disk = 'local/product/guest@sha256:'+'2'*64
        row = dict(self.closed, state='active', pg=17, flavor=None, disk=disk, runner=runner,
                   vmUID='a24fabfe-5a2e-42b9-9471-9b5fa5747460')
        catalog = {'releases': [dict(default_flavor=True, creation=dict(postgres_version=17, flavor_id='standard',
                    namespace='data', image=disk, vm={'runner_image': runner}))]}
        self.assertEqual(check_resume(self.old, row, self.closed, catalog), row)
        with self.assertRaisesRegex(ValueError, 'different Guest or Runner'):
            check_resume(self.old, dict(row, runner='old'), self.closed, catalog)
        with self.assertRaisesRegex(ValueError, 'exact suspended endpoint'):
            check_resume(self.old, dict(row, vmUID=self.closed['vmUID']), self.closed, catalog)

    def test_catalog_ready_remains_a_pending_repair(self):
        spec = importlib.util.spec_from_file_location('upgrade_cli', Path(__file__).with_name('standard-control-upgrade.py'))
        upgrade = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(upgrade)
        site = upgrade.Site.__new__(upgrade.Site)
        site.inspect = Mock(return_value={'carrierRecoveryPending': {'revision': 5}, 'maintenanceExitReady': False})
        site.persist = Mock(side_effect=lambda row, stage, **detail: row.update(stage=stage, **detail))
        state = {'stage': 'helm-returned'}
        result = site.observe_apply(state)
        self.assertEqual(result['stage'], 'catalog-deployed-recovery-pending')
        self.assertFalse(result['maintenanceExitReady'])
        with self.assertRaisesRegex(ValueError, 'original business data are not verified'):
            site.finish(state, None)


if __name__ == '__main__':
    unittest.main()
