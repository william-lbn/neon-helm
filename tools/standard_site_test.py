import copy,importlib.util,pathlib,unittest
spec=importlib.util.spec_from_file_location('standard_site',pathlib.Path(__file__).with_name('standard-site.py'));m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
class KubernetesQuantity(unittest.TestCase):
 def test_extended_kvm_resource_decimal_suffix(self):self.assertEqual(m.quantity('1k'),1000)
 def test_binary_node_memory(self):self.assertEqual(m.quantity('32768Ki'),33554432)
 def test_decimal_exponent(self):self.assertEqual(m.quantity('1e3'),1000)
 def test_reject_fractional_hard_bytes(self):
  with self.assertRaises(ValueError):m.quantity('1m')
 def test_reject_negative_or_overflow(self):
  for value in ('-1','1Ei0','9223372036854775808'):
   with self.subTest(value=value),self.assertRaises(ValueError):m.quantity(value)
class BootstrapSnapshot(unittest.TestCase):
 def fixture(self):
  node={'metadata':{'name':'worker','uid':'node-original','resourceVersion':'1'},'status':{'capacity':{'memory':'12Gi'},'allocatable':{'memory':'8Gi'}}};binding={'node_name':'worker','node_uid':'node-original','namespace':'product','lease_name':'lease-worker','lease_uid':'lease-original'};profile={'id':'explicit','scheduler_name':'autoscale-scheduler','vm_overhead_bytes':'67108864','pod_overhead_bytes':'16777216'};return node,binding,profile
 def test_metadata_version_does_not_change_approved_bootstrap_domain(self):
  node,binding,profile=self.fixture();first=m.host_bootstrap_row(node,binding,profile,'1073741824');node['metadata']['resourceVersion']='999';node['metadata']['labels']={'example.test/heartbeat':'new'};self.assertEqual(first,m.host_bootstrap_row(node,binding,profile,'1073741824'));self.assertEqual(first['initialize_mode'],'kubernetes-current-snapshot-v1');self.assertNotIn('initialize_at_resource_version',first)
 def test_changed_identity_is_not_adopted(self):
  node,binding,profile=self.fixture();node['metadata']['uid']='replacement'
  with self.assertRaises(RuntimeError):m.host_bootstrap_row(node,binding,profile,'1073741824')
 def test_budget_drift_is_visible_and_configuration_is_copied(self):
  node,binding,profile=self.fixture();first=m.host_bootstrap_row(node,binding,profile,'1073741824');saved=copy.deepcopy(first);node['status']['allocatable']['memory']='9Gi';self.assertNotEqual(first['kubernetes_budget'],m.host_bootstrap_row(node,binding,profile,'1073741824')['kubernetes_budget']);binding['lease_uid']='replacement';profile['id']='changed';self.assertEqual(first,saved)

