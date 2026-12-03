import copy
import unittest

import yaml

from standard_contract import ready_control_policy
from standard_control_upgrade import candidate_values, control_changes, pitr_env


class HistoricalRestorePolicy(unittest.TestCase):
    def setUp(self):
        self.release = 'site-control'
        self.namespace = 'site-workload'
        self.chart = 'control-1'
        self.roles = ('api', 'worker', 'web')
        self.images = {role: f'local.test/neon/{role}@sha256:' + '1' * 64 for role in self.roles}
        self.old = []
        for role in self.roles:
            container = {'name': role, 'image': self.images[role]}
            if role in ('api', 'worker'):
                container['env'] = [{'name': 'NEON_V2_PITR_ENABLED', 'value': 'false'},
                                    {'name': 'NEON_V2_CREATE_ENABLED', 'value': 'true'}]
            if role == 'api':
                container['env'].append({'name': 'NEON_DSGA_RUNTIME_CATALOG',
                                         'valueFrom': {'secretKeyRef': {'name': 'original', 'key': 'catalog.json'}}})
            self.old.append({'apiVersion': 'apps/v1', 'kind': 'Deployment',
                             'metadata': {'name': f'{self.release}-{role}'},
                             'spec': {'template': {'metadata': {'labels': {'app.kubernetes.io/instance': self.release,
                                                                           'app.kubernetes.io/component': role}},
                                                   'spec': {'containers': [container]}}}})
        self.new = copy.deepcopy(self.old)
        for i in (0, 1):
            self.container(i)['env'][0]['value'] = 'true'

    def container(self, index):
        return self.new[index]['spec']['template']['spec']['containers'][0]

    def compare(self, **kwargs):
        return control_changes(yaml.safe_dump_all(self.old), yaml.safe_dump_all(self.new), self.namespace, self.release,
                               self.chart, self.chart, self.images, 'original', 'original', **kwargs)

    def test_install_activates_pitr_with_the_existing_resource_creation_step(self):
        values = {'api': {'creationEnabled': False, 'pitrEnabled': False}, 'dsga': {}}
        ready_control_policy(values, {'pitrEnabled': True})
        self.assertEqual(values['api'], {'creationEnabled': True, 'pitrEnabled': True})
        self.assertEqual(values['dsga'], {'createEnabled': True, 'suspensionEnabled': True})
        ready_control_policy(values, {'pitrEnabled': False})
        self.assertIs(values['api']['pitrEnabled'], False)
        snapshot = copy.deepcopy(values)
        ready_control_policy(values, {})
        self.assertEqual(values, snapshot)
        with self.assertRaisesRegex(RuntimeError, 'pitrEnabled'):
            ready_control_policy(values, {'pitrEnabled': 'true'})
        self.assertEqual(values, snapshot)

    def test_separate_activation_only_changes_api_and_worker_env(self):
        result = self.compare(enable_pitr=True)
        self.assertEqual(result['objects'], 3)
        self.assertEqual(result['chartLabelChanges'], [])
        self.assertTrue(all(d['previous'] == d['candidate'] for d in result['workloads'].values()))

    def test_same_changes_rejected_without_explicit_activation(self):
        with self.assertRaisesRegex(ValueError, 'Unexpected change'):
            self.compare()

    def test_unexpected_env_change_is_rejected(self):
        self.container(1)['env'][1]['value'] = 'false'
        with self.assertRaisesRegex(ValueError, 'Unexpected change'):
            self.compare(enable_pitr=True)

    def test_duplicate_or_missing_policy_is_rejected(self):
        signal = self.container(1)['env'][0]
        self.container(1)['env'].append(signal)
        with self.assertRaisesRegex(ValueError, 'workload setting differs'):
            self.compare(enable_pitr=True)
        self.container(1)['env'] = []
        with self.assertRaisesRegex(ValueError, 'workload setting differs'):
            self.compare(enable_pitr=True)

    def test_literal_only(self):
        self.container(0)['env'][0] = {'name': 'NEON_V2_PITR_ENABLED', 'valueFrom': {}}
        with self.assertRaisesRegex(ValueError, 'workload setting differs'):
            pitr_env(self.container(0), True)

    def test_values_preserve_the_original_and_only_enable_disabled_policy(self):
        values = {'api': {'creationEnabled': True, 'image': {'reference': self.images['api']}},
                  'web': {'image': {'reference': self.images['web']}}, 'dsga': {'runtimeCatalogSecret': 'original'}}
        wanted = candidate_values(values, self.images, 'original', enable_pitr=True)
        self.assertIs(wanted['api']['pitrEnabled'], True)
        self.assertNotIn('pitrEnabled', values['api'])
        self.assertEqual(candidate_values(wanted, self.images, 'original'), wanted)
        with self.assertRaisesRegex(ValueError, 'disabled PITR'):
            candidate_values(wanted, self.images, 'original', enable_pitr=True)
        values['api']['creationEnabled'] = False
        with self.assertRaisesRegex(ValueError, 'enabled creation'):
            candidate_values(values, self.images, 'original', enable_pitr=True)


if __name__ == '__main__':
    unittest.main()
