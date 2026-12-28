import copy
from pathlib import Path
import tempfile
import unittest

from standard_compute_candidate import node_millicores, qualification_catalog
from standard_compute_profiles_test import PROFILE,load,parts
import json


def first_shape():
    base,plan,facts,flavor=parts()
    vm=plan['vm'];supply=vm['generic_guest']['supply'];resources=vm['runner_pod_resources']
    row={'postgresVersion':17,'id':flavor,'cpuMilli':facts['cpu'],'memoryMiB':facts['memory']>>20,
         'memorySlotBytes':facts['slot'],'budget':plan['budget'],'resourceLimits':vm['resource_limits'],
         'runnerMemoryRequestBytes':resources['memory_request_bytes'],'runnerMemoryLimitBytes':resources['memory_limit_bytes'],
         'supplyTargets':supply['targets'],'automatic':supply['automatic']}
    return {'apiVersion':'neon-isolated-compute-qualification/v1','clusterUID':'c9939c59-1ff1-4aa6-8833-a07237d8b46f','candidates':[row]}


def host_example():
    site=load('standard-site')
    node={'metadata':{'name':'compute-a','uid':'11e85cd5-4136-4f67-80b0-b8d563befc62','resourceVersion':'1'},
          'status':{'capacity':{'cpu':'16','memory':'32Gi'},'allocatable':{'cpu':'15500m','memory':'30Gi'}}}
    binding={'node_name':node['metadata']['name'],'node_uid':node['metadata']['uid'],'namespace':'neon-test','lease_name':'compute-a-lease','lease_uid':'eec09b01-f6ec-4777-ba7d-7b46ede4e2c4'}
    profile={'cpu_accounting_version':1,'system_cpu_millicores':'750','id':'qualification','scheduler_name':'autoscale-scheduler','vm_overhead_bytes':str(3<<30),'pod_overhead_bytes':str(16<<20)}
    return site,node,binding,profile


class Candidate(unittest.TestCase):
    def setUp(self):
        self.settings=json.loads((PROFILE/'site-input.example.json').read_bytes())
        self.settings.update(systemCPUMillicores=750,allowLabHTTPObjectStorage=True)
    def test_new_cluster_generation_without_any_released_shape(self):
        with tempfile.TemporaryDirectory() as d:
            outfile=load('standard-init').generate(self.settings,Path(d)/'site',PROFILE,first_shape())
            cfg=json.loads(outfile.read_bytes())
            self.assertEqual(cfg['computeQualification']['purpose'],'isolated-first-birth')
            self.assertEqual(cfg['hostPolicy']['profile']['system_cpu_millicores'],'750')
            cat=json.loads((outfile.parent/cfg['catalogTemplate']).read_bytes())
            self.assertEqual(cat['releases'][-1]['bounds']['max_cpu_milli'],4000)
            self.assertFalse(cat['releases'][-1]['default_flavor'])
            self.assertNotIn('qualificationSHA256',cat['releases'][-1])
    def test_first_birth_runner_memory_budget(self):
        catalog = json.loads((PROFILE/'runtime-catalog-template.json').read_bytes())
        manifest = first_shape()
        item = manifest['candidates'][0]
        floor = item['runnerMemoryRequestBytes']
        for request in (floor, floor+1):
            item.update(runnerMemoryRequestBytes=request, runnerMemoryLimitBytes=request)
            rows, _ = qualification_catalog(catalog, self.settings, manifest)
            runner = rows['releases'][-1]['creation']['vm']['runner_pod_resources']
            self.assertEqual((runner['memory_request_bytes'], runner['memory_limit_bytes']), (request, request))
            self.assertEqual(rows['releases'][:-1], catalog['releases'])
        for request, limit in ((floor, floor+1), (floor+1, floor), (floor-1, floor-1),
                               (1 << 63, 1 << 63), (floor, float(floor))):
            item.update(runnerMemoryRequestBytes=request, runnerMemoryLimitBytes=limit)
            with self.assertRaisesRegex(ValueError, 'First-birth bounds or Pod resources invalid'):
                qualification_catalog(catalog, self.settings, manifest)

    def test_isolation_and_budget_rejections(self):
        catalog=json.loads((PROFILE/'runtime-catalog-template.json').read_bytes())
        for name in ('ports','cluster','small','huge','slot','no-reserve','mix'):
            site=copy.deepcopy(self.settings);manifest=first_shape();row=manifest['candidates'][0]
            if name=='ports':site['consoleService']={'type':'NodePort','nodePort':30232}
            if name=='cluster':manifest['clusterUID']=''
            if name=='small':row.update(memoryMiB=1024,cpuMilli=500)
            if name=='huge':row['resourceLimits']['huge_pools'][0]['pages']='4'
            if name=='slot':row['memorySlotBytes']=10<<20
            if name=='mix':site['computeProfiles']=[{'postgresVersion':17,'id':'other'}]
            with self.subTest(name=name),self.assertRaises(ValueError):
                if name=='no-reserve':
                    site.pop('systemCPUMillicores')
                    with tempfile.TemporaryDirectory() as d:load('standard-init').generate(site,Path(d)/'site',PROFILE,manifest)
                else:qualification_catalog(catalog,site,manifest)
    def test_exact_node_policy_and_reserved_cpu(self):
        site,node,binding,profile=host_example()
        row=site.host_bootstrap_row(node,binding,profile,str(4<<30));b=row['kubernetes_budget']
        self.assertEqual([b[k] for k in ('protocol_version','capacity_cpu_millicores','allocatable_cpu_millicores')],[2,'16000','15500'])
        old={k:v for k,v in profile.items() if k not in ('cpu_accounting_version','system_cpu_millicores')}
        self.assertNotEqual(site.host_bootstrap_row(node,binding,old,str(4<<30))['kubernetes_budget']['profile_sha256'],b['profile_sha256'])
        for invalid in ('0','0.0001','12u','1Ti'):
            with self.assertRaises(ValueError):node_millicores(invalid)
        profile['system_cpu_millicores']='15500'
        with self.assertRaises(ValueError):site.host_bootstrap_row(node,binding,profile,str(4<<30))