class PhysicalHostBootstrap(unittest.TestCase):
 def fixture(self):
  node,binding,profile=BootstrapSnapshot().fixture()
  node['status']['nodeInfo']={'kubeletVersion':'v1.36.6+vendor.8'}
  node['status']['capacity'].update({'cpu':'8','hugepages-1Gi':'0','hugepages-2Mi':'16Mi'})
  node['status']['allocatable'].update({'cpu':'7500m','hugepages-1Gi':'0','hugepages-2Mi':'8Mi'})
  profile.update(host_memory_accounting_version=1,cpu_accounting_version=1,system_cpu_millicores='250')
  return node,binding,profile,str(2<<30),[{'page_size_bytes':'2097152','bytes':'4194304'}]

 def test_physical_budget_identity(self):
  args=self.fixture()
  original=copy.deepcopy(args)
  row=m.host_bootstrap_row(*args)
  self.assertEqual(args,original)
  self.assertEqual(row['system_huge_pools'],args[-1])
  self.assertNotIn('memory_accounting_upgrade_mode',row)
  self.assertEqual(row['kubernetes_budget']['allocatable_bytes'],str(8<<30))
  self.assertEqual(row['kubernetes_budget']['huge_pools'],[
    {'page_size_bytes':'2097152','capacity_bytes':'16777216','allocatable_bytes':'8388608'},
    {'page_size_bytes':'1073741824','capacity_bytes':'0','allocatable_bytes':'0'}])
  self.assertEqual(row['kubernetes_budget']['profile_sha256'],'7c371d1b9d3b46f34e9055aaf516c5df8a2aff9eaa629d9eeef96f4730f67746')
  self.assertEqual(row['kubernetes_budget']['kubelet_version'],'v1.36.6+vendor.8')
  args[0]['metadata']['resourceVersion']='2'
  self.assertEqual(row,m.host_bootstrap_row(*args))
  args[0]['status']['nodeInfo']['kubeletVersion']='v1.36.6+vendor.9'
  self.assertNotEqual(row,m.host_bootstrap_row(*args))

 def test_explicit_empty_vectors(self):
  node,binding,profile,system,_=self.fixture()
  for k in ('capacity','allocatable'):
   node['status'][k]={key:v for key,v in node['status'][k].items() if not key.startswith('hugepages-')}
  row=m.host_bootstrap_row(node,binding,profile,system,[])
  self.assertEqual((row['kubernetes_budget']['huge_pools'],row['system_huge_pools']),([],[]))
  with self.assertRaises(ValueError):m.host_bootstrap_row(node,binding,profile,system)
  del profile['host_memory_accounting_version']
  with self.assertRaises(ValueError):m.host_bootstrap_row(node,binding,profile,system,[])
  row=m.host_bootstrap_row(node,binding,profile,system)
  self.assertEqual(row['kubernetes_budget']['protocol_version'],2)
  self.assertNotIn('system_huge_pools',row)

 def test_physical_axes_fail_closed(self):
  for case in ('missing','version','duplicate','malformed','misaligned','over','alias','deleted','reserve','cpu','cap','bool','unknown','ordinary'):
   node,binding,profile,system,pools=self.fixture()
   cap=node['status']['capacity']
   if case=='missing':del cap['hugepages-1Gi']
   if case=='version':node['status']['nodeInfo']['kubeletVersion']='v1.36.7'
   if case=='duplicate':pools*=2
   if case=='malformed':pools[0]['bytes']='00'
   if case=='misaligned':pools[0]['bytes']='1'
   if case=='over':pools[0]['bytes']=str(10<<20)
   if case=='alias':
    for k in ('capacity','allocatable'):node['status'][k]['hugepages-2048Ki']='0'
   if case=='deleted':node['metadata']['deletionTimestamp']='now'
   if case=='reserve':pools[0]['page_size_bytes']='1073741824'
   if case=='cpu':profile.pop('cpu_accounting_version')
   if case=='cap':cap['hugepages-2Mi']='4Mi'
   if case=='bool':profile['host_memory_accounting_version']=True
   if case=='unknown':profile['other']=1
   if case=='ordinary':system=str(8<<30)
   with self.subTest(case=case),self.assertRaises(ValueError):m.host_bootstrap_row(node,binding,profile,system,pools)

 def test_v12_requires_original_reservations(self):
  row=m.host_bootstrap_row(*self.fixture())
  model=dict(binding=row['binding'],profile=row['profile'],protocol_version=12,
             outside_bytes=row['system_bytes'],system_huge_pools=row['system_huge_pools'])
  name=row['binding']['node_name']
  m.verify_physical_hosts([row],{name:model})
  for k,v in [('binding',dict(row['binding'],lease_uid='different')),('protocol_version',11),
              ('outside_bytes','1'),('system_huge_pools',[]),('profile',{})]:
   with self.subTest(field=k),self.assertRaises(RuntimeError):m.verify_physical_hosts([row],{name:dict(model,**{k:v})})
  with self.assertRaises(RuntimeError):m.verify_physical_hosts([row],{'different':model})


