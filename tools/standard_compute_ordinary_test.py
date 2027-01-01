"""Only the two committed ordinary templates. No cluster, credentials or operation fixtures."""
from copy import deepcopy
import json
from pathlib import Path
import re
import unittest

from standard_cache_capacity import GRANULE
from standard_compute_ordinary import ordinary_row, _placement, _chart_inputs, verify_carrier, verify_pilot_source
from standard_compute_ordinary import REQUEST, CONTRACT, COMMITTED_REQUEST, COMMITTED_CONTRACT, trial_contract
from standard_compute_sizing import QUANTUM


def catalog():
    path = Path(__file__).resolve().parents[1] / 'profiles/standard-site/runtime-catalog-template.json'
    return json.loads(path.read_bytes())['releases']


def offer_from(row):
    # Derive a synthetic interval from the actual source. Never an admission receipt.
    c = row['creation']
    vm = c['vm']
    supply = vm['generic_guest']['supply']
    envelope = deepcopy(row['bounds'])
    high = envelope['max_cpu_milli']
    low = envelope['min_cpu_milli'] = high - QUANTUM
    top = deepcopy(vm['runner_pod_resources'])
    floor = deepcopy(top)
    floor.update(cpu_request_milli=low, cpu_limit_milli=low)
    targets = [dict(entry, buffers=p['buffers']) for entry, p in
               zip(supply['targets'], supply['automatic']['targets'], strict=True)]
    return dict(region=row['region'], postgresVersion=c['postgres_version'], bounds=envelope,
                default_bounds=deepcopy(envelope), runner_floor=floor, runner_ceiling=top,
                non_buffer_reserve_bytes=c['budget']['non_buffer_reserve_bytes'],
                outside_upper_bytes=vm['resource_limits']['outside_upper_bytes'], targets=targets)


class PilotSource(unittest.TestCase):
    def test_same_checkout_keeps_its_real_parent(self):
        commit, tree, parent = 'a'*40, 'b'*40, 'c'*40
        pilot = dict(source=commit, sourceTree=tree, sourceParent=parent,
                     harborReceiptSHA256='d'*64, image='registry.invalid/neon/pilot@sha256:'+'e'*64)
        source = dict(controlPlaneCommit=commit, controlPlaneTree=tree)
        lock = dict(controlPlaneCommit=commit, dualFlavorRelease=dict(source=source),
                    controlRelease=dict(qualifiedComputePilot=deepcopy(pilot)), qualifiedComputePilot=pilot)
        base = 'sha256:'+'f'*64
        request = dict(pilotMaterialSHA256=pilot['harborReceiptSHA256'], site=dict(image='api@'+base))
        material = dict(source_commit=commit, source_tree=tree, source_parent=parent,
                        image=pilot['image'], base_manifest=base)
        verify_carrier(lock, request, material)
        for field in ('source_commit', 'source_tree', 'source_parent', 'image', 'base_manifest'):
            with self.subTest(field=field), self.assertRaises(ValueError):
                verify_carrier(lock, request, dict(material, **{field: '1'*40}))
        with self.assertRaises(ValueError):
            verify_carrier(lock, dict(request, pilotMaterialSHA256='1'*64), material)
        lock['controlRelease']['qualifiedComputePilot']['sourceParent'] = '1'*40
        with self.assertRaises(ValueError):
            verify_carrier(lock, request, material)

    def test_direct_child_preserves_historical_source(self):
        verify_pilot_source('a'*40, None, 'b'*40, 'c'*40, 'a'*40)

    def test_unrelated_commit_never_inherits_a_tree(self):
        with self.assertRaises(ValueError):
            verify_pilot_source('a'*40, 'b'*40, 'c'*40, 'b'*40, 'd'*40)

    def test_integrated_checkout_rejects_invalid_identity(self):
        control = 'a'*40
        tree = 'b'*40
        parent = 'c'*40
        for key, value in (('control_tree', None), ('control_tree', 'd'*40), ('parent', control),
                           ('parent', '0'*40), ('parent', None), ('tree', ''), ('control', 'a'*39)):
            with self.subTest(field=key, invalid=value), self.assertRaises(ValueError):
                inputs = dict(control=control, control_tree=tree, commit=control, tree=tree, parent=parent)
                inputs[key] = value
                verify_pilot_source(**inputs)