class PlacementPolicy(unittest.TestCase):
    """Pure policy vectors only. No Kubernetes client, network or external process."""

    def setUp(self):
        self.labels = {}
        self.observed = {}
        self.selector = {'kubernetes.io/os': 'linux', 'kubernetes.io/arch': 'amd64', 'pool': 'compute'}
        self.vm = {'placement': {'node_selector': self.selector, 'allowed_node_names': []},
                   'architecture': 'amd64', 'scheduler_name': 'scheduler',
                   'generic_guest': {'supply': {'host_leases': []}}}
        self.row = {'region': 'region', 'creation': {'namespace': 'work', 'postgres_version': 18, 'vm': self.vm}}
        self.site = {k: k for k in ('clusterUID', 'namespaceUID', 'release', 'api', 'worker', 'image',
                                    'serviceAccount', 'apiSecret')}
        self.site.update(namespace='work', revision=2, publicCatalog={'sha256': 'b' * 64})

    def facts(self, name, version):
        uid, lid = 'node-' + name, 'lease-' + name
        target = 'neon-dsga-host-' + name
        owner = dict(apiVersion='v1', kind='Node', name=name, uid=uid, controller=True)
        node = {'metadata': dict(name=name, uid=uid, annotations={
            'internal.autoscaling.neon.tech/dsga-host-origin-v1': '1:' + 'a' * 32}),
            'spec': {}, 'status': {'conditions': [{'type': 'Ready', 'status': 'True'}]}}
        lease = {'apiVersion': 'coordination.k8s.io/v1', 'kind': 'Lease',
                 'metadata': dict(name=target, namespace='work', uid=lid, ownerReferences=[owner],
                                  annotations={'internal.autoscaling.neon.tech/dsga-host-lease-v1': '1:' + uid + ':' + name}),
                 'spec': dict(holderIdentity='active', leaseDurationSeconds=30, leaseTransitions=1,
                              acquireTime='2026-01-01T00:00:00Z', renewTime='2026-01-01T00:00:03Z')}
        ledger = dict(protocol_version=version, origin='a' * 32, outside_bytes='8192', sequence='3',
                      lease_floor={'holder_id': 'active', 'epoch': '2'}, holds=[], placements=[],
                      profile=dict(id='tested-profile', cpu_accounting_version=1, system_cpu_millicores='500',
                                   scheduler_name='scheduler', vm_overhead_bytes='4096', pod_overhead_bytes='4096'),
                      binding=dict(namespace='work', node_name=name, node_uid=uid, lease_name=target, lease_uid=lid))
        if version == 12:
            ledger.update(system_huge_pools=[])
            ledger['profile'].update(host_memory_accounting_version=1)
        return node, lease, ledger

    def add(self, name, version):
        from standard_compute_candidate import host_observation
        self.labels[name] = dict(self.selector, **{'kubernetes.io/hostname': name})
        self.observed[name] = host_observation(name, 'work', *self.facts(name, version), 1767225610)
        self.vm['placement']['allowed_node_names'].append(name)
        self.vm['generic_guest']['supply']['host_leases'].append(
            {'name': 'neon-dsga-host-' + name, 'namespace': 'work'})

    def pool(self):
        from standard_compute_candidate import placement_pool
        return placement_pool(self.row, self.observed, self.labels)

    def test_select_all_original_v11_and_v12_hosts_without_tenant_node(self):
        from standard_compute_candidate import placement_offer, resolve_pool
        self.add('z', 12)
        self.add('a', 11)
        pool = self.pool()
        pin = placement_offer(self.site, pool)['placementSHA256']
        for candidate in ({'postgresVersion': 18}, {'postgresVersion': 18, 'region': 'region'}):
            request = dict(candidate=candidate, placementSHA256=pin)
            result = resolve_pool(self.site, request, [pool])
            self.assertEqual(list(result['nodes']), ['a', 'z'])
            self.assertEqual(result['nodes']['z'], dict(uid='node-z', leaseUID='lease-z'))
            self.assertNotIn('nodes', request)
            self.assertNotIn('placementSHA256', result)
        self.vm['placement']['allowed_node_names'].reverse()
        self.assertEqual(placement_offer(self.site, self.pool())['placementSHA256'], pin)

    def test_reject_incomplete_or_unrecognized_cpu_and_memory_accounting(self):
        from standard_compute_candidate import host_observation
        for key, value in [('cpu_accounting_version', True), ('system_cpu_millicores', '0'),
                           ('host_memory_accounting_version', 0), ('system_cpu_millicores', '0500'),
                           ('host_memory_accounting_version', True)]:
            node, lease, ledger = self.facts('a', 12)
            ledger['profile'][key] = value
            self.assertFalse(host_observation('a', 'work', node, lease, ledger, 1767225610)['fixedCPUReady'])
        for pools in [None, {}, [{'page_size_bytes': '4096', 'bytes': '3'}],
                      [{'page_size_bytes': '4096', 'bytes': '0'}] * 2]:
            node, lease, ledger = self.facts('a', 12)
            ledger['system_huge_pools'] = pools
            self.assertFalse(host_observation('a', 'work', node, lease, ledger, 1767225610)['ordinaryCPUReady'])
        for invalid in (10, 13, '11', True):
            self.assertFalse(host_observation('a', 'work', *self.facts('a', invalid), 1767225610)['fixedCPUReady'])

    def test_require_fresh_matching_node_lease_and_ledger_epoch(self):
        from standard_compute_candidate import host_observation
        for part in ('holder', 'epoch', 'uid', 'owner', 'namespace', 'expired', 'cordon', 'status', 'origin'):
            node, lease, ledger = self.facts('a', 12)
            if part == 'holder': lease['spec']['holderIdentity'] = 'changed'
            if part == 'epoch': ledger['lease_floor']['epoch'] = '1'
            if part == 'uid': node['metadata']['uid'] = 'new'
            if part == 'owner': lease['metadata']['ownerReferences'][0]['controller'] = False
            if part == 'namespace': lease['metadata']['namespace'] = 'other'
            if part == 'cordon': node['spec']['unschedulable'] = True
            if part == 'status': node['status']['conditions'] *= 2
            if part == 'origin': ledger['origin'] = '0' * 32
            now = 1767225633 if part == 'expired' else 1767225610
            item = host_observation('a', 'work', node, lease, ledger, now)
            self.assertFalse(item['fixedCPUReady'] or item['ordinaryCPUReady'], part)

    def test_renewal_and_usage_are_not_authority_changes(self):
        from standard_compute_candidate import host_observation
        node, lease, ledger = self.facts('a', 12)
        def read():
            return host_observation('a', 'work', node, lease, ledger, 1767225610)['hostIdentitySHA256']
        initial = read()
        self.assertTrue(initial)
        ledger['sequence'] = '4'
        lease['spec']['renewTime'] = '2026-01-01T00:00:09.001Z'
        self.assertEqual(initial, read())
        ledger['profile']['system_cpu_millicores'] = '600'
        self.assertNotEqual(initial, read())

    def test_intersect_selector_scheduler_and_authorized_lease_set(self):
        for name in 'abcd':
            self.add(name, 12)
        self.labels['a']['pool'] = 'other'
        self.labels['b']['kubernetes.io/hostname'] = 'a'
        self.observed['c']['scheduler'] = 'other'
        self.assertEqual(list(self.pool()['members']), ['d'])
        self.vm['generic_guest']['supply']['host_leases'][0]['namespace'] = 'other'
        with self.assertRaises(ValueError): self.pool()

    def test_reject_ambiguous_replaced_or_expanded_membership(self):
        from standard_compute_candidate import placement_offer, resolve_pool
        self.add('a', 11)
        pin = placement_offer(self.site, self.pool())['placementSHA256']
        req = dict(candidate={'postgresVersion': 18}, placementSHA256=pin)
        for request, pools in [(dict(req, nodes={}), [self.pool()]), (req, [self.pool()] * 2),
                               (dict(req, candidate={'postgresVersion': 17}), [self.pool()])]:
            with self.assertRaises(ValueError): resolve_pool(self.site, request, pools)
        with self.assertRaises(ValueError): resolve_pool(dict(self.site, revision=3), req, [self.pool()])
        self.add('b', 12)
        with self.assertRaises(ValueError): resolve_pool(self.site, req, [self.pool()])
        self.observed['b']['uid'] = self.observed['a']['uid']
        with self.assertRaises(ValueError): self.pool()

    def test_empty_pool_never_becomes_permission_to_use_all_hosts(self):
        from standard_compute_candidate import placement_offer, resolve_pool
        self.add('a', 10)
        pool = self.pool()
        offer = placement_offer(self.site, pool)
        self.assertEqual(offer['eligible'], 0)
        self.assertIsNone(offer['placementSHA256'])
        with self.assertRaises(ValueError):
            resolve_pool(self.site, dict(candidate={'postgresVersion': 18}, placementSHA256=None), [pool])
