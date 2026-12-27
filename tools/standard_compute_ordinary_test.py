"""Only the two committed ordinary templates. No cluster, credentials or operation fixtures."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from standard_cache_capacity import GRANULE
from standard_compute_ordinary import ordinary_row, _placement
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
