import copy
import importlib.util
from hashlib import sha256
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from standard_compute_profiles import (canonical_sha, fixed_row, identity, select_profiles, site_row,
                                      validate_additions)
from standard_release_profile import PLACEHOLDER, encode

TOOLS=Path(__file__).resolve().parent
PROFILE=TOOLS.parent/'profiles/standard-site'

def load(name):
    spec=importlib.util.spec_from_file_location(name,TOOLS/(name+'.py'))
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def parts(pg=17,cpu=4000,memory=8<<30):
    template=json.loads((PROFILE/'runtime-catalog-template.json').read_bytes())
    base=next(r for r in template['releases'] if identity(r)==(pg,'standard'))
    c=base['creation'];plan=json.loads(encode(c).replace(PLACEHOLDER.encode(),b'registry.test/tenant/'))
    f='test-shape-'+str(cpu)
    plan.update(compute_instance_id='compute-test',incarnation='1'*32,flavor_id=f,namespace='neon-test')
    vm=plan['vm'];vm.update(protocol_version=6,runtime_contract_version=1)
    b=plan['budget'];b['minimum_guest_memory_bytes']=memory
    res=vm['runner_pod_resources'];res.update(cpu_request_milli=cpu,cpu_limit_milli=cpu,memory_limit_bytes=memory+(3<<30),memory_request_bytes=memory+(3<<30))
    supply=vm['generic_guest']['supply'];vm['placement']['allowed_node_names']=['qualified-node']
    supply['host_leases']=[{'namespace':'neon-test','name':'qualified-node-host'}]
    plan['storage'].update(credential_namespace='neon-test',service_uid='original-service',credential_secret_uid='original-secret')
    supply['targets']=[{'vm_memory_bytes':str(memory),'normal_memory_max_bytes':vm['resource_limits']['memory_max_bytes']}]
    for target in supply['automatic']['targets']:target['vmMemoryBytes']=str(memory)
    facts={'cpu':cpu,'memory':memory,'slot':1<<30,'runner':vm['runner_image'],'guest':plan['image'],'kernel':vm['kernel_image'],
           'compute':plan['compute_instance_id'],'namespace':plan['namespace'],'incarnation':plan['incarnation'],'limits':copy.deepcopy(vm['resource_limits']),
           'podMemory':res['memory_request_bytes'],'podMemoryLimit':res['memory_limit_bytes'],'initialBuffers':256,'maxBuffers':8192}
    return base,plan,facts,f

def append_pool(root):
    profile=root/'profiles/standard-site'
    shutil.copytree(PROFILE,profile,dirs_exist_ok=True)
    catalog=json.loads((profile/'runtime-catalog-template.json').read_bytes())
    if len(catalog['releases'])==2:
        for base in list(catalog['releases']):
            huge=copy.deepcopy(base);huge['creation']['flavor_id']='guest-hugetlb';huge['default_flavor']=False;catalog['releases'].append(huge)
        (profile/'runtime-catalog-template.json').write_bytes(encode(catalog))
    additions=[fixed_row(*parts(pg, cpu))[0] for pg,cpu in [(17,4000),(18,3250)]]
    payload={'apiVersion':'neon-qualified-compute-pool/v1','baseSHA256':sha256((profile/'runtime-catalog-template.json').read_bytes()).hexdigest(),
             'profiles':[{'row':row} for row in additions]}
    (profile/'qualified-compute-profiles.json').write_bytes(encode(payload))
    lock={'poolSHA256':sha256(encode(payload)).hexdigest(),'retainedBaseSHA256':canonical_sha(catalog),
          'retainedRowsSHA256':{f'{pg}/{flavor}':canonical_sha(row) for row in additions for pg,flavor in [identity(row)]}}
    commit='a'*40;image='registry.invalid/neon/api@sha256:'+'c'*64
    lock.update(controlCommit=commit,apiWorkerImage=image)
    (root/'standard-source-lock.json').write_bytes(encode({'qualifiedComputeProfiles':lock,'controlPlaneCommit':commit,
        'dualFlavorRelease':{'source':{'controlPlaneCommit':commit},'workloadImages':{'apiWorker':image}}}))
    return profile,catalog,additions,lock