def committed_offer(row):
    offer = offer_from(row)
    top = offer['runner_ceiling']
    top['cpu_limit_milli'] = top['cpu_request_milli']
    default = offer['default_bounds']
    default['max_cpu_milli'] = default['min_cpu_milli']
    return offer


class OrdinaryCommittedTrial(unittest.TestCase):
    def test_ordinary_trial_contract_is_explicit(self):
        self.assertEqual(trial_contract(REQUEST), CONTRACT)
        self.assertEqual(trial_contract(COMMITTED_REQUEST), COMMITTED_CONTRACT)
        for version in (None, '', CONTRACT, COMMITTED_CONTRACT, REQUEST + ' '):
            with self.assertRaises(ValueError):
                trial_contract(version)

    def test_ordinary_trial_keeps_authority_and_reservation_separate(self):
        sources = [r for r in catalog() if r['creation']['flavor_id'] == 'standard']
        self.assertEqual({r['creation']['postgres_version'] for r in sources}, {17, 18})
        for source in sources:
            offer = committed_offer(source)
            before = deepcopy((source, offer))
            for cpu in ('min_cpu_milli', 'max_cpu_milli'):
                n = offer['bounds'][cpu]
                selection = dict(offer['bounds'], min_cpu_milli=n, max_cpu_milli=n)
                actual = ordinary_row(source, offer, selection, contract=COMMITTED_CONTRACT)
                original = ordinary_row(source, offer, selection)
                original['creation']['vm'].update(protocol_version=6, runtime_contract_version=1)
                self.assertEqual(actual, original)
                self.assertNotIn('automatic_cpu', actual['compute_sizing'])
                self.assertEqual((source, offer), before)
            # A single measured CPU is valid without inventing a second one.
            offer['bounds']['min_cpu_milli'] = n
            offer['runner_floor'].update(cpu_request_milli=n, cpu_limit_milli=n)
            offer['default_bounds'].update(min_cpu_milli=n, max_cpu_milli=n)
            self.assertEqual(ordinary_row(source, offer, selection, contract=COMMITTED_CONTRACT)['bounds'],
                             selection)
            with self.assertRaises(ValueError):
                ordinary_row(source, offer, selection)

    def test_ordinary_trial_denies_implicit_cpu_grants(self):
        source = next(r for r in catalog() if r['creation']['flavor_id'] == 'standard')
        offer = committed_offer(source)
        choice = offer['default_bounds']
        for section in ('runner_floor', 'runner_ceiling'):
            burst = deepcopy(offer)
            burst[section]['cpu_limit_milli'] += QUANTUM
            with self.assertRaises(ValueError):
                ordinary_row(source, burst, choice, contract=COMMITTED_CONTRACT)
        for request, selected in [(offer, offer['bounds']), (dict(offer, default_bounds=offer['bounds']), choice)]:
            with self.assertRaisesRegex(ValueError, 'CPU interval'):
                ordinary_row(source, request, selected, contract=COMMITTED_CONTRACT)
        with self.assertRaises(ValueError):
            ordinary_row(source, dict(offer, automatic_cpu={}), choice, contract=COMMITTED_CONTRACT)
        with self.assertRaises(ValueError):
            ordinary_row(source, offer, choice, contract='unknown')
        for key in ('runner_envelope', 'private_prewarm'):
            modified = deepcopy(source)
            modified['creation']['vm'][key] = {}
            with self.assertRaisesRegex(ValueError, 'guaranteed CPU'):
                ordinary_row(modified, offer, choice, contract=COMMITTED_CONTRACT)


