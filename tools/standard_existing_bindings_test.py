"""Pure rules over maintained public templates. No site state, receipts or cluster fixtures."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from standard_compute_sizing import project
from standard_compute_sizing_test import sample
from standard_control_upgrade import _retained_sizing
from standard_existing_bindings import (
    _access_role, _base_projection, _check_rows, _distinct_secrets, _object, _regions, _unchanged,
    validate_catalog,
)
from standard_release_profile import encode


def public():
    base, approval, source = sample()
    effective, _ = project(base, approval, **source)
    return base, effective


def profile():
    return json.loads((Path(__file__).resolve().parents[1] / 'profiles/standard-site/site.json').read_bytes())


class ExistingSizingBindings(unittest.TestCase):
    def test_complete_issued_projection_reproduces_the_unchanged_matrix(self):
        template, effective = public()
        held = deepcopy(effective)
        for row in held['releases']:
            row['region'] += '-relocated'
            row['creation']['namespace'] += '-relocated'
        old = deepcopy(held)
        base = _base_projection(template, held)
        self.assertNotIn('compute_sizing', base['releases'][0])
        self.assertEqual(base['releases'][0]['bounds'], template['releases'][0]['bounds'])
        issued = _retained_sizing(template, effective, base)
        self.assertEqual(issued, old)
        # The original installer may have serialized the same contents compactly.
        raw = json.dumps(held, separators=(',', ':')).encode()
        _unchanged(raw, raw, issued)
        with self.assertRaises(ValueError):
            _unchanged(raw, encode(held), issued)
        self.assertEqual(held, old)

    def test_retention_never_normalizes_an_unapproved_change(self):
        template, effective = public()
        for field in ('bounds', 'floor', 'default', 'carrier', 'type', 'unknown', 'row', 'order', 'loss'):
            changed = deepcopy(effective)
            rows = changed['releases']
            row = rows[0]
            choice = row['compute_sizing']
            if field == 'bounds':
                row['bounds']['min_cpu_milli'] += 1
            elif field == 'floor':
                choice['runner_floor']['cpu_request_milli'] += 1
            elif field == 'default':
                choice['default_bounds']['max_memory_mib'] += 1
            elif field == 'carrier':
                rows[-1]['creation']['image'] = row['creation']['image']
            elif field == 'type':
                row['default_flavor'] = 1
            elif field == 'unknown':
                row['unapproved'] = True
            elif field == 'row':
                rows.pop()
            elif field == 'order':
                rows.reverse()
            else:
                del row['compute_sizing']
            with self.subTest(field), self.assertRaises(ValueError):
                base = _base_projection(template, changed)
                issued = _retained_sizing(template, effective, base)
                _unchanged(encode(changed), encode(changed), issued)

    def test_reuse_requires_review_and_never_activates_through_control_release(self):
        template, effective = public()
        old, raw = encode(template), encode(effective)
        for scope, held, candidate, path in (
                ('control-release', raw, raw, None),
                ('control-release', raw, old, None),
                ('control-release', raw, raw, Path('replacement')),
                ('catalog-only', raw, raw, None)):
            with self.subTest(scope, path=path), self.assertRaisesRegex(ValueError, 'Retaining sizing'):
                validate_catalog({}, held, candidate, None, scope=scope, catalog_file=path)
        with self.assertRaisesRegex(ValueError, 'First activation'):
            validate_catalog({}, old, raw, None, scope='control-release', catalog_file=None, sizing={})
        with self.assertRaises(ValueError):
            _object(b'{"releases": [], "releases": []}')

    def test_storage_service_and_observer_are_not_interchangeable(self):
        template, effective = public()
        site = profile()
        regions = _regions(template)
        expected = template['releases'][0]['creation']['storage']
        role = template['releases'][0]['creation']['vm']['generic_guest']['supply']['node_read_cluster_role']
        _check_rows(effective['releases'], site, regions, role, expected)
        for field in expected:
            rows = deepcopy(effective['releases'])
            original = expected[field]
            alternate = original + '-other' if isinstance(original, str) else original + 1
            rows[-1]['creation']['storage'][field] = alternate
            with self.subTest(field), self.assertRaises(ValueError):
                _check_rows(rows, site, regions, role, expected)
        rows = deepcopy(effective['releases'])
        rows[0]['creation']['storage']['protocol_version'] = True
        with self.assertRaises(ValueError):
            _check_rows(rows, site, regions, role, expected)

    def test_distinct_storage_roles_cannot_alias_one_name_or_identity(self):
        root = Path(__file__).resolve().parents[1] / 'profiles/standard-site'
        template = json.loads((root / 'runtime-catalog-template.json').read_bytes())
        observer = json.loads((root / 'values/adapter.json').read_bytes())['storageManagement']['profile']
        server = json.loads((root / 'values/core.json').read_bytes())['storageController']['management']
        client = template['releases'][0]['creation']['storage']
        names = client['credential_secret_name'], observer['credential_secret_name'], server['authSecret']
        # Separate symbolic indices for the uniqueness rule, no receipt or Secret objects.
        keys = [dict(credential_secret_name=value, credential_secret_uid=str(i)) for i, value in enumerate(names)]
        _distinct_secrets(*keys)
        for field in keys[0]:
            for i in range(len(keys)):
                changed = deepcopy(keys)
                changed[i][field] = keys[i-1][field]
                with self.subTest(field, i=i), self.assertRaises(ValueError):
                    _distinct_secrets(*changed)
                changed[i][field] = ''
                with self.subTest(field, empty=i), self.assertRaises(ValueError):
                    _distinct_secrets(*changed)

    def test_all_rows_remain_in_the_original_site_and_image_project(self):
        template, effective = public()
        site = profile()
        regions = _regions(template)
        storage = template['releases'][0]['creation']['storage']
        role = _access_role(site)
        for row in effective['releases']:
            row['creation']['vm']['generic_guest']['supply']['node_read_cluster_role'] = role
        _check_rows(effective['releases'], site, regions, role, storage)
        for key in ('region', 'namespace', 'platform_namespace', 'agent_namespace',
                    'node_read_cluster_role', 'runner_image', 'qualifier_image'):
            rows = deepcopy(effective['releases'])
            creation = rows[-1]['creation']
            vm = creation['vm']
            supply = vm['generic_guest']['supply']
            if key == 'region':
                rows[-1][key] += '-other'
            elif key == 'namespace':
                creation[key] += '-other'
            elif key.endswith('_image'):
                holder = vm if key in vm else supply
                holder[key] = site['registry'] + '/other/' + holder[key].rsplit('/', 1)[1]
            else:
                supply[key] += '-other'
            with self.subTest(key), self.assertRaises(ValueError):
                _check_rows(rows, site, regions, role, storage)
        with self.assertRaises(ValueError):
            _regions(dict(releases=template['releases'] * 2))

    def test_long_runtime_access_names_keep_the_installers_collision_guard(self):
        site = profile()
        prefix = site['namespaces']['platform'] + '-' + site['releases']['runtime-access']['release']
        self.assertEqual(_access_role(site), prefix + '-nodes')
        site['namespaces']['platform'] += '-long' * 6
        first = _access_role(site)
        site['namespaces']['platform'] += '-other'
        second = _access_role(site)
        self.assertNotEqual(first, second)
        self.assertEqual(first[:35], second[:35])
        self.assertTrue(first.endswith('-nodes'))