class HostActivationConfirmation(unittest.TestCase):
 def fixture(self):
  node,b,profile,system,pools=PhysicalHostBootstrap().fixture()
  row=m.host_bootstrap_row(node,b,profile,system,pools)
  name=b['node_name'];uid=b['node_uid'];ns=b['namespace'];lease=b['lease_name']
  origin='1'*32
  model=dict(binding=copy.deepcopy(b),profile=copy.deepcopy(profile),protocol_version=12,holds=[],placements=[],
             outside_bytes=system,system_huge_pools=copy.deepcopy(pools),origin=origin,sequence='7',
             lease_floor=dict(holder_id='holder-current',epoch='2'))
  node.update(kind='Node',apiVersion='v1')
  node['metadata'].update(finalizers=['autoscaling.neon.tech/dsga-host-ledger-protection'],
      annotations={'internal.autoscaling.neon.tech/dsga-host-origin-v1':'1:'+origin,
                   'internal.autoscaling.neon.tech/dsga-host-ledger-v1':m.json.dumps(model)})
  meta=dict(name=lease,namespace=ns,uid=b['lease_uid'],resourceVersion='1',
            annotations={'internal.autoscaling.neon.tech/dsga-host-lease-v1':'1:'+uid+':'+name},
            ownerReferences=[dict(kind='Node',apiVersion='v1',uid=uid,name=name,controller=True)])
  spec=dict(holderIdentity='holder-current',leaseTransitions=1,leaseDurationSeconds=15,
            acquireTime='2026-01-01T00:00:00.000000Z',renewTime='2026-01-01T00:00:05Z')
  obj=dict(apiVersion='coordination.k8s.io/v1',kind='Lease',metadata=meta,spec=spec)
  policy=dict(profile=profile,systemBytes=system,systemHugePools=pools)
  return ({name:row},policy,{lease:obj},{name:node},{lease:copy.deepcopy(obj)},m.host_time('2026-01-01T00:00:10Z'))

 def test_activation_and_monotone_owner_takeover(self):
  args=self.fixture();original=copy.deepcopy(args)
  saved=m.physical_snapshot(*args)
  self.assertEqual(args,original)
  raw=m.json.dumps(saved).encode()
  proof=m.host_snapshot_hash(raw,list(args[0].values()))
  self.assertNotEqual(proof,m.host_snapshot_hash(raw+b' ',list(args[0].values())))
  self.assertNotEqual(proof,m.host_snapshot_hash(raw,[]))
  self.assertEqual(m.physical_objects(next(iter(args[3].values())),'Node',args[0]),args[3])
  self.assertEqual(m.physical_objects({'kind':'List','items':list(args[2].values())},'Lease',args[2]),args[2])
  with self.assertRaises(RuntimeError):
   m.physical_objects({'kind':'List','items':[]},'Lease',args[2])
  name=next(iter(saved));lease=next(iter(args[2]))
  args[3][name]['metadata']['resourceVersion']='11'
  args[4][lease]['spec']['renewTime']='2026-01-01T00:00:09Z'
  self.assertEqual(m.physical_snapshot(*args,prior=saved),saved)
  for observation in (args[2],args[4]):
   observation[lease]['spec'].update(holderIdentity='second-holder',leaseTransitions=2)
  for key in ('sequence','lease_floor'):
   changed=copy.deepcopy(saved[name]);changed[key]='8' if key=='sequence' else dict(holder_id='second-holder',epoch='3')
   args[3][name]['metadata']['annotations']['internal.autoscaling.neon.tech/dsga-host-ledger-v1']=m.json.dumps(changed)
   with self.assertRaises(RuntimeError):m.physical_snapshot(*args,prior=saved)
  changed['sequence']='8'
  args[3][name]['metadata']['annotations']['internal.autoscaling.neon.tech/dsga-host-ledger-v1']=m.json.dumps(changed)
  self.assertEqual(m.physical_snapshot(*args,prior=saved)[name],changed)

 def test_binding_to_created_lease_and_access_scope(self):
  rows=self.fixture()[0];row=next(iter(rows.values()));b=row['binding']
  ids={b['node_name']:b['node_uid']};ns=b['namespace']
  report=dict(selectedHosts=[dict(name=b['node_name'],uid=b['node_uid'])],
              createdResources=[dict(kind='Lease',name=b['lease_name'],namespace=ns,uid=b['lease_uid'])])
  access=dict(allowedNodes=list(ids),hostLeaseNamespace=ns,hostLeaseNames=[b['lease_name']])
  self.assertEqual(m.physical_bindings([row],ids,ns,report,access),rows)
  for target in (dict(access,hostLeaseNames=[]),dict(access,allowedNodes=[]),dict(access,hostLeaseNamespace='elsewhere')):
   with self.assertRaises(RuntimeError):m.physical_bindings([row],ids,ns,report,target)
  report['createdResources'][0]['uid']='replacement'
  with self.assertRaises(RuntimeError):m.physical_bindings([row],ids,ns,report,access)

 def test_confirm_rejects_changed_budget_or_unprotected_ledger(self):
  for case in ('cpu','memory','pages','version','origin','marker','protection','delete','ledger','type','counter','duplicate'):
   args=self.fixture();name=next(iter(args[0]));node=args[3][name];md=node['metadata'];status=node['status'];ann=md['annotations']
   prior=m.physical_snapshot(*args)
   k='internal.autoscaling.neon.tech/dsga-host-ledger-v1';doc=m.json.loads(ann[k])
   if case=='cpu':status['capacity']['cpu']='9'
   if case=='memory':status['allocatable']['memory']='7Gi'
   if case=='pages':status['allocatable']['hugepages-2Mi']='6Mi'
   if case=='version':status['nodeInfo']['kubeletVersion']='v1.36.6+replaced'
   if case=='origin':
    doc['origin']='2'*32
    ann['internal.autoscaling.neon.tech/dsga-host-origin-v1']='1:'+doc['origin']
   if case=='marker':del ann['internal.autoscaling.neon.tech/dsga-host-origin-v1']
   if case=='protection':md['finalizers']=[]
   if case=='delete':md['deletionTimestamp']='now'
   if case=='ledger':doc['holds']=None
   if case=='type':doc['profile']['host_memory_accounting_version']=True;doc['sequence']='8'
   if case=='counter':doc['sequence']='6'
   ann[k]=m.json.dumps(doc)
   if case=='duplicate':ann[k]='{"sequence":"1",'+ann[k][1:]
   with self.subTest(case=case),self.assertRaises((ValueError,RuntimeError)):m.physical_snapshot(*args,prior=prior)

 def test_lease_freshness_and_fencing(self):
  for case in ('missing','uid','foreign','marker','expired','future','owner','epoch','bool','strategy','deleted','backwards'):
   args=self.fixture()
   lease=next(iter(args[4].values()));meta=lease['metadata'];spec=lease['spec']
   if case=='missing':del spec['acquireTime']
   if case=='uid':meta['uid']='recreated'
   if case=='foreign':meta['ownerReferences'][0]['uid']='another-node'
   if case=='marker':meta['annotations']['internal.autoscaling.neon.tech/dsga-host-lease-v1']='changed'
   if case=='expired':spec['leaseDurationSeconds']=5
   if case=='future':spec['renewTime']='2026-01-01T00:00:16Z'
   if case=='owner':spec['holderIdentity']='new-owner'
   if case=='epoch':spec['leaseTransitions']=3
   if case=='bool':spec['leaseTransitions']=True
   if case=='strategy':spec['strategy']='other'
   if case=='deleted':meta['deletionTimestamp']='now'
   if case=='backwards':spec['renewTime']='2026-01-01T00:00:04Z'
   with self.subTest(case=case),self.assertRaises(RuntimeError):m.physical_snapshot(*args)

 def test_resume_checks_immediately_before_catalog_and_control(self):
  # Pure source ordering check. No installer or client is invoked.
  source=pathlib.Path(m.__file__).read_text()
  catalog=source.split(' def catalog(self):',1)[1].split('\n def ',1)[0]
  self.assertLess(catalog.index('self.checkImages(refs)'),catalog.index('self.currentPhysicalHosts()'))
  self.assertLess(catalog.index('self.currentPhysicalHosts()'),catalog.index('self.secret('))
  apply=source.split(' def helmApply(',1)[1].split('  def apply():',1)[1].split('  self.phase(phase,apply)',1)[0]
  self.assertLess(apply.index("if id=='control':self.currentPhysicalHosts()"),apply.index('subprocess.run('))