class ComputeProfiles(unittest.TestCase):
    def test_arbitrary_measured_ordinary_shape(self):
        for pg,cpu,mem in ((17,4000,8<<30),(18,3250,7<<30),(17,500,8<<30)):
            base,plan,facts,flavor=parts(pg,cpu,mem)
            row,bound=fixed_row(base,plan,facts,flavor)
            self.assertEqual(identity(row),(pg,flavor));self.assertFalse(row['default_flavor'])
            self.assertEqual(row['bounds'],{'min_cpu_milli':cpu,'max_cpu_milli':cpu,'min_memory_mib':mem>>20,'max_memory_mib':mem>>20})
            self.assertEqual(bound['creation']['vm']['placement']['allowed_node_names'],['qualified-node'])
            self.assertEqual(row['creation']['vm']['placement'],base['creation']['vm']['placement'])
    def test_qualified_runner_memory_budget(self):
        base, plan, facts, flavor = parts(pg=18)
        runner = plan['vm']['runner_pod_resources']
        floor = facts['podMemory']
        runner.update(memory_request_bytes=floor+1, memory_limit_bytes=floor+1)
        facts.update(podMemory=floor+1, podMemoryLimit=floor+1)
        row, _ = fixed_row(base, plan, facts, flavor)
        self.assertEqual(row['creation']['vm']['runner_pod_resources'], runner)
        # Even matching plan and Pod evidence cannot certify an invalid budget.
        for request, limit in ((floor, floor+1), (floor+1, floor), (floor-1, floor-1), (1 << 63, 1 << 63)):
            runner.update(memory_request_bytes=request, memory_limit_bytes=limit)
            facts.update(podMemory=request, podMemoryLimit=limit)
            with self.assertRaisesRegex(ValueError, 'Original Runner resources'):
                fixed_row(base, plan, facts, flavor)
        for planned, measured in ((floor, floor+1), (float(floor), floor), (floor, float(floor))):
            runner.update(memory_request_bytes=planned, memory_limit_bytes=planned)
            facts.update(podMemory=measured, podMemoryLimit=measured)
            with self.assertRaisesRegex(ValueError, 'Original Runner resources'):
                fixed_row(base, plan, facts, flavor)

    def test_reject_old_budgets_huge_pages_and_privileged_fields(self):
        for key in ('huge','legacy','pod','placement','image','slot','root','small','policy','identity','pg'):
            base,p,f,sku=parts()
            if key=='huge': p['vm']['resource_limits']['huge_pools'][0]['pages']='8';f['limits']=p['vm']['resource_limits']
            elif key=='legacy':p['vm'].pop('runtime_contract_version');p['vm']['protocol_version']=5
            elif key=='pod':p['vm']['runner_pod_resources']['cpu_request_milli']=2000
            elif key=='placement':p['vm']['placement']['node_selector']={'extra.example/privileged':'yes'}
            elif key=='image':p['image']=f['guest']='rogue.test/pg@sha256:'+'f'*64
            elif key=='slot':f['slot']=7<<20
            elif key=='root':f['limits']['memory_max_bytes']='0'
            elif key=='small':f['memory']=1<<30
            elif key=='policy':p['vm']['generic_guest']['policy_templates']['templates']=[]
            elif key=='identity':f['compute']='other-compute'
            elif key=='pg':p['postgres_version']=18
            with self.subTest(key=key),self.assertRaises(ValueError):fixed_row(base,p,f,sku)
    def test_fresh_init_selects_explicit_pg_and_never_changes_old_rows(self):
        with tempfile.TemporaryDirectory() as d:
            r=Path(d);profile,catalog,extras,_=append_pool(r)
            cfg=json.loads((profile/'site-input.example.json').read_bytes())
            cfg.update(allowLabHTTPObjectStorage=True,registry='registry.test',imageProject='tenant',systemCPUMillicores=750)
            generate=load('standard-init').generate
            without=generate(cfg,r/'legacy',profile)
            cfg['computeProfiles']=[{'postgresVersion':17,'id':identity(extras[0])[1]}]
            with_extra=generate(cfg,r/'extra',profile)
            read=lambda f:json.loads((f.parent/'runtime-catalog-template.json').read_bytes())['releases']
            old,new=read(without),read(with_extra)
            self.assertEqual(len(old),4);self.assertEqual(new[:-1],old)
            self.assertEqual(new[-1]['region'],cfg['region']);self.assertTrue(new[-1]['creation']['image'].startswith('registry.test/tenant/'))
    def test_tampered_archive_wrong_or_duplicate_selection(self):
        with tempfile.TemporaryDirectory() as d:
            profile,catalog,extras,_=append_pool(Path(d))
            item={'id':identity(extras[0])[1],'postgresVersion':17}
            for entries in ([dict(item,postgresVersion=18)],[item,item],[dict(item,id='standard')],None):
                with self.subTest(entries=entries),self.assertRaises(ValueError):select_profiles(profile,catalog,entries)
            (profile/'qualified-compute-profiles.json').write_bytes(b'{}')
            with self.assertRaises(ValueError):select_profiles(profile,catalog,[item])
    def test_retained_append_allows_only_exact_qualified_rows(self):
        with tempfile.TemporaryDirectory() as d:
            profile,old,extras,lock=append_pool(Path(d));project=load('standard-compute-catalog').project
            item=lambda r:{'postgresVersion':identity(r)[0],'id':identity(r)[1]}
            plus=project(profile,old,[item(extras[0])])
            both=project(profile,plus,[item(extras[1])])
            self.assertEqual(both['releases'][:len(old['releases'])],old['releases'])
            for original,cand in ((plus,old),(both,dict(both,releases=both['releases'][::-1]))):
                with self.assertRaises(ValueError):validate_additions(lock,original,cand)
            bad=copy.deepcopy(plus);bad['releases'][-1]['creation']['namespace']='another'
            with self.assertRaises(ValueError):validate_additions(lock,old,bad)
            with self.assertRaises(ValueError):project(profile,plus,[item(extras[0])])
    def test_no_pool_no_grant(self):
        raw=json.loads((PROFILE/'runtime-catalog-template.json').read_bytes())
        self.assertIs(select_profiles(PROFILE,raw,[]),raw)
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'profiles/standard-site';p.mkdir(parents=True)
            (p.parents[1]/'standard-source-lock.json').write_text('{}')
            with self.assertRaises(ValueError):select_profiles(p,raw,[{'postgresVersion':17,'id':'unverified'}])
    def test_changed_control_carrier_must_requalify(self):
        with tempfile.TemporaryDirectory() as d:
            r=Path(d);profile,cat,extras,_=append_pool(r);path=r/'standard-source-lock.json'
            lock=json.loads(path.read_bytes());lock['dualFlavorRelease']['workloadImages']['apiWorker']='registry.invalid/neon/api@sha256:'+'d'*64
            path.write_bytes(encode(lock))
            with self.assertRaisesRegex(ValueError,'current API/Worker'):
                select_profiles(profile,cat,[{'postgresVersion':17,'id':identity(extras[0])[1]}])
