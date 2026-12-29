"""Shape checks on a private copy of the maintained public template. No site or installer."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import unittest

from standard_compute_sizing import activated, project, QUANTUM, _verify_group, _targets, _runner


def sample():
    raw = (Path(__file__).resolve().parents[1] / 'profiles/standard-site/runtime-catalog-template.json').read_bytes()
    template = json.loads(raw)
    row = template['releases'][0]
    bounds = deepcopy(row['bounds'])
    ceiling = bounds['max_cpu_milli']
    low = bounds['min_cpu_milli'] = ceiling - QUANTUM
    vm = row['creation']['vm']
    pod = vm['runner_pod_resources']
    sizes = [int(r['vm_memory_bytes']) >> 20 for r in vm['generic_guest']['supply']['targets']]
    cases = []
    for minimum, maximum in ((low, low), (low, ceiling), (ceiling, ceiling)):
        for i, left in enumerate(sizes):
            for right in sizes[i:]:
                selection = dict(min_cpu_milli=minimum, max_cpu_milli=maximum, min_memory_mib=left, max_memory_mib=right)
                runner = dict(pod)
                runner['cpu_request_milli'] -= ceiling - maximum
                runner['cpu_limit_milli'] = pod['cpu_limit_milli'] * maximum // ceiling
                runner['memory_request_bytes'] -= (sizes[-1] - right) << 20
                runner['memory_limit_bytes'] = runner['memory_request_bytes']
                cases.append(dict(bounds=selection, runner=runner, evidenceSHA256=sha256(str(len(cases)).encode()).hexdigest()))
    offer = dict(postgresVersion=row['creation']['postgres_version'], bounds=bounds, cases=cases,
                 runner_floor=deepcopy(cases[0]['runner']), default_bounds=deepcopy(cases[0]['bounds']))
    source = dict(commit='a'*40, tree='b'*40, image='registry.invalid/example/api@sha256:'+'c'*64,
                  template_sha=sha256(raw).hexdigest())
    approval = dict(apiVersion='neon-standard-compute-sizing/v1', profiles=[offer], controlPlaneCommit=source['commit'],
                    controlPlaneTree=source['tree'], apiWorkerImage=source['image'], templateSHA256=source['template_sha'])
    return template, approval, source


class ComputeSizing(unittest.TestCase):
    def test_original_ordinary_templates(self):
        base, _, _ = sample()
        checked = []
        for row in base['releases']:
            creation = row['creation']
            if creation['flavor_id'] != 'standard':
                with self.assertRaises(ValueError):
                    _targets(row)
                continue
            bounds = row['bounds']
            sizes = _targets(row)
            self.assertEqual((sizes[0], sizes[-1]), (bounds['min_memory_mib'], bounds['max_memory_mib']))
            pod = creation['vm']['runner_pod_resources']
            self.assertEqual(_runner(pod, bounds['max_cpu_milli'], sizes[-1]),
                             (pod['cpu_request_milli'], pod['cpu_limit_milli'], pod['memory_request_bytes']))
            checked.append(creation['postgres_version'])
        self.assertEqual(sorted(checked), [17, 18])

    def test_only_explicit_original_vectors_can_share_evidence(self):
        base, approval, source = sample()
        cases = approval['profiles'][0]['cases']
        first = cases[-1]
        other = next(c for c in cases if c is not first and c['runner'] == first['runner'])
        pin = other['evidenceSHA256'] = first['evidenceSHA256']
        _, groups = project(base, approval, **source)
        self.assertEqual(len(groups), len(cases) - 1)
        self.assertEqual(len(groups[pin]), 2)
        self.assertNotEqual(groups[pin][0]['bounds'], groups[pin][1]['bounds'])
        origin = {k: approval[k] for k in ('controlPlaneCommit', 'controlPlaneTree', 'apiWorkerImage', 'templateSHA256')}
        operation = '01234567-89ab-4cde-8fed-0123456789ab'
        keys = {k: sha256(k.encode()).hexdigest() for k in ('plan', 'vm', 'pod', 'node', 'birth', 'qualification', 'runner')}
        policy = dict(origin, apiVersion='neon-standard-compute-coverage/v1', status='QUALIFIED',
                      operationUUID=operation, evidence=deepcopy(keys), coverage=deepcopy(groups[pin][::-1]))
        keys['policy'] = sha256(b'policy').hexdigest()
        record = dict(origin, status='QUALIFIED', operationUUID=operation, evidence=keys)
        plan = dict(postgres_version=groups[pin][0]['postgresVersion'], flavor_id='standard', operation_uuid=operation,
                    vm=dict(protocol_version=5, runner_pod_resources=deepcopy(first['runner'])))
        documents = {v: {} for v in keys.values()}
        documents[keys['plan']] = plan
        documents[keys['policy']] = policy
        self.assertEqual(_verify_group(record, groups[pin], origin, documents.__getitem__), operation)
        for problem in ('omission', 'repeat', 'operation', 'image', 'raw', 'runner', 'floor', 'default', 'bounds'):
            docs = deepcopy(documents)
            proof = docs[keys['policy']]
            vectors = proof['coverage']
            if problem == 'omission':
                vectors.pop()
            elif problem == 'repeat':
                vectors[1] = vectors[0]
            elif problem == 'operation':
                proof['operationUUID'] = 'other'
            elif problem == 'image':
                proof['apiWorkerImage'] += '0'
            elif problem == 'raw':
                proof['evidence']['vm'] = keys['pod']
            elif problem == 'runner':
                docs[keys['plan']]['vm']['runner_pod_resources']['cpu_request_milli'] += 1
            elif problem == 'floor':
                vectors[0]['runner_floor']['memory_request_bytes'] += 1
            elif problem == 'default':
                vectors[0]['default_bounds']['min_memory_mib'] += 1
            else:
                vectors[0]['bounds']['max_memory_mib'] += 1
            with self.assertRaises(ValueError):
                _verify_group(record, groups[pin], origin, docs.__getitem__)

    def test_private_copy_and_historical_path(self):
        base, approval, source = sample()
        old = deepcopy(base)
        self.assertIs(activated(None, {}, base, source['template_sha']), base)
        result, proofs = project(base, approval, **source)
        offer = approval['profiles'][0]
        selected = result['releases'][0]
        self.assertEqual(len(proofs), len(offer['cases']))
        self.assertEqual(selected['compute_sizing']['default_bounds'], offer['default_bounds'])
        self.assertEqual(selected['compute_sizing']['runner_floor'], offer['runner_floor'])
        self.assertEqual(selected['bounds'], offer['bounds'])
        self.assertEqual(selected['creation'], old['releases'][0]['creation'])
        self.assertEqual(result['releases'][1:], old['releases'][1:])
        selected['compute_sizing']['runner_floor'].clear()
        self.assertTrue(offer['runner_floor'])
        self.assertEqual(base, old)

    def test_missing_repeated_or_unqualified_point(self):
        for key in ('missing', 'replay', 'duplicate', 'bounds', 'default', 'floor', 'runner'):
            base, approval, source = sample()
            offer = approval['profiles'][0]
            cases = offer['cases']
            if key == 'missing':
                cases.pop(1)
            elif key == 'replay':
                cases[1]['evidenceSHA256'] = cases[0]['evidenceSHA256']
            elif key == 'duplicate':
                cases[1]['bounds'] = cases[0]['bounds']
            elif key == 'bounds':
                offer['bounds']['max_memory_mib'] += 1
            elif key == 'default':
                offer['default_bounds']['max_memory_mib'] += 1
            elif key == 'floor':
                offer['runner_floor']['memory_limit_bytes'] += 1
            elif key == 'runner':
                cases[-1]['runner']['cpu_limit_milli'] -= 1
            with self.assertRaises(ValueError):
                project(base, approval, **source)

    def test_no_site_rollback_or_invented_supply(self):
        for key in ('node', 'otherControl', 'image', 'previous', 'supply', 'automatic', 'compact', 'cache', 'huge'):
            base, approval, source = sample()
            offer = approval['profiles'][0]
            vm = base['releases'][0]['creation']['vm']
            supply = vm['generic_guest']['supply']
            if key == 'node':
                offer['nodeSelector'] = {}
            elif key == 'otherControl':
                approval['controlPlaneCommit'] = 'd'*40
            elif key == 'image':
                approval['apiWorkerImage'] += '0'
            elif key == 'previous':
                supply['qualified_birth_version'] = 0
            elif key == 'supply':
                supply['targets'][0]['vm_memory_bytes'] = '1'
            elif key == 'automatic':
                supply['automatic']['targets'].pop()
            elif key == 'compact':
                vm['compact_boot'] = {}
            elif key == 'cache':
                supply['cache_allocation'] = {}
            elif key == 'huge':
                vm['resource_limits']['huge_pools'][0]['pages'] = '1'
            with self.assertRaises(ValueError):
                project(base, approval, **source)

    def test_fixed_pilot_keeps_the_public_release(self):
        from standard_compute_candidate import trial_catalog
        from standard_compute_candidate_test import first_shape
        base, approval, source = sample()
        public, _ = project(base, approval, **source)
        original = deepcopy(public)
        result = trial_catalog(public, first_shape()['candidates'])
        self.assertEqual(public, original)
        self.assertEqual(result['releases'][:-1], original['releases'])
        self.assertIn('compute_sizing', result['releases'][0])
        self.assertEqual(result['releases'][-1]['creation']['vm']['protocol_version'], 6)
        self.assertNotIn('compute_sizing', result['releases'][-1])


class RetainedSizing(unittest.TestCase):
    """Pure transformations of the maintained template. No installation or qualification receipts."""

    def test_projection_preserves_wiring_and_every_unselected_row(self):
        from standard_control_upgrade import _retained_sizing
        base, matrix, source = sample()
        projected, _ = project(base, matrix, **source)
        original = deepcopy(base)
        for row in original['releases']:
            row['region'] = 'selected-region'
            row['creation']['namespace'] = 'retained-namespace'
        before = deepcopy(original)
        result = _retained_sizing(base, projected, original)
        self.assertEqual(result['releases'][0]['bounds'], matrix['profiles'][0]['bounds'])
        self.assertEqual(result['releases'][0]['compute_sizing'], projected['releases'][0]['compute_sizing'])
        self.assertEqual(result['releases'][0]['creation'], original['releases'][0]['creation'])
        self.assertEqual(result['releases'][0]['region'], original['releases'][0]['region'])
        self.assertEqual(result['releases'][1:], original['releases'][1:])
        result['releases'][0]['compute_sizing'].clear()
        self.assertEqual(original, before)
        self.assertTrue(projected['releases'][0]['compute_sizing'])

    def test_only_a_complete_unsized_predecessor_is_eligible(self):
        from standard_control_upgrade import _retained_sizing
        base, matrix, source = sample()
        projected, _ = project(base, matrix, **source)
        for change in ('partial', 'extra', 'order', 'budget', 'typed', 'sized'):
            old = deepcopy(base)
            rows = old['releases']
            if change == 'partial':
                rows.pop()
            elif change == 'extra':
                rows.append(deepcopy(rows[0]))
            elif change == 'order':
                rows.reverse()
            elif change == 'budget':
                rows[0]['creation']['budget']['minimum_guest_memory_bytes'] += 1
            elif change == 'typed':
                rows[0]['default_flavor'] = 1
            else:
                old = projected
            with self.subTest(change), self.assertRaises(ValueError):
                _retained_sizing(base, projected, old)

    def test_projection_cannot_swap_carriers_or_change_another_flavor(self):
        from standard_control_upgrade import _retained_sizing
        base, matrix, source = sample()
        projected, _ = project(base, matrix, **source)
        for change in ('noop', 'order', 'huge', 'carrier', 'default'):
            new = deepcopy(projected)
            rows = new['releases']
            if change == 'noop':
                new = base
            elif change == 'order':
                rows.reverse()
            elif change == 'huge':
                rows[-1]['compute_sizing'] = rows[0]['compute_sizing']
            elif change == 'carrier':
                rows[0]['creation']['vm']['runner_image'] = rows[0]['creation']['image']
            else:
                rows[0]['default_flavor'] = False
            with self.subTest(change), self.assertRaises(ValueError):
                _retained_sizing(base, new, base)

    def test_missing_independent_pins_or_foundation_fail_closed(self):
        from standard_control_upgrade import project_sizing, sizing_review, validate_catalog
        self.assertIsNone(sizing_review(None, None))
        base, matrix, source = sample()
        pin = source['template_sha']
        for pair in ((pin, None), (None, pin), ('0'*64, pin), (pin, True)):
            with self.assertRaises(ValueError):
                sizing_review(*pair)
        with self.assertRaises(ValueError):
            project_sizing(None, base, {'approvalSHA256': pin})
        selected, _ = project(base, matrix, **source)
        with self.assertRaisesRegex(ValueError, 'Catalog-only'):
            validate_catalog({}, json.dumps(base).encode(), json.dumps(selected).encode(), None, sizing={})

    def test_legacy_upgrade_is_not_a_matrix_approval(self):
        from standard_control_upgrade import validate_catalog
        from standard_release_profile import encode
        base, matrix, source = sample()
        selected, _ = project(base, matrix, **source)
        for key in ('c1Release', 'dualFlavorRelease'):
            with self.subTest(key), self.assertRaisesRegex(ValueError, 'separate reviewed projection'):
                validate_catalog({key: {}}, encode(base), encode(selected), None)

    def test_exact_bytes_and_an_explicit_host_reservation_are_required(self):
        from standard_control_upgrade import _check_sizing_budget
        from standard_release_profile import document, encode
        base, matrix, source = sample()
        selected, _ = project(base, matrix, **source)
        site, _ = document(Path(__file__).resolve().parents[1] / 'profiles/standard-site/site.json')
        policy = deepcopy(site['hostPolicy'])
        policy['profile'].pop('system_cpu_millicores', None)
        with self.assertRaisesRegex(ValueError, 'Catalog differs'):
            _check_sizing_budget(selected, encode(selected) + b' ', policy)
        with self.assertRaisesRegex(RuntimeError, 'invalid unsigned counter'):
            _check_sizing_budget(selected, encode(selected), policy)


class RetainedSizingPool(unittest.TestCase):
    """Only in-memory identity, budget and fence checks. No cluster client or receipts."""

    def test_every_flavor_must_cover_the_complete_domain(self):
        from standard_control_upgrade import _check_pool_catalog
        from standard_release_profile import document
        catalog, _ = document(Path(__file__).resolve().parents[1] / 'profiles/standard-site/runtime-catalog-template.json')
        ns = catalog['releases'][0]['creation']['namespace']
        bindings = {'a': {'lease_name': 'first'}, 'b': {'lease_name': 'second'}}
        for row in catalog['releases']:
            vm = row['creation']['vm']
            vm['placement']['allowed_node_names'] = list(reversed(bindings))
            vm['generic_guest']['supply']['host_leases'] = [
                dict(namespace=ns, name=b['lease_name']) for b in bindings.values()]
        _check_pool_catalog(catalog, bindings, ns)
        for i, row in enumerate(catalog['releases']):
            for key in ('nodes', 'duplicate', 'leases', 'namespace', 'wrong'):
                altered = deepcopy(catalog)
                vm = altered['releases'][i]['creation']['vm']
                refs = vm['generic_guest']['supply']['host_leases']
                if key == 'nodes':
                    vm['placement']['allowed_node_names'].pop()
                elif key == 'duplicate':
                    refs[1] = refs[0]
                elif key == 'leases':
                    refs.pop()
                elif key == 'namespace':
                    refs[-1]['namespace'] += '-other'
                else:
                    refs[-1]['name'] += '-other'
                with self.subTest(i, key=key), self.assertRaises(ValueError):
                    _check_pool_catalog(altered, bindings, ns)

    def test_an_incomplete_protected_inventory_cannot_select_one_host(self):
        from standard_control_upgrade import require_pool_guards
        pool = {}
        resources = {}
        for name in ('a', 'b'):
            binding = dict(node_name=name, node_uid=name+'-uid', namespace='ns',
                           lease_name='lease-'+name, lease_uid='lease-'+name+'-uid')
            pool[name] = dict(binding=binding)
            resources['node', 'ns', name] = binding['node_uid']
            resources['lease', 'ns', binding['lease_name']] = binding['lease_uid']
        require_pool_guards(pool, resources)
        for key in resources:
            partial = resources.copy()
            partial.pop(key)
            with self.assertRaises(ValueError):
                require_pool_guards(pool, partial)
            partial[key] = 'replacement'
            with self.assertRaises(ValueError):
                require_pool_guards(pool, partial)

    def test_renewal_and_forward_accounting_preserve_the_pool(self):
        from standard_control_upgrade import _pool_progress
        from standard_site_test import HostActivationConfirmation, HostCPUActivation, m
        for data in (HostActivationConfirmation().fixture(), HostCPUActivation().snapshot()):
            first = m.physical_snapshot(*data)
            summary = _pool_progress(first, None)
            lease = next(iter(data[4].values()))
            lease['spec']['renewTime'] = '2026-01-01T00:00:09Z'
            self.assertEqual(_pool_progress(m.physical_snapshot(*data, prior=first), summary), summary)
            name = next(iter(first))
            self.assertFalse({'placements', 'holds', 'lease_floor'} & summary[name].keys())
            advanced = deepcopy(first)
            entry = advanced[name]
            entry['sequence'] = str(int(entry['sequence']) + 1)
            second = _pool_progress(advanced, summary)
            entry['lease_floor']['epoch'] = str(int(entry['lease_floor']['epoch']) + 1)
            entry['lease_floor']['holder_id'] += '-next'
            entry['sequence'] = str(int(entry['sequence']) + 1)
            third = _pool_progress(advanced, second)
            self.assertNotEqual(second, third)
            with self.assertRaises(ValueError):
                _pool_progress(first, third)

    def test_original_identity_and_fences_cannot_be_replaced(self):
        from standard_control_upgrade import _pool_progress
        from standard_site_test import HostActivationConfirmation, m
        first = m.physical_snapshot(*HostActivationConfirmation().fixture())
        prior = _pool_progress(first, None)
        name = next(iter(first))
        for key in ('membership', 'node', 'lease', 'origin', 'epoch', 'holder', 'sequence', 'rewrite'):
            current = deepcopy(first)
            model = current[name]
            if key == 'membership':
                current.clear()
            elif key in ('node', 'lease'):
                model['binding'][key+'_uid'] += '-replacement'
            elif key == 'origin':
                model['origin'] = '2'*32
            elif key == 'epoch':
                model['lease_floor']['epoch'] = '1'
            elif key == 'holder':
                model['lease_floor']['holder_id'] += '-other'
            elif key == 'sequence':
                model['sequence'] = '1'
            else:
                model['holds'].append({})
            with self.subTest(key), self.assertRaises(ValueError):
                _pool_progress(current, prior)