class HostCPUActivation(unittest.TestCase):
 def snapshot(self):
  args=HostActivationConfirmation().fixture()
  rows,policy,_,nodes,_,_=args
  del policy['systemHugePools'],policy['profile']['host_memory_accounting_version']
  for name,node in nodes.items():
   rows[name]=m.host_bootstrap_row(node,rows[name]['binding'],policy['profile'],policy['systemBytes'])
   annotations=node['metadata']['annotations']
   key='internal.autoscaling.neon.tech/dsga-host-ledger-v1'
   model=m.host_document(annotations[key])
   model.update(protocol_version=11,profile=policy['profile'])
   del model['system_huge_pools']
   annotations[key]=m.json.dumps(model)
  return args

 def test_cpu_activation_preserves_approved_capacity_and_origin(self):
  args=self.snapshot()
  saved=m.physical_snapshot(*args)
  self.assertEqual(saved,m.physical_snapshot(*args,prior=saved))
  node=next(iter(args[3].values()))
  node['status']['allocatable']['cpu']='7'
  with self.assertRaises(RuntimeError):m.physical_snapshot(*args,prior=saved)

 def test_cpu_activation_rejects_other_ledger_contracts(self):
  args=self.snapshot()
  verified=m.physical_snapshot(*args)
  rows=list(args[0].values())
  for update in (dict(protocol_version=10),dict(protocol_version=12),dict(protocol_version=11.0),
                 dict(system_huge_pools=[]),dict(outside_bytes='1'),dict(binding={}),
                 dict(profile=dict(args[1]['profile'],system_cpu_millicores='1'))):
   bad=copy.deepcopy(verified)
   next(iter(bad.values())).update(update)
   with self.assertRaises(RuntimeError):m.verify_activation_hosts(rows,bad,args[1])
  with self.assertRaises(RuntimeError):m.verify_activation_hosts(rows,{},args[1])
  with self.assertRaises(RuntimeError):m.verify_activation_hosts(rows+rows,verified,args[1])

 def test_cpu_activation_requires_the_original_live_lease(self):
  args=self.snapshot()
  saved=m.physical_snapshot(*args)
  lease=next(iter(args[4].values()))
  lease['spec']['leaseDurationSeconds']=5
  with self.assertRaises(RuntimeError):m.physical_snapshot(*args,prior=saved)
  args[4].clear()
  with self.assertRaises(RuntimeError):m.physical_snapshot(*args,prior=saved)

 def test_cpu_profile_does_not_coerce_document_types(self):
  node,binding,profile,system,_=PhysicalHostBootstrap().fixture()
  del profile['host_memory_accounting_version']
  for update in (dict(cpu_accounting_version=True),dict(system_cpu_millicores=250),
                 dict(cpu_accounting_version=1.0),dict(system_cpu_millicores='00')):
   with self.assertRaises(ValueError):m.host_bootstrap_row(node,binding,dict(profile,**update),system)

 def envelope(self,overhead):
  def pod(cpu,mib):
   size=(mib<<20)+overhead
   return dict(cpu_request_milli=cpu,cpu_limit_milli=cpu,memory_request_bytes=size,memory_limit_bytes=size)
  bounds=dict(min_cpu_milli=500,max_cpu_milli=4000,min_memory_mib=1024,max_memory_mib=8192)
  vm=dict(protocol_version=5,runner_pod_resources=pod(4000,8192))
  row=dict(bounds=bounds,creation=dict(vm=vm),compute_sizing=dict(runner_floor=pod(500,1024)))
  return dict(releases=[row]),dict(profile=dict(cpu_accounting_version=1,vm_overhead_bytes=str(overhead)))

 def test_catalog_uses_host_policy_for_both_endpoints(self):
  for overhead in (517<<20,4111<<20):
   catalog,policy=self.envelope(overhead)
   original=copy.deepcopy(catalog)
   m.verify_catalog_budget(catalog,policy)
   self.assertEqual(original,catalog)
   for endpoint in ('top','floor'):
    row=catalog['releases'][0]
    pod=row['creation']['vm']['runner_pod_resources'] if endpoint=='top' else row['compute_sizing']['runner_floor']
    pod['memory_request_bytes']-=1
    pod['memory_limit_bytes']-=1
    with self.assertRaises(RuntimeError):m.verify_catalog_budget(catalog,policy)
    catalog=copy.deepcopy(original)

 def test_catalog_does_not_bypass_cpu_or_round_reserves(self):
  catalog,policy=self.envelope(400<<20)
  row=catalog['releases'][0]
  vm=row['creation']['vm']
  vm['protocol_version']=6
  del row['compute_sizing']
  m.verify_catalog_budget(catalog,policy)
  del policy['profile']['cpu_accounting_version']
  with self.assertRaises(RuntimeError):m.verify_catalog_budget(catalog,policy)
  policy['profile']['cpu_accounting_version']=1
  top=vm['runner_pod_resources']
  for update in (dict(cpu_request_milli=3999),dict(memory_request_bytes=True),
                 dict(memory_limit_bytes=top['memory_request_bytes']+1),
                 dict(memory_request_bytes=2**63,memory_limit_bytes=2**63)):
   vm['runner_pod_resources']=dict(top,**update)
   with self.assertRaises(RuntimeError):m.verify_catalog_budget(catalog,policy)

if __name__=='__main__':unittest.main()
