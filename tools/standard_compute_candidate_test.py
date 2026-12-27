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
