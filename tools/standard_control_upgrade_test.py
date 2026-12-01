import copy
import json
import unittest

import yaml

from standard_control_upgrade import candidate_values, control_changes, manifest_digest, site_images


class ControlUpgrade(unittest.TestCase):
    def setUp(self):
        self.roles = ('api', 'worker', 'web')
        self.images = {role: 'internal.test/repo/image@sha256:' + ('1' if role == 'web' else '2') * 64
                       for role in self.roles}
        self.before = []
        self.after = []
        for role in self.roles:
            labels = {'helm.sh/chart': 'control-1', 'app.kubernetes.io/instance': 'tenant-control',
                      'app.kubernetes.io/component': role}
            container = {'name': role, 'image': 'old/' + role}
            if role == 'api':
                container['env'] = [{'name': 'NEON_DSGA_RUNTIME_CATALOG',
                                     'valueFrom': {'secretKeyRef': {'name': 'old-catalog', 'key': 'catalog.json'}}}]
            obj = {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': {'name': 'custom-' + role},
                   'spec': {'template': {'metadata': {'labels': labels},
                                         'spec': {'containers': [container]}}}}
            self.before.append(obj)
            changed = copy.deepcopy(obj)
            template = changed['spec']['template']
            template['metadata']['labels']['helm.sh/chart'] = 'control-2'
            template['spec']['containers'][0]['image'] = self.images[role]
            if role == 'api':
                template['spec']['containers'][0]['env'][0]['valueFrom']['secretKeyRef']['name'] = 'new-catalog'
            self.after.append(changed)
        service = {'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'name': 'db'}, 'spec': {'ports': [{'port': 5432}]}}
        self.before.append(service)
        self.after.append(copy.deepcopy(service))

    def compare(self):
        return control_changes(yaml.safe_dump_all(self.before), yaml.safe_dump_all(self.after), 'site-a',
                               'tenant-control', 'control-1', 'control-2', self.images, 'old-catalog', 'new-catalog')

    def test_exact_changes_with_custom_names_and_reordered_resources(self):
        self.after.reverse()
        diff = self.compare()
        self.assertEqual(diff['objects'], 4)
        self.assertEqual(diff['workloads']['worker']['name'], 'custom-worker')
        self.assertEqual(len(diff['chartLabelChanges']), 3)

    def test_service_port_is_outside_control_upgrade(self):
        self.after[-1]['spec']['ports'][0]['port'] = 9000
        with self.assertRaisesRegex(ValueError, 'Unexpected change'):
            self.compare()

    def test_image_pin_does_not_allow_other_env_or_reference_changes(self):
        ref = self.after[0]['spec']['template']['spec']['containers'][0]['env'][0]['valueFrom']['secretKeyRef']
        ref['optional'] = True
        with self.assertRaisesRegex(ValueError, 'Catalog'):
            self.compare()

    def test_actual_registry_pin_is_required_on_each_role(self):
        self.after[1]['spec']['template']['spec']['containers'][0]['image'] = 'tag:mutable'
        with self.assertRaisesRegex(ValueError, 'image for worker'):
            self.compare()

    def test_new_or_duplicate_resources_are_rejected(self):
        self.after.append(self.after[-1])
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            self.compare()
        self.after.pop()
        self.after.pop()
        with self.assertRaisesRegex(ValueError, 'create or remove'):
            self.compare()

    def test_other_release_cannot_satisfy_the_required_role(self):
        for obj in (self.before[2], self.after[2]):
            obj['spec']['template']['metadata']['labels']['app.kubernetes.io/instance'] = 'foreign'
        with self.assertRaises(ValueError):
            self.compare()

    def test_original_secret_and_site_values_are_preserved_by_default(self):
        values = {'api': {'image': {'reference': 'old'}, 'cookieSecure': True},
                  'web': {'image': {'reference': 'old'}}, 'dsga': {'runtimeCatalogSecret': 'bound'}, 'site': 'test'}
        saved = json.dumps(values, sort_keys=True)
        wanted = candidate_values(values, self.images, 'bound')
        self.assertEqual(json.dumps(values, sort_keys=True), saved)
        self.assertTrue(wanted['api']['cookieSecure'])
        self.assertEqual(wanted['dsga'], values['dsga'])

    def test_registry_relocation_preserves_api_worker_identity(self):
        pinned = {'web': 'registry.invalid/product/web@sha256:' + '1' * 64,
                  'apiWorker': 'registry.invalid/product/api@sha256:' + '2' * 64}
        lock = {'c1Release': {'workloadImages': pinned}}
        images = site_images(lock, 'site.registry:5000')
        self.assertEqual(images['api'], images['worker'])
        self.assertTrue(images['web'].startswith('site.registry:5000/product/'))
        pinned['web'] = 'registry.invalid/product/web:some-tag'
        with self.assertRaises(ValueError):
            site_images(lock, 'site.registry:5000')

    def test_manifest_identity_ignores_order_but_includes_content(self):
        def identity(items):
            return manifest_digest(yaml.safe_dump_all(items), 'site-a')
        self.assertEqual(identity(self.before), identity(reversed(self.before)))
        self.assertNotEqual(identity(self.before), identity(self.after))


if __name__ == '__main__':
    unittest.main()
