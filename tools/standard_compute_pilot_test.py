import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from standard_compute_candidate_test import first_shape
from standard_compute_profiles_test import load,parts
from standard_release_profile import encode


class SharedPilot(unittest.TestCase):
    def setUp(self):
        self.m=load('standard-compute-pilot');base,plan,_,_=parts()
        base=copy.deepcopy(base);base['creation']['vm']['placement']['allowed_node_names']=['node1','node2']
        base['creation']['vm']['generic_guest']['supply']['host_leases']=[{'name':'neon-dsga-host-'+n,'namespace':base['creation']['namespace']} for n in ('node1','node2')]
        self.catalog={'protocol_version':3,'releases':[base]}
        self.current={'clusterUID':'cluster','namespaceUID':'namespace','namespace':'neon','revision':7,'release':'control','image':'reg/neon/api@sha256:'+'a'*64,
            'api':{'name':'api','uid':'api-original'},'worker':{'name':'worker','uid':'worker-original'},'publicCatalog':{'name':'catalog','uid':'catalog-original','sha256':'b'*64},
            'serviceAccount':'original-api','apiSecret':'original-api','createEnabled':True,'nodes':{'node1':{'fixedCPUReady':True,'uid':'node-original','leaseUID':'lease-original'}}}
        key='pilot-'+'a'*32;org='org_trial';actor='actor';project='prj_'+self.m.digest(('\0'.join((actor,'POST:/organizations/'+org+'/projects',key))).encode())[:16]
        self.r={'apiVersion':'neon-shared-compute-pilot/v1','candidate':first_shape()['candidates'][0],
            'site':{k:self.current[k] for k in ('clusterUID','namespaceUID','revision','image','publicCatalog')},'credentialSecret':{'name':'private-owner','uid':'credential-original'},
            'requestKey':key,'expiresUnix':int(time.time())+1800,'nodes':{'node1':{'uid':'node-original','leaseUID':'lease-original'}},'organization':org,
            'actor':actor,'ownerKeyID':'key_original','project':project,'projectName':'Private test','pilotImage':'reg/neon/pilot@sha256:'+'9'*64}
        self.raw = encode(self.catalog)
        self.current['publicCatalog']['sha256'] = self.m.digest(self.raw)

    def ordinary_source(self):
        unit = 1 << 20
        sizes = (7 << 30, 8 << 30)
        normal = (1077411840, 1127743488)
        supply = dict(targets=[dict(vm_memory_bytes=str(size), normal_memory_max_bytes=str(cap))
                               for size, cap in zip(sizes, normal)],
                      automatic=dict(targets=[dict(buffers=n, vmMemoryBytes=str(size))
                                              for n, size in zip((256, 2048), sizes)]))
        limits = dict(memory_max_bytes=str(normal[0]), system_memory_max_bytes=str(512*unit),
                      outside_upper_bytes='6278873088', huge_pools=[dict(page_size_kb='2048', pages='0')])
        return dict(memory_slot_bytes=1 << 30, budget=dict(minimum_guest_memory_bytes=sizes[0],
                    non_buffer_reserve_bytes=6 << 30), vm=dict(resource_limits=limits,
                    generic_guest=dict(supply=supply)))

    def test_fixed_birth_rebases_outside_with_selected_normal(self):
        src = self.ordinary_source()
        original = copy.deepcopy(src)
        size = 8 << 30
        row = self.m.fixed_guest_contract(src, size)
        limits = row['resourceLimits']
        outside = int(limits['outside_upper_bytes'])
        self.assertEqual(outside, 6278873088 * 8 // (7 * 4096) * 4096)
        self.assertGreater(outside, 6278873088)
        self.assertEqual(limits['memory_max_bytes'], '1127743488')
        self.assertEqual(row['budget'], dict(src['budget'], minimum_guest_memory_bytes=size))
        self.assertEqual(row['supplyTargets'], src['vm']['generic_guest']['supply']['targets'][1:])
        auto = row['automatic']
        self.assertEqual(auto['minimumVMMemoryBytes'], auto['maximumVMMemoryBytes'])
        self.assertEqual(auto['maximumVMMemoryBytes'], str(size))
        self.assertEqual([(t['buffers'], t['vmMemoryBytes']) for t in auto['targets']],
                         [(256, str(size)), (2048, str(size))])
        row['supplyTargets'][0].clear()
        limits['huge_pools'][0].clear()
        self.assertEqual(original, src)

    def test_fixed_birth_original_preserves_limits_and_budget(self):
        src = self.ordinary_source()
        row = self.m.fixed_guest_contract(src, src['budget']['minimum_guest_memory_bytes'])
        self.assertEqual(row['resourceLimits'], src['vm']['resource_limits'])
        self.assertEqual(row['budget'], src['budget'])

    def test_fixed_birth_arbitrary_size_protects_remaining_pages(self):
        src = self.ordinary_source()
        slot = src['memory_slot_bytes'] = 1 << 29
        size = 19 * slot
        targets = src['vm']['generic_guest']['supply']['targets']
        targets.append(dict(vm_memory_bytes=str(size), normal_memory_max_bytes=str(2 << 30)))
        limits = self.m.fixed_guest_contract(src, size)['resourceLimits']
        margin = (7 << 30) - 1077411840 - 6278873088
        free = size - int(limits['outside_upper_bytes']) - int(limits['memory_max_bytes'])
        self.assertEqual(free % 4096, 0)
        self.assertGreaterEqual(free * 14, margin * 19)
        self.assertLess((free - 4096) * 14, margin * 19)

    def test_fixed_birth_rejects_missing_duplicate_or_unaligned_targets(self):
        src = self.ordinary_source()
        for bad in (True, '8589934592', (8 << 30) - 1, 9 << 30):
            with self.assertRaises(ValueError):
                self.m.fixed_guest_contract(src, bad)
        targets = src['vm']['generic_guest']['supply']['targets']
        targets.append(targets[-1])
        with self.assertRaises(ValueError):
            self.m.fixed_guest_contract(src, 8 << 30)

    def test_fixed_birth_does_not_borrow_reserved_pages(self):
        src = self.ordinary_source()
        targets = src['vm']['generic_guest']['supply']['targets']
        targets[1]['normal_memory_max_bytes'] = str(3 << 30)
        with self.assertRaises(ValueError):
            self.m.fixed_guest_contract(src, 8 << 30)

    def test_fixed_birth_refuses_other_memory_contracts(self):
        for key, value in (('huge_pools', [dict(pages='1')]), ('outside_upper_bytes', '01'),
                           ('system_memory_max_bytes', str(6 << 30)), ('memory_max_bytes', '4096')):
            src = self.ordinary_source()
            src['vm']['resource_limits'][key] = value
            with self.assertRaises(ValueError):
                self.m.fixed_guest_contract(src, 8 << 30)
        src = self.ordinary_source()
        src['vm']['compact_boot'] = dict(version=1)
        with self.assertRaises(ValueError):
            self.m.fixed_guest_contract(src, 8 << 30)

    def startup_inputs(self):
        image = 'registry/controller@sha256:' + '9'*64
        return dict(control_image=image, profile=dict(vmOverheadBytes=80, podOverheadBytes=9),
                    runner=dict(cpuMilli=710, cpuLimitMilli=900, memoryBytes=900, memoryLimitBytes=900, guestBytes=800),
                    qualifier=dict(controlImage=image, cpuMilli=40, cpuLimitMilli=60, memoryBytes=64, memoryLimitBytes=96),
                    host=dict(memoryBytes=1005, cpuMilli=750),
                    kube=dict(memoryBytes=964, cpuMilli=750, pods=2, kvm=1, vhostNet=1))

    def test_startup_dual_exact_fit_without_mutating_runner(self):
        inputs = self.startup_inputs()
        before = copy.deepcopy(inputs)
        self.assertTrue(self.m.startup_capacity(**inputs)['fits'])
        self.assertEqual(inputs, before)

    def test_startup_runner_only_room_excludes_qualification(self):
        inputs = self.startup_inputs()
        inputs['host']['memoryBytes'] = 932
        result = self.m.startup_capacity(**inputs)
        self.assertFalse(result['fits'])
        self.assertEqual(result['gaps']['hostMemoryBytes'], 73)
        self.assertEqual(result['gaps']['kubeMemoryBytes'], 0)

    def test_startup_rechecks_each_ledger_and_device(self):
        for group in ('host','kube'):
            for key in self.startup_inputs()[group]:
                inputs = self.startup_inputs()
                inputs[group][key] -= 1
                self.assertFalse(self.m.startup_capacity(**inputs)['fits'], (group,key))

    def test_startup_independent_overheads_and_nondefault_selection(self):
        inputs = self.startup_inputs()
        inputs['runner'].update(cpuMilli=600, guestBytes=610, memoryBytes=700, memoryLimitBytes=700)
        inputs['profile']['podOverheadBytes'] = 15
        peak = self.m.startup_capacity(**inputs)['peak']
        self.assertEqual((peak['hostMemoryBytes'],peak['kubeMemoryBytes']), (811,764))
        self.assertEqual((peak['hostCpuMilli'],peak['kubeCpuMilli']), (640,640))

    def test_startup_refuses_unattributed_or_inconsistent_budget(self):
        for group,key,value in [('qualifier','controlImage','other'), ('qualifier','memoryBytes',None),
                                ('qualifier','cpuMilli',True), ('qualifier','cpuLimitMilli',1),
                                ('qualifier','memoryLimitBytes',1<<63), ('profile','vmOverheadBytes',101),
                                ('host','cpuMilli',None), ('kube','pods','2')]:
            inputs = self.startup_inputs()
            inputs[group][key] = value
            with self.assertRaises(ValueError):
                self.m.startup_capacity(**inputs)

    def test_fixed_keeps_public_bytes_and_compacts_only_new_row(self):
        for sort, indent in ((False, None), (True, 4)):
            doc = copy.deepcopy(self.catalog)
            doc['releases'][0]['creation']['vm']['generic_guest']['policy_templates'] = {
                'marker': '汉字<&>\u2028', 'nested': {'releases': [']', 'x']}, 'n': 9007199254740993}
            raw = (' \n' + json.dumps(doc, sort_keys=sort, indent=indent, ensure_ascii=False) + '\n').encode()
            self.current['publicCatalog']['sha256'] = self.m.digest(raw)
            result = self.m.values(self.current, raw, self.r)
            candidate = result['candidateJSON']
            releases = json.loads(candidate)['releases']
            self.assertEqual(releases[:-1], doc['releases'])
            self.assertEqual(len(releases), len(doc['releases']) + 1)
            self.assertEqual(result['contract']['candidateSHA256'], self.m.digest(candidate.encode()))
            close = raw.decode().rindex(']')
            self.assertTrue(candidate.startswith(raw.decode()[:close] + ','))
            self.assertTrue(candidate.endswith(raw.decode()[close:]))
            trial = candidate[close+1:-len(raw.decode()[close:])]
            self.assertIn(r'\u003c\u0026\u003e\u2028', trial)
            self.assertIn('"n":9007199254740993', trial)
            self.assertNotIn('\n', trial)

    def test_fixed_rejects_public_bytes_different_from_snapshot(self):
        with self.assertRaisesRegex(ValueError, 'public Catalog digest'):
            self.m.values(self.current, self.raw + b' ', self.r)

    def test_fixed_rejects_repeated_members_even_with_new_digest(self):
        raw = self.raw.replace(b'"protocol_version":', b'"protocol_version":3,"protocol_version":', 1)
        self.assertNotEqual(raw, self.raw)
        self.current['publicCatalog']['sha256'] = self.m.digest(raw)
        with self.assertRaisesRegex(ValueError, 'Repeated release descriptor key'):
            self.m.values(self.current, raw, self.r)

    def test_one_private_row_with_original_public_catalog(self):
        result=self.m.values(self.current,self.raw,self.r)
        candidate=json.loads(result['candidateJSON'])
        self.assertEqual(candidate['releases'][:-1],self.catalog['releases']);self.assertEqual(result['contract']['project'],self.r['project'])
        self.assertEqual(candidate['releases'][-1]['creation']['vm']['placement']['allowed_node_names'],['node1'])
        self.assertEqual(result['contract']['candidateSHA256'],self.m.digest(result['candidateJSON'].encode()))
        self.assertNotIn('database-password',result)
    def test_uncertified_nodes_public_drift_and_unscoped_target_rejected(self):
        for case in ('node','lease','actor','org','credential','gate','revision','window','image','catalog'):
            r=copy.deepcopy(self.r);c=copy.deepcopy(self.current)
            if case=='node':c['nodes']['node1']['fixedCPUReady']=False
            if case=='lease':r['nodes']['node1']['leaseUID']='other'
            if case=='actor':r['actor']='other'
            if case=='org':r['organization']='other'
            if case=='credential':r['credentialSecret']['name']=c['apiSecret']
            if case=='gate':c['createEnabled']=False
            if case=='revision':r['site']['revision']=6
            if case=='window':r['expiresUnix']=1
            if case=='image':r['site']['image']='other'
            if case=='catalog':r['site']['publicCatalog']['uid']='other'
            with self.subTest(case=case),self.assertRaises(ValueError):self.m.values(c,self.raw,r)
    def test_material_verifies_current_control_and_exact_command(self):
        with tempfile.TemporaryDirectory() as d:
            d=Path(d);commit='a'*40
            (d/'standard-source-lock.json').write_bytes(encode({'controlPlaneCommit':commit,'dualFlavorRelease':{'source':{'controlPlaneCommit':commit},'workloadImages':{'apiWorker':self.current['image']}}}))
            path='/opt/neon-control/control-compute-pilot';m={'source_commit':'c'*40,'source_parent':commit,'status':'PUBLISHED_VERIFIED','image':self.r['pilotImage'],
                'entrypoint':[path],'cmd':[],'elf':{path:'e'*64},'verified_descriptors':5}
            self.m.confirm_carriers(self.current,self.r,m,d)
            for k,v in [('source_parent','d'*40),('entrypoint',['/opt/neon-control/control-api']),('cmd',['serve']),('verified_descriptors',1)]:
                with self.subTest(k=k),self.assertRaises(ValueError):self.m.confirm_carriers(self.current,self.r,dict(m,**{k:v}),d)
            manifest=d/'standard-source-lock.json';lock=json.loads(manifest.read_bytes())
            lock['dualFlavorRelease']['source']['controlPlaneTree']='5'*40;manifest.write_bytes(encode(lock))
            identical=dict(m,source_parent='d'*40,source_tree='5'*40)
            self.m.confirm_carriers(self.current,self.r,identical,d)
            for tree in ('6'*40,None,'manifest'):
                with self.subTest(tree=tree),self.assertRaises(ValueError):self.m.confirm_carriers(self.current,self.r,dict(identical,source_tree=tree),d)
