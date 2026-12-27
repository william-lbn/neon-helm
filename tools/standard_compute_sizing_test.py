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