class OrdinaryTrial(unittest.TestCase):
    def test_public_catalog_does_not_change(self):
        rows = catalog()
        previous = deepcopy(rows)
        for source in rows:
            if source['creation']['flavor_id'] != 'standard':
                continue
            offer = offer_from(source)
            before = deepcopy(offer)
            row = ordinary_row(source, offer, offer['bounds'])
            c = row['creation']
            self.assertEqual(c['flavor_id'], 'standard')
            self.assertTrue(row['default_flavor'])
            self.assertEqual(c['vm']['protocol_version'], 5)
            self.assertNotIn('runtime_contract_version', c['vm'])
            self.assertEqual(row['compute_sizing']['default_bounds'], offer['default_bounds'])
            self.assertEqual(c['vm']['placement'], source['creation']['vm']['placement'])
            supply = c['vm']['generic_guest']['supply']
            self.assertEqual(supply['automatic']['minimumVMMemoryBytes'], supply['targets'][0]['vm_memory_bytes'])
            self.assertEqual(supply['automatic']['maximumVMMemoryBytes'], supply['targets'][-1]['vm_memory_bytes'])
            row['compute_sizing']['runner_floor'].clear()
            c['vm']['runner_pod_resources'].clear()
            supply['targets'][0].clear()
            self.assertEqual(before, offer)
        self.assertEqual(previous, rows)

    def test_selected_vector_cannot_extend_the_trial(self):
        source = catalog()[0]
        offer = offer_from(source)
        fixed = dict(offer['bounds'])
        fixed.update(min_cpu_milli=fixed['max_cpu_milli'], min_memory_mib=fixed['max_memory_mib'])
        self.assertEqual(ordinary_row(source, offer, fixed)['bounds'], offer['bounds'])
        with self.assertRaises(ValueError):
            ordinary_row(source, offer, dict(fixed, max_cpu_milli=fixed['max_cpu_milli']+QUANTUM))
        with self.assertRaises(ValueError):
            ordinary_row(source, offer, dict(fixed, min_memory_mib=fixed['min_memory_mib']-1))
        offer['default_bounds']['min_cpu_milli'] = True
        with self.assertRaises(ValueError):
            ordinary_row(source, offer, fixed)

    def test_rejects_a_larger_birth_that_breaks_the_low_budget(self):
        source = catalog()[0]
        offer = offer_from(source)
        low = int(offer['targets'][0]['vm_memory_bytes'])
        offer['targets'][-1]['normal_memory_max_bytes'] = str(low - int(offer['outside_upper_bytes']) + GRANULE)
        with self.assertRaisesRegex(ValueError, 'cannot start'):
            ordinary_row(source, offer, offer['bounds'])

    def test_refuses_unsafe_buffer_and_runner_values(self):
        source = catalog()[0]
        candidate = offer_from(source)
        for alter in ('buffers', 'outside', 'reserve', 'floor', 'ceiling', 'tier', 'unaligned'):
            offer = deepcopy(candidate)
            if alter == 'buffers':
                offer['targets'][0]['buffers'] += 1
            elif alter == 'outside':
                offer['outside_upper_bytes'] = '0'
            elif alter == 'reserve':
                offer['non_buffer_reserve_bytes'] = int(offer['targets'][0]['vm_memory_bytes'])
            elif alter == 'floor':
                offer['runner_floor']['cpu_limit_milli'] -= 1
            elif alter == 'ceiling':
                offer['runner_ceiling']['memory_request_bytes'] -= 1
            elif alter == 'unaligned':
                target = offer['targets'][-1]
                target['normal_memory_max_bytes'] = str(int(target['normal_memory_max_bytes']) - 1)
            else:
                offer['targets'].reverse()
            with self.assertRaises(ValueError):
                ordinary_row(source, offer, offer['bounds'])

    def test_forbids_other_variants_and_unreviewed_fields(self):
        source = catalog()[0]
        offer = offer_from(source)
        for field in ('placement', 'scheduler_name', 'image', 'policy_templates', 'host_leases', 'cache_allocation'):
            with self.assertRaises(ValueError):
                ordinary_row(source, dict(offer, **{field: {}}), offer['bounds'])
        for row in catalog():
            if row['creation']['flavor_id'] == 'standard':
                row['creation']['vm']['protocol_version'] = 6
            with self.assertRaises(ValueError):
                ordinary_row(row, offer, offer['bounds'])
        with self.assertRaises(ValueError):
            _placement(source, {}, {})

    def test_no_new_qualification_for_the_same_resource_profile(self):
        source = catalog()[0]
        offer = offer_from(source)
        prior = ordinary_row(source, offer, offer['bounds'])
        before = deepcopy(prior)
        with self.assertRaisesRegex(ValueError, 'not a new qualification'):
            ordinary_row(prior, offer, offer['bounds'])
        self.assertEqual(prior, before)

    def test_names_follow_the_pilot_chart(self):
        schema = Path(__file__).resolve().parents[1] / 'charts/neon-compute-pilot/values.schema.json'
        fields = json.loads(schema.read_bytes())['properties']
        rules = {k: fields[k] for k in ('apiSecret', 'credentialsSecret', 'serviceAccount')}
        rules['namespace'] = fields['contract']['properties']['namespace']
        image = 'registry.invalid:5000/pilot@sha256:' + 'a'*64
        valid = ('a', '9', '0123', 'on', 'true', 'null', 'a--b', 'a' + '-'*61 + '9')
        invalid = ('', 'a'*64, 'a'*253, 'a.b', 'a..b', '-a', 'a-', 'a_b', 'A', 'a\n', 3, True, None)
        for field, rule in rules.items():
            self.assertEqual((rule['type'], rule['maxLength']), ('string', 63))
            for label in valid + invalid:
                allowed = type(label) is str and len(label) <= rule['maxLength'] and bool(re.fullmatch(rule['pattern'], label))
                self.assertEqual(allowed, label in valid)
                current = dict(namespace='work', apiSecret='api', serviceAccount='runner', publicCatalog=dict(name='catalog'))
                cred = dict(name='private', uid='original')
                if field == 'credentialsSecret':
                    cred['name'] = label
                else:
                    current[field] = label
                if allowed:
                    _chart_inputs(current, cred, image)
                else:
                    with self.assertRaisesRegex(ValueError, 'DNS label'):
                        _chart_inputs(current, cred, image)

    def test_private_credential_and_pilot_image(self):
        current = dict(namespace='work', apiSecret='api', serviceAccount='runner', publicCatalog=dict(name='catalog'))
        image = 'registry.invalid:5000/pilot@sha256:' + 'a'*64
        for name, uid in (('api', 'original'), ('catalog', 'original'), ('private', ''), ('private', 1)):
            with self.assertRaisesRegex(ValueError, 'Dedicated credential'):
                _chart_inputs(current, dict(name=name, uid=uid), image)
        cred = dict(name='private', uid='original')
        _chart_inputs(current, cred, image)
        for invalid in ('pilot:latest', image[:-1], image.upper(), image + '\n', None):
            with self.assertRaisesRegex(ValueError, 'digest-pinned image'):
                _chart_inputs(current, cred, invalid)

    def test_job_quotes_dns_labels(self):
        path = Path(__file__).resolve().parents[1] / 'charts/neon-compute-pilot/templates/job.yaml'
        actions = re.findall(r'{{\s*([^{}]+?)\s*}}', path.read_text(encoding='utf-8'))
        for field, count in (('.Release.Namespace', 2), ('.Values.apiSecret', 2),
                             ('.Values.serviceAccount', 1), ('.Values.credentialsSecret', 1)):
            uses = [a for a in actions if field in a and not a.startswith('- if ')]
            self.assertEqual(len(uses), count)
            for action in uses:
                self.assertTrue(action.endswith(field + ' | quote'))
