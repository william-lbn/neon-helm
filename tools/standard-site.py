#!/usr/bin/env python3
"""全新站点的有界初始化。Helm管理工作负载，原Controller/Owner管理运行身份与预算。"""
import argparse,base64,copy,decimal,fcntl,hashlib,json,os,pathlib,re,secrets,subprocess,time,urllib.parse,urllib.request
from standard_pod_protection import active_host_namespaces, check_pod_protection, pod_protection_namespaces
from standard_contract import OperationContract,atomic_json,private_state,lock_state,safe_path,verify_images,preflight_image_references,ready_control_policy
from standard_contract import bind_sql_wake, verify_sql_wake_catalog
from standard_contract import require_external_sql_host,verify_sql_publication,require_node_port_free,require_sql_node_port_free,sql_certificate_san,validate_sql_service
from standard_console import console_identity,install_console_certificate
from standard_branch_relay import install_branch_trust,bind_branch
from standard_branch_issuer import platform as branch_issuer_platform, verify_ready as verify_branch_issuer
from standard_object_entries import preflight_entries
from standard_object_tls import object_tls_mode,prepare_credentials as prepare_object_credentials
from standard_node_stop_access import authorize as authorize_node_stop
from standard_realtime import validate_site as validate_realtime_site
from standard_functions import validate_site as validate_function_site, install as install_functions


def digest(data):return hashlib.sha256(data).hexdigest()
def quantity(value):
 match=re.fullmatch(r'([+]?(?:\d+(?:\.\d*)?|\.\d+))([eE][+-]?\d+|[KMGTPE]i|[numkMGTPE])?',str(value))
 if not match:raise ValueError('Invalid positive Kubernetes memory quantity')
 number=decimal.Decimal(match[1]);suffix=match[2] or '';binary={'Ki':10,'Mi':20,'Gi':30,'Ti':40,'Pi':50,'Ei':60};powers={'':0,'n':-9,'u':-6,'m':-3,'k':3,'M':6,'G':9,'T':12,'P':15,'E':18}
 number*=decimal.Decimal(2)**binary[suffix] if suffix in binary else decimal.Decimal(10)**(int(suffix[1:]) if suffix.startswith(('e','E')) and len(suffix)>1 else powers[suffix])
 if number<=0 or number!=int(number) or number>2**63-1:raise ValueError('Memory must be positive integral int64 bytes')
 return int(number)

# Mirrors hostguard.NodeHugePools. The kubelet has already removed reserved
# huge pages from normal allocatable memory. Never debit them a second time.
def node_page_pools(node):
 metadata=node['metadata']
 if not metadata.get('uid') or not metadata.get('resourceVersion') or metadata.get('deletionTimestamp'):
  raise ValueError('Physical budget requires a current, non-deleting Node')
 capacity=node['status']['capacity']
 allocatable=node['status']['allocatable']
 names={name for name in capacity.keys()|allocatable.keys() if name.startswith('hugepages-')}
 if len(names)>16:raise ValueError('Too many distinct page pools')
 pools=[]
 for name in names:
  if name not in capacity or name not in allocatable:raise ValueError('Incomplete page pool')
  size=quantity(name[len('hugepages-'):])
  if size<4096 or size&(size-1):raise ValueError('Page sizes must be exact powers of two')
  scale=size
  index=0
  while scale%1024==0 and index<6:
   scale//=1024
   index+=1
  canonical='hugepages-'+str(scale)+('','Ki','Mi','Gi','Ti','Pi','Ei')[index]
  if name!=canonical:raise ValueError('Noncanonical page pool')
  cap,available=(0 if x[name]=='0' else quantity(x[name]) for x in (capacity,allocatable))
  if cap%size or available%size or available>cap:raise ValueError('Invalid page capacity')
  pools.append({'page_size_bytes':str(size),'capacity_bytes':str(cap),'allocatable_bytes':str(available)})
 return sorted(pools,key=lambda p:int(p['page_size_bytes']))

def physical_budget(node,policy,system_pools):
 version=node['status']['nodeInfo']['kubeletVersion']
 # This is a protocol capability, shared with budget_policy.go. Keep the
 # complete reported version (including any vendor suffix) in the snapshot.
 if not isinstance(version,str) or not re.fullmatch(r'v1\.36\.6(?:\+[^ \t\r\n]*)?',version):
  raise ValueError('Unqualified kubelet resource semantics')
 if not 0<int(policy['system_reservation_bytes'])<int(policy['allocatable_bytes'])<=int(policy['capacity_bytes']):
  raise ValueError('System memory reservation exceeds normal allocatable capacity')
 pools=node_page_pools(node)
 available={p['page_size_bytes']:int(p['allocatable_bytes']) for p in pools}
 if not isinstance(system_pools,list) or len(system_pools)>len(pools):
  raise ValueError('Explicit system pool reservations required, including an empty list when none')
 previous=0
 for item in system_pools:
  if type(item) is not dict or set(item)!={'page_size_bytes','bytes'}:
   raise ValueError('Invalid system pool reservation')
  page=item['page_size_bytes']
  count=item['bytes']
  if type(page) is not str or page not in available or int(page)<=previous:
   raise ValueError('Unknown, duplicate or unordered system pool')
  previous=int(page)
  if type(count) is not str or not re.fullmatch('0|[1-9][0-9]{0,18}',count) or int(count)%previous or int(count)>available[page]:
   raise ValueError('Invalid reserved page bytes')
 policy.update(protocol_version=3,kubelet_version=version,
               resource_semantics='kubernetes-v1.36.6-container-resource-intersection-v1',huge_pools=pools)

def host_exact(a,b):
 # Preserve JSON type boundaries. Python equates true, 1 and 1.0.
 def canonical(obj):return json.dumps(obj,allow_nan=False,sort_keys=True,separators=(',',':'))
 return canonical(a)==canonical(b)

def host_require(ok,reason):
 if not ok:raise RuntimeError('Physical Host confirmation: '+reason)

def host_snapshot_hash(raw,rows):
 # Bind the initial ledger file and the approved CPU or physical observations.
 return digest(json.dumps([digest(raw),rows],sort_keys=True,allow_nan=False,separators=(',',':')).encode())

def host_document(raw):
 def unique(pairs):
  out={}
  for k,v in pairs:
   host_require(k not in out,'duplicate ledger field')
   out[k]=v
  return out
 def invalid(_):raise ValueError('Non-finite Host value')
 obj=json.loads(raw,object_pairs_hook=unique,parse_constant=invalid)
 host_require(type(obj) is dict,'expected a ledger object')
 return obj

def host_uint(value):
 host_require(type(value) is str and re.fullmatch('[1-9][0-9]{0,19}',value) and int(value)<2**64,'invalid unsigned counter')
 return int(value)

def host_time(value):
 from datetime import datetime
 host_require(type(value) is str and re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z',value),'Lease time')
 return datetime.fromisoformat(value[:-1]+'+00:00').timestamp()

def physical_lease(lease,b,now):
 m=lease['metadata'];s=lease['spec']
 host_require(lease.get('apiVersion')=='coordination.k8s.io/v1' and lease.get('kind')=='Lease'
  and m.get('resourceVersion') and not m.get('deletionTimestamp') and m['namespace']==b['namespace']
  and m['name']==b['lease_name'] and m['uid']==b['lease_uid']
  and m['annotations']['internal.autoscaling.neon.tech/dsga-host-lease-v1']=='1:'+b['node_uid']+':'+b['node_name'],
  'original Lease UID, namespace or marker differs')
 owners=m['ownerReferences']
 host_require(len(owners)==1 and owners[0].get('controller') is True and owners[0].get('apiVersion')=='v1'
  and owners[0].get('kind')=='Node' and owners[0].get('name')==b['node_name'] and owners[0].get('uid')==b['node_uid'],
  'Lease belongs to another Node')
 holder=s.get('holderIdentity');duration=s.get('leaseDurationSeconds');transitions=s.get('leaseTransitions')
 host_require(type(holder) is str and re.fullmatch('[!-~]{1,128}',holder)
  and type(duration) is int and 1<=duration<=86400 and type(transitions) is int and 0<=transitions<2**31
  and s.get('strategy') is None and s.get('preferredHolder') is None,'invalid original Lease holder')
 acquired=host_time(s.get('acquireTime'));renewed=host_time(s.get('renewTime'))
 host_require(acquired<=renewed<=now+5 and now<renewed+duration,'expired or inconsistent Lease')
 return {'holder_id':holder,'epoch':str(transitions+1)},acquired,renewed

def physical_bindings(rows,identities,namespace,report,access):
 host_require(type(rows) is list and 1<=len(rows)<=16 and len(set(identities.values()))==len(identities)==len(rows),'domain membership')
 selected=report['selectedHosts']
 host_require(len(selected)==len(rows) and {m['name']:m['uid'] for m in selected}==identities,'selected Node UIDs')
 by_name={};leases=set();lease_ids=set()
 for row in rows:
  b=row['binding'];name=b['node_name'];lease=b['lease_name']
  host_require(set(b)=={'node_name','node_uid','namespace','lease_name','lease_uid'}
   and all(isinstance(x,str) and re.fullmatch('[!-~]{1,128}',x) for x in b.values())
   and all(re.fullmatch('[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?',x) for x in (namespace,name,lease))
   and name not in by_name and lease not in leases and b['lease_uid'] not in lease_ids
   and b['namespace']==namespace and identities.get(name)==b['node_uid'],'unbound Host or Lease')
  originals=[item.get('uid') for item in report['createdResources'] if item.get('kind')=='Lease'
             and item.get('name')==lease and item.get('namespace')==namespace]
  host_require(originals==[b['lease_uid']],'Lease creation receipt')
  leases.add(lease);lease_ids.add(b['lease_uid']);by_name[name]=row
 host_require(sorted(access['allowedNodes'])==sorted(by_name) and access['hostLeaseNamespace']==namespace
  and sorted(access['hostLeaseNames'])==sorted(leases),'catalog domain differs from activation')
 return by_name

def physical_objects(value,kind,names):
 items=[value] if value.get('kind')==kind else value['items']
 host_require(not value.get('metadata',{}).get('continue') and len(items)==len(names)
  and all(x.get('kind')==kind for x in items),'incomplete '+kind+' observation')
 observed={x['metadata']['name']:x for x in items}
 host_require(set(observed)==set(names),'unexpected '+kind+' membership')
 return observed

def physical_snapshot(by_name,policy,before,nodes,after,now,prior=None):
 # Only the scheduler validates allocations and decides admission. The installer
 # checks original identities and refuses stale observations at the activation gates.
 leases={row['binding']['lease_name'] for row in by_name.values()}
 host_require(len(leases)==len(by_name) and set(before)==set(after)==leases and
  set(nodes)==set(by_name) and (prior is None or set(prior)==set(by_name)),'ledger membership')
 seen={}
 for name,row in by_name.items():
  b=row['binding'];key=b['lease_name'];node=nodes[name];meta=node['metadata']
  host_require(node.get('apiVersion')=='v1' and node.get('kind')=='Node' and not meta.get('deletionTimestamp')
   and meta.get('resourceVersion') and meta.get('uid')==b['node_uid'] and meta.get('name')==name,'original Node')
  observed=host_bootstrap_row(node,b,policy['profile'],policy['systemBytes'],policy.get('systemHugePools'))
  host_require(host_exact(observed,row),'current capacity, profile or granted budget changed')
  ann=meta.get('annotations',{});raw=ann.get('internal.autoscaling.neon.tech/dsga-host-ledger-v1')
  host_require(isinstance(raw,str) and 0<len(raw.encode())<=192*1024
   and 'autoscaling.neon.tech/dsga-host-ledger-protection' in meta.get('finalizers',[]),'unprotected Node ledger')
  model=host_document(raw);origin=model['origin'];seq=host_uint(model['sequence'])
  host_require(type(origin) is str and re.fullmatch('[a-f0-9]{32}',origin) and origin!='0'*32
   and ann.get('internal.autoscaling.neon.tech/dsga-host-origin-v1')=='1:'+origin
   and all(type(model.get(k)) is list and len(model[k])<=256 for k in ('holds','placements')),'original ledger shape or origin')
  actor,acquired,first=physical_lease(before[key],b,now)
  last,again,second=physical_lease(after[key],b,now)
  host_require(first<=second and acquired==again and actor==last and model['lease_floor']==actor,
               'Host Lease and original ledger fence do not agree')
  if prior is not None:
   saved=prior[name];old_epoch=host_uint(saved['lease_floor']['epoch']);epoch=host_uint(actor['epoch'])
   host_require(saved['origin']==origin and host_uint(saved['sequence'])<=seq and old_epoch<=epoch
    and (old_epoch<epoch or saved['lease_floor']==actor)
    and (host_uint(saved['sequence'])<seq or host_exact(saved,model)),'ledger origin, sequence or fence regressed')
  seen[name]=model
 verify_activation_hosts(list(by_name.values()),seen,policy)
 return seen

def accounted_profile(profile):
 # A partially declared contract must never fall back to memory-only accounting.
 return any(k in profile for k in ('cpu_accounting_version','system_cpu_millicores','host_memory_accounting_version'))

def verify_activation_hosts(rows,seen,policy):
 profile=policy['profile']
 host_require(host_exact(profile.get('cpu_accounting_version'),1),'explicit CPU accounting required')
 host_uint(profile.get('system_cpu_millicores'))
 for row in rows:
  host_require(host_exact(row['profile'],profile) and host_exact(row['system_bytes'],policy['systemBytes']),
               'activation policy changed')
 if 'host_memory_accounting_version' in profile:
  host_require(host_exact(profile['host_memory_accounting_version'],1) and 'systemHugePools' in policy and
   all(host_exact(row['system_huge_pools'],policy['systemHugePools']) for row in rows),'physical policy changed')
  verify_physical_hosts(rows,seen)
  return
 expected={row['binding']['node_name']:row for row in rows}
 host_require('systemHugePools' not in policy and expected and len(expected)==len(rows)
  and set(expected)==set(seen),'CPU Host membership or pool policy changed')
 for name,row in expected.items():
  model=seen[name]
  host_require(host_exact(row['kubernetes_budget']['protocol_version'],2) and host_exact(model.get('protocol_version'),11)
   and host_exact(model.get('binding'),row['binding']) and host_exact(model.get('profile'),profile)
   and host_exact(model.get('outside_bytes'),row['system_bytes'])
   and 'system_huge_pools' not in model and 'system_huge_pools' not in row,
   'CPU Host identity, profile or reservations changed before activation')

def verify_catalog_budget(catalog,policy):
 # Check both endpoints of the released envelope, never infer overhead from a
 # tenant choice. The scheduler still checks live capacity for each admission.
 profile=policy['profile']
 def covered(pod,cpu,mib):
  request,limit=pod['memory_request_bytes'],pod['memory_limit_bytes']
  cores,burst=pod['cpu_request_milli'],pod['cpu_limit_milli']
  host_require(all(type(x) is int and 0<x<2**63 for x in (request,limit,cores,burst,cpu,mib))
   and cpu<=cores<=burst and request==limit and (mib<<20)+overhead<=request,
   'Runner budget cannot cover the released Guest and Host reserve')
 for row in catalog['releases']:
  vm=row['creation']['vm']
  version=vm['protocol_version']
  host_require(type(version) is int,'invalid VM protocol')
  if version<5:continue
  if version>=6 or 'compute_sizing' in row or 'compact_boot' in vm:
   host_require(host_exact(profile.get('cpu_accounting_version'),1),'qualified compute requires CPU accounting')
  overhead=host_uint(profile.get('vm_overhead_bytes'))
  bounds=row['bounds']
  top=vm['runner_pod_resources']
  covered(top,bounds['max_cpu_milli'],bounds['max_memory_mib'])
  if 'compute_sizing' in row:
   floor=row['compute_sizing']['runner_floor']
   covered(floor,bounds['min_cpu_milli'],bounds['min_memory_mib'])
   host_require(all(floor[k]<=top[k] for k in ('cpu_request_milli','cpu_limit_milli','memory_request_bytes')),
                'Runner floor exceeds the released ceiling')

def verify_physical_hosts(rows,seen):
 # A v11 record proves CPU coverage only. Compare every v12 binding and
 # reservation, including explicit zeroes, before allowing catalog activation.
 expected={row['binding']['node_name']:row for row in rows}
 if not expected or len(expected)!=len(rows) or set(expected)!=set(seen):
  raise RuntimeError('Physical Host membership differs from the approved snapshot')
 for name,row in expected.items():
  model=seen[name]
  if (not host_exact(row['kubernetes_budget']['protocol_version'],3) or not host_exact(model.get('protocol_version'),12)
   or model.get('binding')!=row['binding'] or not host_exact(model.get('profile'),row['profile'])
   or model.get('outside_bytes')!=row['system_bytes'] or model.get('system_huge_pools')!=row['system_huge_pools']):
   raise RuntimeError('Physical Host identity, profile or reservations changed before activation')

def host_bootstrap_row(node,binding,profile,system_bytes,system_pools=None):
 # 原身份和预算策略是批准边界；本轮 RV 由实际 Scheduler 在启动时获取并 CAS。
 # 不把 Node 心跳或标签产生的版本推进误当成另一台 Host，也不刷新预算边界。
 if node['metadata']['name']!=binding['node_name'] or node['metadata']['uid']!=binding['node_uid']:raise RuntimeError('原 Host 身份变化')
 profile=copy.deepcopy(profile)
 policy={'protocol_version':1,'scope':'kubernetes-node-memory-budget-v1','node_name':binding['node_name'],'node_uid':binding['node_uid'],'capacity_bytes':str(quantity(node['status']['capacity']['memory'])),'allocatable_bytes':str(quantity(node['status']['allocatable']['memory'])),'system_reservation_bytes':system_bytes}
 fields=('id','scheduler_name','vm_overhead_bytes','pod_overhead_bytes')
 if 'cpu_accounting_version' in profile or 'system_cpu_millicores' in profile:
  from standard_compute_candidate import node_millicores
  if (not host_exact(profile.get('cpu_accounting_version'),1) or type(profile.get('system_cpu_millicores')) is not str
   or not re.fullmatch('[1-9][0-9]{0,19}',profile['system_cpu_millicores'])):raise ValueError('Explicit Host CPU reserve required')
  capacity=node_millicores(node['status']['capacity']['cpu']);allocatable=node_millicores(node['status']['allocatable']['cpu'])
  if not int(profile['system_cpu_millicores'])<allocatable<=capacity:raise ValueError('Original Node cannot cover explicit CPU reserve')
  fields=('cpu_accounting_version','system_cpu_millicores')+fields
  policy.update(protocol_version=2,capacity_cpu_millicores=str(capacity),allocatable_cpu_millicores=str(allocatable))
 physical='host_memory_accounting_version' in profile
 if physical:
  fields=('host_memory_accounting_version',)+fields
  if (type(profile['host_memory_accounting_version']) is not int or profile['host_memory_accounting_version']!=1
   or type(profile.get('cpu_accounting_version')) is not int or profile['cpu_accounting_version']!=1
   or type(profile.get('system_cpu_millicores')) is not str or set(profile)!=set(fields)):
   raise ValueError('Physical memory requires the complete original CPU profile')
  physical_budget(node,policy,system_pools)
 elif system_pools is not None:
  raise ValueError('Legacy accounting cannot carry an implicit pool policy')
 policy['profile_sha256']=digest(json.dumps({k:profile[k] for k in fields},separators=(',',':')).encode())
 row={'binding':copy.deepcopy(binding),'profile':profile,'system_bytes':system_bytes,'initialize_mode':'kubernetes-current-snapshot-v1','kubernetes_budget':policy}
 if physical:row['system_huge_pools']=copy.deepcopy(system_pools)
 return row

def gateway_identity(namespace,release):
 # One namespace-scoped identity also names the public CA projection in the Agent namespace.
 for value in (namespace,release):
  if not isinstance(value,str) or not value or len(value)>63 or not re.fullmatch('[a-z0-9]([-a-z0-9]*[a-z0-9])?',value):raise ValueError('Invalid Gateway identity')
 if not release[0].isalpha() or len(release)>53:raise ValueError('Invalid Gateway release')
 stem='gw-'+digest((namespace+'/'+release).encode())[:32]
 return dict(selfSignedIssuerName=stem+'-bootstrap',rootCertificateName=stem+'-root',rootSecretName=stem+'-root',
             caIssuerName=stem+'-issuer',certificateName=stem+'-leaf',agentCASecret=stem+'-public-ca')

def gateway_history(history,stage):
 expected={'install':['deployed'],'trust':['superseded','deployed']}
 if stage not in expected or not isinstance(history,list) or len(history)!=len(expected[stage]):raise ValueError('Unconfirmed Gateway history')
 for revision,(row,status) in enumerate(zip(history,expected[stage]),1):
  if not isinstance(row,dict) or type(row.get('revision')) not in (int,str) or str(row['revision'])!=str(revision) or row.get('status')!=status:raise ValueError('Gateway revision requires reconciliation')
 return len(history)

def gateway_artifact(lock,registry,reference,ca):
 # The registry changes with the site. The repository, manifest and source remain locked.
 material=lock['managementGateway'];asset=material['asset'];role='neon-compute-management-gateway'
 if (material!=lock['controlRelease']['managementGateway'] or material['chart']!='charts/compute-management-gateway'
     or asset!=lock['dualFlavorRelease']['assets'][role] or material['listeners']!=[8443,8444]
     or not ca or ca!=material['clientCASecret']):raise ValueError('Gateway release lock mismatch')
 for key in ('sourceCommit','sourceTree','elfSHA256'):
  size=64 if key=='elfSHA256' else 40
  if not re.fullmatch('[a-f0-9]{%d}'%size,asset[key]) or not int(asset[key],16):raise ValueError('Gateway source identity')
 for key in ('config','baseManifest'):
  if not re.fullmatch('sha256:[0-9a-f]{64}',asset[key]):raise ValueError('Gateway carrier identity')
 suffix='/neon/'+role+'@'
 manifest=asset['reference'].rsplit('@',1)[-1]
 if (not re.fullmatch('sha256:[0-9a-f]{64}',manifest) or manifest in (asset['config'],asset['baseManifest'])
     or asset['reference']!='registry.invalid'+suffix+manifest or reference!=registry+suffix+manifest):
  raise ValueError('Gateway manifest differs from the approved release')
 return asset['elfSHA256']

def gateway_routes(namespace,release,control,agent):
 gateway_identity(namespace,release)
 host=release+'.'+namespace+'.svc'
 if (control['computeControlHost']!=host or control['computeGatewayURL']!='https://'+host+':8443'
     or agent['gatewayURL']!='https://'+host+':8444'):
  raise ValueError('Gateway service origins must match both listeners')
 return host

def gateway_progress(steps):
 # Only a contiguous, successful prefix can resume automatically.
 sequence=('helm-gateway','gateway-public-trust','helm-gateway-trust','gateway-trust-identity')
 done=0
 for i,name in enumerate(sequence):
  if name not in steps:continue
  if i!=done or steps[name].get('status')!='completed':
   raise ValueError('Reconcile the original Gateway phase before continuing')
  done+=1
 return done

def gateway_command(helm,stage,release,chart,namespace,values):
 if stage is None:args=[helm,'install',release,chart]
 elif stage=='gateway-trust':args=[helm,'upgrade',release,chart,'--reset-values']
 else:raise ValueError('Unrecognized Gateway bootstrap phase')
 return args+['-n',namespace,'-f',values,'--timeout','8m']

def gateway_revision_values(expected,frozen,actual):
 def canonical(values):return json.dumps(values,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
 wanted=canonical(expected)
 if canonical(frozen)!=wanted or canonical(actual)!=wanted:raise ValueError('Original Gateway revision values differ')
 return digest(wanted)

def gateway_owner(obj,kind,name,namespace,release,owner_ns):
 m=obj['metadata'];a=m.get('annotations',{})
 if (obj['kind']!=kind or m['name']!=name or m['namespace']!=namespace
     or not isinstance(m.get('uid'),str) or not m['uid'] or m.get('deletionTimestamp') is not None
     or m.get('labels',{}).get('app.kubernetes.io/managed-by')!='Helm'
     or a.get('meta.helm.sh/release-name')!=release or a.get('meta.helm.sh/release-namespace')!=owner_ns):
  raise ValueError('Gateway object identity or release ownership changed')
 return m['uid']

def gateway_observation(service,deploy,namespace,release,values):
 labels={'app.kubernetes.io/component':'compute-management-gateway','app.kubernetes.io/instance':release}
 ids={kind:gateway_owner(obj,kind,release,namespace,release,namespace)
      for kind,obj in [('Service',service),('Deployment',deploy)]}
 spec=service['spec'];pod=deploy['spec']['template'];template=pod['spec'];dsga=values['dsga']
 if (spec.get('type')!='ClusterIP' or spec.get('clusterIP') in (None,'','None') or spec.get('externalName')
     or spec.get('selector')!=labels or deploy['spec']['selector']!={'matchLabels':labels}
     or any(pod['metadata']['labels'].get(k)!=v for k,v in labels.items())):
  raise ValueError('Gateway selection is not isolated')
 ports=spec['ports']
 if (len(ports)!=2 or {(p['name'],p['port'],p['targetPort'],p.get('protocol','TCP')) for p in ports}
     !={('management-tls',8443,'management-tls','TCP'),('dsga-tls',8444,'dsga-tls','TCP')}):
  raise ValueError('Gateway ports changed')
 matches=[c for c in template['containers'] if c['name']=='gateway']
 if len(matches)!=1 or template.get('serviceAccountName')!=release:raise ValueError('Gateway workload identity')
 c=matches[0];entry='/opt/neon-control/compute-gateway'
 if (c.get('command')!=[entry] or c.get('args') or c['image']!=values['image']['reference']
     or pod['metadata']['annotations'].get('neon-control/binary-sha256')!=values['runtime']['binarySha256']):
  raise ValueError('Gateway program differs from the release')
 env={'NEON_KUBE_NAMESPACE':namespace,'NEON_COMPUTE_GATEWAY_SERVICE':release,
      'NEON_DSGA_AGENT_NAMESPACE':dsga['agentNamespace'],'NEON_DSGA_AGENT_SERVICE_ACCOUNT':dsga['agentServiceAccount'],
      'NEON_DSGA_GATEWAY_BIND':':8444','NEON_DSGA_GATEWAY_CERT_FILE':'/etc/neon-dsga/gateway/tls.crt',
      'NEON_DSGA_GATEWAY_KEY_FILE':'/etc/neon-dsga/gateway/tls.key'}
 for k,v in env.items():
  if [x.get('value') for x in c['env'] if x['name']==k]!=[v]:raise ValueError('Gateway environment differs')
 mounts=c.get('volumeMounts',[])
 tls=[m for m in mounts if m['name']=='dsga-dedicated-tls']
 volumes=[v for v in template['volumes'] if v['name']=='dsga-dedicated-tls']
 if (len(tls)!=1 or tls[0].get('readOnly') is not True or tls[0]['mountPath']!='/etc/neon-dsga/gateway'
     or tls[0].get('subPath') or tls[0].get('subPathExpr') or len(volumes)!=1
     or volumes[0]['secret']['secretName']!=dsga['tlsSecret']):
  raise ValueError('Dedicated Gateway Secret binding differs')
 items=volumes[0]['secret']['items']
 if len(items)!=2 or {(i['key'],i['path']) for i in items}!={('tls.crt','tls.crt'),('tls.key','tls.key')}:
  raise ValueError('Dedicated Gateway TLS projection differs')
 for m in mounts:
  path=m['mountPath'].rstrip('/')
  if path==entry or entry.startswith(path+'/') or (m is not tls[0] and
      (path.startswith('/etc/neon-dsga/gateway/') or '/etc/neon-dsga/gateway/'.startswith(path+'/'))):
   raise ValueError('Gateway code or TLS mount covered')
 return dict(namespace=namespace,release=release,uids=ids,image=c['image'],
             binary=values['runtime']['binarySha256'],leaf=dsga['tlsSecret'])

def gateway_certificate_scope(namespace,sans,usage):
 # This is the control-plane-only listener. Compute-specific SNI remains mandatory.
 names=[s.strip() for s in ','.join(sans.splitlines()[1:]).split(',') if s.strip()]
 purposes=[s.strip() for s in ','.join(usage.splitlines()[1:]).split(',') if s.strip()]
 if names!=['DNS:*.'+namespace+'.svc'] or 'TLS Web Server Authentication' not in purposes:
  raise ValueError('Expected dedicated Gateway wildcard and server authentication')

def gateway_frozen_values(initial,frozen,ca_digest):
 bundle=frozen['dsga']['pki']['agentCABundle']
 if (not bundle.startswith('-----BEGIN CERTIFICATE-----') or 'PRIVATE KEY' in bundle
     or digest(bundle.encode('ascii'))!=ca_digest or initial['dsga']['pki'].get('agentCABundle')):
  raise ValueError('Gateway public CA mismatch')
 want=copy.deepcopy(initial);want['dsga']['pki']['agentCABundle']=bundle
 if json.dumps(frozen,sort_keys=True)!=json.dumps(want,sort_keys=True):raise ValueError('Gateway frozen trust inputs changed')
 return want


class Site:
 def __init__(self,args):
  # Require the manifest decoder before touching installation state. Pure checks do not parse YAML.
  from yaml import safe_load_all
  self.manifests=safe_load_all
  os.umask(0o077);self.args=args;self.readonly=args.action=='inspect';self.file=safe_path(args.site);self.config=json.loads(self.file.read_text());self.base=self.file.parent;self.state=private_state(args.state,self.readonly)
  self.lock=lock_state(self.state,self.readonly)
  self.receipt=safe_path(self.state/'receipt.json');self.identity=digest(self.file.read_bytes())
  if self.readonly and not self.receipt.is_file():raise RuntimeError('原安装收据不存在，不能把只读观察当成新操作')
  self.report=json.loads(self.receipt.read_text()) if self.receipt.exists() else {'apiVersion':'neon-standard-site-receipt/v1','site':self.config['name'],'inputSHA256':self.identity,'status':'prepared','steps':{},'createdResources':[],'businessE2E':'NOT_RUN'}
  if self.report['inputSHA256']!=self.identity:raise RuntimeError('Original site input changed; preserve the original operation')
  if self.readonly:return
  self.contract=OperationContract(self.file,self.config,self.report,fresh=not self.receipt.exists())
  if self.config['apiVersion']!='neon-standard-site/v1' or len(self.config['name'])>63 or not re.fullmatch('[a-z0-9]([-a-z0-9]*[a-z0-9])?',self.config['name']):raise RuntimeError('Unsupported named site contract')
  self.ns=self.config['namespaces'];self.entries=self.config['releases'];self.kubeconfig=pathlib.Path(self.config['kubeconfig']);self.helm=os.environ.get('HELM_BIN','helm');self.node=os.environ.get('NEON_NODE_BIN','node');self.domain=self.config['clusterDomain']
  if not re.fullmatch('[a-z0-9]([-a-z0-9.]*[a-z0-9])?',self.domain) or len(self.domain)>253 or '..' in self.domain:raise RuntimeError('Explicit valid clusterDomain required')
  if not self.kubeconfig.is_absolute() or not self.kubeconfig.is_file():raise RuntimeError('Explicit absolute kubeconfig required')
  os.environ['KUBECONFIG']=str(self.kubeconfig)
  if not re.fullmatch('neon-control-[a-z0-9]([-a-z0-9]*[a-z0-9])?',self.ns['platform']) or self.ns['platform']==self.ns['workload']:raise RuntimeError('Current native protocol requires a distinct neon-control-* platform namespace')
  for ns in self.ns.values():
   if len(ns)>63 or not re.fullmatch('[a-z0-9]([-a-z0-9]*[a-z0-9])?',ns):raise RuntimeError('Explicit DNS namespace required')
  self.object_tls=object_tls_mode(self.config)
  self.values={id:json.loads((self.base/e['values']).read_text()) for id,e in self.entries.items()};self.wireNamespaces();self.checkContract();self.save()
 def checkContract(self):
  uid=self.kube('get','namespace','kube-system')['metadata']['uid'];self.contract.check(uid)
  if 'computeQualification' in self.config and self.config['computeQualification']['clusterUID']!=uid:raise RuntimeError('Qualification input belongs to another dedicated cluster')
 def wireNamespaces(self):
  # 系统组件的发行命名空间是协议输入；产品/平台命名空间可以按站点改变。
  if self.ns['agent']!='kube-system' or self.ns['vmSystem']!='neonvm-system':raise RuntimeError('This chart release declares kube-system/neonvm-system for system components')
  ns=self.ns['workload'];platform=self.ns['platform'];auto=self.values['autoscaler'];core=self.values['core'];control=self.values['control'];gateway=self.values['gateway'];access=self.values['runtime-access']
  for id in ('metadata','adapter','core','pageserver','gateway','control'):self.entries[id]['namespace']=ns
  self.entries['runtime-access']['namespace']=platform;auto['dsga']['vmNamespace']=ns;auto['dsga']['agent']['runtimeSelectionNamespace']=platform;gateway['dsga']['agentNamespace']=self.ns['agent'];access.update(workloadNamespace=ns,agentNamespace=self.ns['agent'],hostLeaseNamespace=ns)
  rawPrefix=platform+'-'+self.entries['runtime-access']['release'];prefix=rawPrefix if len(rawPrefix)<=48 else rawPrefix[:35].rstrip('-')+'-'+digest(rawPrefix.encode())[:12];access['nodeReadClusterRole']=prefix+'-nodes';control['dsga'].update(runtimeSelectionNamespace=platform,agentNamespace=self.ns['agent'],runtimeAccessRolePrefix=prefix,nodeReadClusterRole=access['nodeReadClusterRole']);control['api']['proxyHost']='proxy.'+ns+'.svc.'+self.domain;control['api']['computeControlHost']=self.entries['gateway']['release']+'.'+ns+'.svc';self.values['pageserver']['config']['clusterDomain']=self.domain
  scheduler=auto['dsga']['scheduler']
  scheduler['podProtectionNamespaces']=pod_protection_namespaces(scheduler.get('podProtectionNamespaces', []), (self.ns['agent'],self.ns['vmSystem'],platform))
  core['proxy']['computeAddress']='compute.'+ns+'.svc.'+self.domain+':'+core['proxy']['computeAddress'].rsplit(':',1)[1]
  release=self.entries['gateway']['release']
  if not isinstance(release,str) or len(release)>53 or not re.fullmatch('[a-z]([-a-z0-9]*[a-z0-9])?',release):raise RuntimeError('Invalid Gateway release identity')
  # Only the standard installer derives these names. Never reuse a leaf or CA from a different release.
  gateway=self.values['gateway']['dsga'];pki=gateway['pki']
  if not gateway['enabled'] or not pki['enabled'] or pki['agentCASecret']!=auto['dsga']['agent']['managementCASecret']:raise RuntimeError('Gateway trust input differs from Agent')
  self.gatewayInputCA=pki['agentCASecret']
  if pki.get('agentCABundle') or auto['dsga']['agent'].get('managementCAKey')!='ca.crt':raise RuntimeError('Fresh Gateway requires an empty public projection and the CA key')
  names=gateway_identity(ns,release)
  pki.update(names);gateway['tlsSecret']=names['certificateName']
  auto['dsga']['agent']['managementCASecret']=names['agentCASecret']
  for value,key in [(control['api'],'computeGatewayURL'),(auto['dsga']['agent'],'gatewayURL')]:
   u=urllib.parse.urlsplit(value[key])
   if u.scheme!='https' or u.port is None:raise RuntimeError('Explicit TLS Gateway port required')
   value[key]='https://'+self.entries['gateway']['release']+'.'+ns+'.svc:'+str(u.port)
  gateway_routes(ns,release,control['api'],auto['dsga']['agent'])
  self.sql_wake=bind_sql_wake(self.config,self.values)
  if self.sql_wake:
   verify_sql_wake_catalog(host_document((self.base/self.config['catalogTemplate']).read_bytes()),self.values['adapter'])
  mgmt=core['storageController']['management'];self.values['pageserver']['config']['controllerEndpoint']='https://'+mgmt['serviceName']+'.'+ns+'.svc:'+str(mgmt['port'])+'/upcall/v1/';self.values['neonvm']['controller']['managedMemoryRetirement']['namespaces']=[ns]
 def save(self):
  if self.readonly:raise RuntimeError('只读检查不能修改安装收据')
  atomic_json(self.receipt,self.report)
 def private(self,name,value):
  return atomic_json(self.state/name,value)
 def command(self,*args,input=None,timeout=60):
  result=subprocess.run(args,input=input,capture_output=True,timeout=timeout)
  if result.returncode:
   self.private('command-errors/'+str(time.time_ns())+'.private.json',{'program':str(args[0]),'exit':result.returncode,'stdout':result.stdout.decode(errors='replace'),'stderr':result.stderr.decode(errors='replace')});raise RuntimeError(str(args[0])+' failed with exit '+str(result.returncode))
  return result.stdout
 def kube(self,*args):return json.loads(self.command('kubectl',*args,'-o','json'))
 def get(self,kind,name,ns=None):
  raw=self.command('kubectl',*(['-n',ns] if ns else []),'get',kind,name,'--ignore-not-found','-o','json');return json.loads(raw) if raw.strip() else None
 def phase(self,name,action):
  self.checkContract()
  old=self.report['steps'].get(name)
  if old:
   if old['status']=='completed':return
   proof=None
   if name=='discover-and-bind-new-hosts' and not list((self.state/'resources').glob('Lease-*.private.json')):proof='no-host-lease-creation-intent-submitted'
   if name=='freeze-first-host-cas' and not (self.state/'host-activation-values.private.json').exists():proof='no-host-activation-input-submitted'
   if self.args.retry_phase!=name or proof is None:raise RuntimeError('Original phase '+name+' is unresolved; inspect its original intent, do not replay')
   self.report.setdefault('reconciliations',[]).append({'phase':name,'previous':copy.deepcopy(old),'proof':proof,'unix':time.time()});del self.report['steps'][name];self.save()
  self.report['steps'][name]={'status':'submitted','submittedUnix':time.time()};self.report['status']='running';self.save()
  try:action()
  except Exception as e:self.report['status']='incomplete';self.report['steps'][name]['errorType']=type(e).__name__;self.save();raise
  self.report['steps'][name].update(status='completed',finishedUnix=time.time());self.save();print(json.dumps({'phase':name,'status':'completed'}),flush=True)
 def create(self,obj):
  m=obj['metadata'];m.setdefault('labels',{})['neon.tech/site-bootstrap']=self.config['name'];self.private('resources/'+obj['kind']+'-'+m.get('namespace','cluster')+'-'+m['name']+'.private.json',obj)
  if self.get(obj['kind'],m['name'],m.get('namespace')):raise RuntimeError('Fresh bootstrap must not adopt existing '+obj['kind']+'/'+m['name'])
  actual=json.loads(self.command('kubectl','create','-f','-','-o','json',input=json.dumps(obj).encode()));self.report['createdResources'].append({'kind':obj['kind'],'namespace':m.get('namespace'),'name':m['name'],'uid':actual['metadata']['uid']});self.save();return actual
 def secret(self,name,data,ns=None,type='Opaque',immutable=False):
  obj={'apiVersion':'v1','kind':'Secret','metadata':{'name':name,'namespace':ns or self.ns['workload']},'type':type,'stringData':data}
  if immutable:obj['immutable']=True
  return self.create(obj)
 def preflight(self):
  version=self.kube('version')['serverVersion'];minor=re.sub('[^0-9]','',version['minor'])
  if version['major']!='1' or minor!=self.config['kubernetesMinor']:raise RuntimeError('实际 Kubernetes 版本与显式站点及发行资格不一致，尚未创建产品资源')
  if 'computeQualification' in self.config or self.sql_wake:
   for ns in (self.ns['workload'],self.ns['platform']):
    existing=self.get('namespace',ns)
    if existing and not any(r['kind']=='Namespace' and r['name']==ns and r['uid']==existing['metadata']['uid'] for r in self.report['createdResources']):
     raise RuntimeError('A dedicated qualification site must create its own workload and platform namespaces')
  if 'consolePublicOrigin' in self.config:
   control=self.values['control']
   identity=console_identity(self.config['consolePublicOrigin'],control['service'],self.config['name'])
   if control['web'].get('tlsSecret')!=identity['secret'] or control['api'].get('cookieSecure') is not True or control['service']['port']!=443:
    raise RuntimeError('Console origin, TLS Secret, Service and secure cookies must agree before installation')
   if control['service']['type']=='NodePort':
    require_node_port_free(control['service']['nodePort'],self.kube('get','services','-A')['items'],'Console')
  # 旧站点冻结输入没有 sqlService，继续按原值恢复。新站点先确认 SQL 入口值及端口占用，再创建资源。
  if 'sqlService' in self.config:
   control=self.values['control'];proxy=self.values['core']['proxy']['service'];public=proxy['public']
   sql=validate_sql_service(self.config['sqlService'],control['service']);external=sql['type']=='NodePort'
   api=control['api']
   if (public['enabled'],public['type'],public.get('nodePort'),api['publicProxyHost'],api['publicProxyPort'],api['pgTLSMode']) != (external,sql['type'],sql.get('nodePort'),sql.get('host',''),sql.get('nodePort',proxy['port']),'verify-full'):
    raise RuntimeError('SQL Service、控制面连接信息、TLS 模式与原站点输入不一致')
   if external:
    require_external_sql_host(sql,self.config['namespaces']['workload'],self.config['clusterDomain'],proxy)
    require_sql_node_port_free(sql['nodePort'],self.kube('get','services','-A')['items'])
  refs=set();storageClasses=set()
  def collect(value):
   if isinstance(value,dict):
    for key,item in value.items():
     if key in ('storageClass','storageClassName') and isinstance(item,str) and item:storageClasses.add(item)
     collect(item)
   elif isinstance(value,list):
    for item in value:collect(item)
   elif isinstance(value,str) and '@sha256:' in value:refs.add(value)
  collect(self.values);catalog=host_document((self.base/self.config['catalogTemplate']).read_bytes())
  validate_realtime_site(self,catalog)
  collect(catalog);refs,deferred=preflight_image_references(self.config,self.values,catalog);refs.update(validate_function_site(self));self.report['nonSiteValueReferencesDeferredToRender']=deferred;self.checkImages(refs)
  # 核验声明的入口和镜像后再核对已安装 CRD，仍须在任何新建资源前完成。
  from standard_neonvm_crd import supply,transition,VM
  package=pathlib.Path(__file__).resolve().parents[1]
  target,entry,crdSource=supply(package)
  sourceLock=package/'standard-source-lock.json'
  if sourceLock.exists() and json.loads(sourceLock.read_bytes()).get('neonvmCRDs')!=crdSource:
   raise RuntimeError('Standard package NeonVM CRD source lock differs')
  chart=(self.base/self.entries['neonvm']['chart']).resolve()
  if digest((chart/'crds/neonvm.yaml').read_bytes())!=crdSource['bundleSHA256']:
   raise RuntimeError('Selected NeonVM Chart CRDs differ from the release')
  retained=self.get('crd',VM)
  if retained and transition(retained,target,entry)[0]:
   raise RuntimeError('Existing NeonVM CRD requires the reviewed standard-neonvm-crd.py transition')
  preflight_entries(self)
  for storageClass in storageClasses:
   if not self.get('storageclass',storageClass):raise RuntimeError('声明的存储类不存在；尚未创建产品资源')
  existing=json.loads(self.command(self.helm,'list','-A','-o','json'))
  if any(any(r['name']==e['release'] and r['namespace']==e['namespace'] for r in existing) for e in self.entries.values()):raise RuntimeError('Fresh install requires all selected releases absent')
  required=['certificates.cert-manager.io','network-attachment-definitions.k8s.cni.cncf.io']
  if self.values['neonvm'].get('network',{}).get('secondary',{}).get('enabled',True):required+=['ippools.whereabouts.cni.cncf.io']
  for crd in required:
   if not self.get('crd',crd):raise RuntimeError('Missing declared platform prerequisite '+crd)
  branch_issuer_platform(self)
  if self.get('crd','virtualmachines.vm.neon.tech') and self.kube('get','virtualmachines.vm.neon.tech','-A')['items']:raise RuntimeError('Existing VM requires original retirement')
  for n in self.kube('get','nodes')['items']:
   if any(k in n['metadata'].get('annotations',{}) for k in ('internal.autoscaling.neon.tech/dsga-host-ledger-v1','internal.autoscaling.neon.tech/dsga-host-origin-v1','internal.autoscaling.neon.tech/dsga-host-decommission-v1')):raise RuntimeError('Fresh install requires confirmed completion of the original Host domain cleanup')
  if any(v['spec'].get('claimRef',{}).get('namespace')==self.ns['workload'] for v in self.kube('get','persistentvolumes')['items']):raise RuntimeError('Old dedicated PVs remain; finish the original data cleanup before fresh installation')
  for ns in set(self.ns.values())|{e['namespace'] for e in self.entries.values()}:
   if not self.get('namespace',ns):self.create({'apiVersion':'v1','kind':'Namespace','metadata':{'name':ns}})
  self.report['serverVersion']=version['gitVersion'];self.save()
 def rootCA(self,name):
  directory=self.state/'pki';directory.mkdir(exist_ok=True,mode=0o700);key=directory/(name+'.key');cert=directory/(name+'.crt')
  subject=(self.config['name']+' '+name)
  if len(subject)>64:subject=self.config['name'][:40]+'-'+digest(subject.encode())[:12]+' '+name[:10]
  self.command('openssl','req','-x509','-newkey','ec','-pkeyopt','ec_paramgen_curve:P-256','-nodes','-days','3650','-subj','/CN='+subject,'-addext','basicConstraints=critical,CA:TRUE,pathlen:0','-addext','keyUsage=critical,keyCertSign,cRLSign','-keyout',str(key),'-out',str(cert));return key,cert
 def sqlWakeCredentials(self):
  # This entire phase is covered by the immutable installation receipt. Never
  # replace a partially generated keypair, even if the Secret was not created.
  cfg=self.sql_wake
  names=cfg['names']
  directory=self.state/'pki'
  def identity(role,hostname,purpose):
   prefix='sql-wake-'+role
   if any(directory.glob(prefix+'.*')) or any(directory.glob(prefix+'-issuer.*')):
    raise RuntimeError('Reconcile original SQL wake PKI before retrying')
   issuer,ca=self.rootCA(prefix+'-issuer')
   key,csr,cert,ext=[directory/(prefix+'.'+suffix) for suffix in ('key','csr','crt','cnf')]
   ext.write_text('basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n'
                  'extendedKeyUsage='+purpose+'\nsubjectAltName=DNS:'+hostname+'\n')
   self.command('openssl','req','-new','-newkey','ec','-pkeyopt','ec_paramgen_curve:P-256','-nodes',
                '-subj','/CN='+prefix,'-keyout',str(key),'-out',str(csr))
   self.command('openssl','x509','-req','-in',str(csr),'-CA',str(ca),'-CAkey',str(issuer),
                '-CAcreateserial','-days',str(cfg['days']),'-extfile',str(ext),'-out',str(cert))
   self.command('openssl','verify','-purpose','sslclient' if purpose=='clientAuth' else 'sslserver',
                '-verify_hostname',hostname,'-CAfile',str(ca),str(cert))
   return {'tls.key':key.read_text(),'tls.crt':cert.read_text()},ca.read_text()
  front,frontCA=identity('adapter-server',cfg['adapter'],'serverAuth')
  client,clientCA=identity('adapter-client',cfg['adapter'],'clientAuth')
  server,serverCA=identity('broker-server',cfg['broker'],'serverAuth')
  # Only the public CA of the client issuer belongs next to the Broker leaf.
  server['ca.crt']=clientCA
  for role,pair in [('adapter-server',front),('adapter-client',client),('broker-server',server)]:
   self.secret(names[role],pair,type='kubernetes.io/tls',immutable=True)
  for role,ca in [('adapter-ca',frontCA),('broker-ca',serverCA)]:
   self.secret(names[role],{'ca.crt':ca},immutable=True)
  self.secret(names['ticket'],{'ticketKey':base64.b64encode(secrets.token_bytes(32)).decode('ascii')},immutable=True)
  self.secret(names['bearer'],{'proxyToken':secrets.token_urlsafe(32)},immutable=True)
 def credentials(self):
  if self.sql_wake:self.sqlWakeCredentials()
  core=self.values['core'];control=self.values['control'];metadata=self.values['metadata'];pageserver=self.values['pageserver'];adapter=self.values['adapter'];ns=self.ns['workload'];token=lambda:secrets.token_urlsafe(32)
  cpPassword=token();controllerPassword=token();admin=token();self.private('admin.private.json',{'username':'admin','password':admin})
  self.secret(metadata.get('existingSecret','neon-control-v2-db'),{'password':cpPassword});self.secret(control['api']['existingSecret'],{'database-url':'postgresql://'+metadata.get('username','neon_control_v2')+':'+cpPassword+'@'+metadata.get('fullnameOverride','neon-control-v2-db')+':5432/'+metadata.get('database','neon_control_v2')+'?sslmode=disable','admin-password':admin,'idempotency-key':base64.b64encode(secrets.token_bytes(32)).decode()})
  self.secret(core['storageController']['existingSecret'],{'password':controllerPassword,'url':'postgresql://neon_controller:'+controllerPassword+'@controller-db:5432/storage_controller'})
  self.secret(core['minio']['existingSecret'],{'accessKey':'neon'+secrets.token_hex(8),'secretKey':secrets.token_hex(16)});self.secret(core['proxy']['authSecret'],{'proxyToken':token()});self.secret(core['storageController']['hookTokenSecret'],{'token':token()})
  if self.object_tls:prepare_object_credentials(self)
  endpoint=('https://' if self.object_tls else 'http://')+'minio.'+ns+'.svc.'+self.domain+':9000'
  product=core['minio']['productStorage'];access='neon-product-'+secrets.token_hex(12);key=token();config={'endpoint':endpoint,'bucket':product.get('bucket','neon-product-blobs'),'region':core['minio']['region'],'access_key':access,'secret_key':key,'lab_http':not self.object_tls};self.secret(product['existingSecret'],{'accessKey':access,'secretKey':key,'config.json':json.dumps(config)},immutable=True)
  self.secret(adapter['routesSecret'],{'routes.json':'{}'});self.create({'apiVersion':'v1','kind':'ConfigMap','metadata':{'name':adapter['notificationsConfigMap'],'namespace':ns},'data':{'receipts.json':'{}'}})
  caKey,caCert=self.rootCA('storage-management');ca=caCert.read_text();mgmt=core['storageController']['management'];self.secret(mgmt['issuerName'],{'tls.key':caKey.read_text(),'tls.crt':ca},type='kubernetes.io/tls');self.create({'apiVersion':'cert-manager.io/v1','kind':'Issuer','metadata':{'name':mgmt['issuerName'],'namespace':ns},'spec':{'ca':{'secretName':mgmt['issuerName']}}})
  sign=self.state/'pki/storage-signing.key';self.command('openssl','genpkey','-algorithm','ED25519','-out',str(sign));public=self.command('openssl','pkey','-in',str(sign),'-pubout').decode()
  def jwt(scope):
   enc=lambda b:base64.urlsafe_b64encode(b).rstrip(b'=');message=enc(b'{"alg":"EdDSA","typ":"JWT"}')+b'.'+enc(json.dumps({'scope':scope},separators=(',',':')).encode());path=self.state/'pki/jwt-input.private';path.write_bytes(message);signature=self.command('openssl','pkeyutl','-sign','-rawin','-inkey',str(sign),'-in',str(path));return (message+b'.'+enc(signature)).decode()
  self.secret(mgmt['authSecret'],{'public_key':public,'pageserver_token':jwt('pageserverapi'),'safekeeper_token':jwt('safekeeperdata'),'peer_token':jwt('admin')});self.secret(adapter['storageManagement']['profile']['credential_secret_name'],{'public_key':public,'ca.crt':ca,'observe_token':jwt('scrubber')});self.secret(mgmt['pageserverUpcallSecret'],{'token':jwt('generations_api'),'ca.crt':ca})
  catalog=host_document((self.base/self.config['catalogTemplate']).read_bytes());client=catalog['releases'][0]['creation']['storage']['credential_secret_name'];self.secret(client,{'public_key':public,'ca.crt':ca,'observe_token':jwt('scrubber'),'create_token':jwt('pageserverapi')})
  proxyKey,proxyRoot=self.rootCA('proxy-root');directory=self.state/'pki';key=directory/'proxy.key';csr=directory/'proxy.csr';cert=directory/'proxy.crt';host=control['api']['proxyHost'];ext=directory/'proxy-ext.cnf'
  sans=['DNS:'+host,'DNS:proxy','DNS:proxy.'+ns+'.svc']
  sql=self.config.get('sqlService',{})
  if sql.get('type')=='NodePort':sans.append(sql_certificate_san(sql['host']))
  ext.write_text('basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nsubjectAltName='+','.join(dict.fromkeys(sans))+'\n')
  self.command('openssl','req','-new','-newkey','rsa:2048','-nodes','-subj','/CN='+host,'-keyout',str(key),'-out',str(csr));self.command('openssl','x509','-req','-in',str(csr),'-CA',str(proxyRoot),'-CAkey',str(proxyKey),'-CAcreateserial','-days','365','-extfile',str(ext),'-out',str(cert))
  if sql.get('type')=='NodePort':
   kind=sql_certificate_san(sql['host']).split(':',1)[0]
   flag='-verify_ip' if kind=='IP' else '-verify_hostname'
   self.command('openssl','verify','-CAfile',str(proxyRoot),'-purpose','sslserver',flag,sql['host'],str(cert))
  self.secret(core['proxy']['tlsSecret'],{'tls.key':key.read_text(),'tls.crt':cert.read_text(),'ca.crt':proxyRoot.read_text()},type='kubernetes.io/tls');self.secret(control['api']['pgCASecret'],{'ca.crt':proxyRoot.read_text()})
  if 'consolePublicOrigin' in self.config:
   install_console_certificate(self,console_identity(self.config['consolePublicOrigin'],control['service'],self.config['name']))
  if 'branchServices' in self.config:
   install_branch_trust(self)
  entries=control.get('objectEntrances',{})
  for role,purpose in [('s3','s3'),('minioConsole','minio-console')]:
   if role in entries:
    entry=entries[role];identity=console_identity(entry['origin'],{'type':'NodePort','nodePort':entry['nodePort']},self.config['name'])
    identity['secret']=entry['tlsSecret']
    install_console_certificate(self,identity,purpose,role+'Access')
  if control['backendCredentials']['enabled']:
   keyring={'active':'v1','keys':{'v1':base64.b64encode(secrets.token_bytes(32)).decode('ascii')}}
   self.secret(control['backendCredentials']['existingSecret'],{'keyring.json':json.dumps(keyring)},immutable=True)
 def checkImages(self,refs):
  verified=verify_images(self.config,refs)
  self.report['harborVerified']=sorted(set(self.report.get('harborVerified',[]))|set(verified));self.save()
 def claimBootstrapNamespace(self,doc,entry):
  if doc.get('kind')!='Namespace':return
  name=doc['metadata']['name'];actual=self.get('namespace',name)
  if actual is None:return
  m=actual['metadata'];annotations=m.get('annotations',{});expected={'meta.helm.sh/release-name':entry['release'],'meta.helm.sh/release-namespace':entry['namespace']}
  if all(annotations.get(k)==v for k,v in expected.items()) and m.get('labels',{}).get('app.kubernetes.io/managed-by')=='Helm':return
  if not any(r['kind']=='Namespace' and r['name']==name and r['uid']==m['uid'] for r in self.report['createdResources']) or m.get('labels',{}).get('neon.tech/site-bootstrap')!=self.config['name'] or any(k in annotations and annotations[k]!=v for k,v in expected.items()):raise RuntimeError('Cannot adopt a namespace outside this original bootstrap intent')
  patched=dict(annotations,**expected);patch=[{'op':'test','path':'/metadata/uid','value':m['uid']},{'op':'test','path':'/metadata/resourceVersion','value':m['resourceVersion']},{'op':'test','path':'/metadata/labels/neon.tech~1site-bootstrap','value':self.config['name']},{'op':'add','path':'/metadata/labels/app.kubernetes.io~1managed-by','value':'Helm'},{'op':'add','path':'/metadata/annotations','value':patched}];self.private('namespace-ownership/'+name+'.json',{'originalUID':m['uid'],'patch':patch});self.command('kubectl','patch','namespace',name,'--type=json','-p',json.dumps(patch))
 def helmApply(self,id,stage=None,wait=True):
  self.checkContract()
  e=self.entries[id];valuesFile=self.state/'values'/((stage or id)+'.private.json')
  if valuesFile.exists():
   if json.loads(valuesFile.read_text())!=self.values[id]:raise RuntimeError('Original Helm phase inputs changed; reconcile the frozen operation')
  else:self.private(str(valuesFile.relative_to(self.state)),self.values[id])
  chart=(self.base/e['chart']).resolve();render=self.command(self.helm,'template',e['release'],str(chart),'-n',e['namespace'],'--kube-version',self.report['serverVersion'],'-f',str(valuesFile));docs=[d for d in self.manifests(render) if isinstance(d,dict)];refs=set()
  def collect(v):
   if isinstance(v,dict):
    for k,x in v.items():
     if k=='image' and isinstance(x,str):refs.add(x)
     else:collect(x)
   elif isinstance(v,list):
    for x in v:collect(x)
  for doc in docs:collect(doc)
  self.checkImages(refs);phase='helm-'+(stage or id)
  old=self.report['steps'].get(phase)
  if id=='gateway' and old and old['status']!='completed':raise RuntimeError('Reconcile the original Gateway operation')
  if old and old['status']!='completed' and self.args.retry_phase==phase:
   resultFile=self.state/('helm/'+(stage or id)+'-result.json')
   if not resultFile.exists() or json.loads(resultFile.read_text())['exitCode']==0:raise RuntimeError('Retry requires a confirmed failed native Helm process')
   releases=json.loads(self.command(self.helm,'list','-A','--all','-o','json'))
   if any(r['name']==e['release'] and r['namespace']==e['namespace'] for r in releases):raise RuntimeError('Original release exists; reconcile its exact history instead of replaying install')
   self.report.setdefault('reconciliations',[]).append({'phase':phase,'previous':copy.deepcopy(old),'proof':'known-failed-helm-exit-and-release-absent','unix':time.time()});del self.report['steps'][phase];self.save()
  def apply():
   if id=='control':self.currentPhysicalHosts()
   if id=='gateway':
    args=gateway_command(self.helm,stage,e['release'],str(chart),e['namespace'],str(valuesFile))
    self.beforeGatewayApply(stage)
   else:
    for doc in docs:self.claimBootstrapNamespace(doc,e)
    args=[self.helm,'upgrade','--install',e['release'],str(chart),'-n',e['namespace'],'--reset-values','-f',str(valuesFile),'--timeout','8m']
   if wait:args+=['--wait']
   result=subprocess.run(args,capture_output=True,timeout=520);self.private('helm/'+(stage or id)+'-result.json',{'exitCode':result.returncode,'stdoutSHA256':digest(result.stdout),'stderrSHA256':digest(result.stderr)});(self.state/('helm/'+(stage or id)+'.private.log')).write_bytes(result.stdout+result.stderr)
   if result.returncode:raise RuntimeError('Helm application failed; inspect original release history')
   if id=='gateway':self.gatewayStage('trust' if stage else 'install',record=True)
  self.phase(phase,apply)
 def bindGatewayArtifact(self):
  self.checkContract()
  package=pathlib.Path(__file__).resolve().parents[1]
  lock=json.loads(safe_path(package/'standard-source-lock.json').read_text())
  if self.sql_wake:
   from standard_sql_wake_artifacts import verify_sql_wake_artifacts
   self.report['sqlWakeApprovalSHA256']=verify_sql_wake_artifacts(
    lock,self.config['registry'],self.values,image_project=self.config['imageProject'])
  values=self.values['gateway'];runtime=values.setdefault('runtime',{})
  binary=gateway_artifact(lock,self.config['registry'],values['image']['reference'],self.gatewayInputCA)
  if (runtime.get('mode','image')!='image' or runtime.get('binaryHostPath') or
      runtime.get('binarySha256') not in (None,'',binary) or values['service']['type']!='ClusterIP'):
   raise RuntimeError('Gateway must use the frozen image and internal Service')
  runtime.update(mode='image',binarySha256=binary)
  self.gatewayInitial=copy.deepcopy(values)
  entry=self.entries['gateway']
  gateway_routes(entry['namespace'],entry['release'],self.values['control']['api'],self.values['autoscaler']['dsga']['agent'])
  self.checkContract()

 def gatewayPublicProjection(self,stage):
  dsga=self.values['gateway']['dsga'];agent=dsga['agentNamespace'];name=dsga['pki']['agentCASecret']
  entry=self.entries['gateway'];ns=entry['namespace'];release=entry['release']
  # Never fetch data for an unrelated Secret. Only the single public CA key is projected.
  if stage=='install':
   raw=self.command('kubectl','-n',agent,'get','secret',name,'--ignore-not-found','-o','name')
   if raw.strip():raise RuntimeError('Gateway public CA projection already exists')
   return None
  fields=('{{.metadata.uid}}','{{index .metadata.labels "app.kubernetes.io/managed-by"}}',
          '{{index .metadata.annotations "meta.helm.sh/release-name"}}',
          '{{index .metadata.annotations "meta.helm.sh/release-namespace"}}',
          '{{if .metadata.deletionTimestamp}}deleting{{else}}current{{end}}',
          '{{.type}}','{{len .data}}','{{index .data "ca.crt"}}')
  raw=self.command('kubectl','-n',agent,'get','secret',name,'-o','go-template='+'|'.join(fields))
  parts=raw.decode('ascii').split('|')
  if (len(parts)!=8 or not parts[0] or parts[0]=='<no value>' or parts[1:7]!=['Helm',release,ns,'current','Opaque','1']
      or digest(base64.b64decode(parts[7],validate=True))!=self.report['gatewayPublicCASHA256']):
   raise RuntimeError('Gateway public trust projection identity differs')
  return parts[0]

 def gatewayStage(self,stage,record=False):
  self.checkContract()
  e=self.entries['gateway'];release=e['release'];ns=e['namespace']
  def history():
   return gateway_history(json.loads(self.command(self.helm,'history',release,'-n',ns,'--max','3','-o','json')),stage)
  current=history()
  def revision(number):
   expected=self.gatewayInitial if number==1 else self.values['gateway']
   key='gateway' if number==1 else 'gateway-trust'
   frozen=json.loads(safe_path(self.state/'values'/(key+'.private.json')).read_text())
   args=(release,'-n',ns,'--revision',str(number))
   observed=json.loads(self.command(self.helm,'get','values',*args,'-o','json'))
   values=gateway_revision_values(expected,frozen,observed)
   return {'values':values,'manifest':digest(self.command(self.helm,'get','manifest',*args))}
  first=revision(1)
  selected=first if stage=='install' else revision(current)
  service=self.kube('-n',ns,'get','service',release)
  deployment=self.kube('-n',ns,'get','deployment',release)
  identity=gateway_observation(service,deployment,ns,release,self.values['gateway'])
  projection=self.gatewayPublicProjection(stage)
  if history()!=current:raise RuntimeError('Gateway history changed during verification')
  receipt={'revision':current,'identity':identity,'publicProjectionUID':projection,'content':selected}
  stages=self.report.setdefault('gatewayStages',{})
  if stage=='trust' and stages.get('install')!={'revision':1,'identity':identity,'publicProjectionUID':None,'content':first}:
   raise RuntimeError('Original Gateway identity changed')
  if record and stage not in stages:
   stages[stage]=receipt
   self.save()
  if stages.get(stage)!=receipt:raise RuntimeError('Original Gateway receipt missing or changed')

 def gatewayTrustCurrent(self):
  dsga=self.values['gateway']['dsga'];namespace=self.entries['gateway']['namespace']
  for key,secret in [('gatewayPublicCASHA256',dsga['pki']['rootSecretName']),('gatewayPublicLeafSHA256',dsga['tlsSecret'])]:
   crt=self.command('kubectl','-n',namespace,'get','secret',secret,'-o',r'jsonpath={.data.tls\.crt}')
   if digest(base64.b64decode(crt,validate=True))!=self.report[key]:raise RuntimeError('Gateway certificate changed during bootstrap')

 def beforeGatewayApply(self,stage):
  self.checkContract()
  if stage is None:
   e=self.entries['gateway'];release=e['release'];ns=e['namespace']
   if self.get('service',release,ns) or self.get('deployment',release,ns):
    raise RuntimeError('Gateway bootstrap cannot adopt existing resources')
   self.gatewayPublicProjection('install')
  else:
   if stage!='gateway-trust':raise RuntimeError('Unexpected Gateway bootstrap stage')
   self.gatewayTrustCurrent()
   self.gatewayStage('install')

 def bootstrapGateway(self):
  # A confirmed second revision must never be checked as a first installation.
  progress=gateway_progress(self.report['steps'])
  if progress==0:self.helmApply('gateway')
  if progress<2:self.phase('gateway-public-trust',self.trustGateway)
  frozen=json.loads(safe_path(self.state/'gateway-trust-values.private.json').read_text())
  self.values['gateway']=gateway_frozen_values(self.values['gateway'],frozen,self.report['gatewayPublicCASHA256'])
  if progress<3:self.helmApply('gateway','gateway-trust')
  self.gatewayTrustCurrent()
  if progress<4:self.phase('gateway-trust-identity',lambda:self.gatewayStage('trust'))
  else:self.gatewayStage('trust')


 def trustGateway(self):
  self.gatewayStage('install')
  entry=self.entries['gateway'];gateway=self.values['gateway']['dsga'];pki=gateway['pki'];namespace=entry['namespace']
  root_name=pki.get('rootSecretName') or (entry['release']+'-dsga-root-ca')[:63].rstrip('-')
  leaf_name=gateway['tlsSecret']
  if root_name==leaf_name:raise RuntimeError('Gateway root and leaf Secret must differ')
  def certificate(secret):
   value=self.command('kubectl','-n',namespace,'get','secret',secret,'-o',r'jsonpath={.data.tls\.crt}')
   return base64.b64decode(value,validate=True)
  ca=certificate(root_name);leaf=certificate(leaf_name)
  ca_file=self.state/'gateway-root-public.crt';ca_file.write_bytes(ca)
  leaf_file=self.state/'gateway-leaf-public.crt';leaf_file.write_bytes(leaf)
  text=self.command('openssl','x509','-in',str(ca_file),'-text','-noout').decode()
  if 'CA:TRUE' not in text or 'Certificate Sign' not in text:raise RuntimeError('Gateway trust requires a signing CA')
  service_host=entry['release']+'.'+namespace+'.svc'
  if self.values['control']['api']['computeControlHost']!=service_host:raise RuntimeError('Gateway control host differs from the bound Service')
  for url,port in ((self.values['control']['api']['computeGatewayURL'],8443),(self.values['autoscaler']['dsga']['agent']['gatewayURL'],8444)):
   endpoint=urllib.parse.urlsplit(url)
   if (endpoint.scheme,endpoint.hostname,endpoint.port)!=('https',service_host,port):raise RuntimeError('Gateway Service routes differ from the release')
  def extension(name):return self.command('openssl','x509','-in',str(leaf_file),'-noout','-ext',name).decode('ascii')
  gateway_certificate_scope(namespace,extension('subjectAltName'),extension('extendedKeyUsage'))
  self.command('openssl','verify','-CAfile',str(ca_file),'-purpose','sslserver','-verify_hostname',service_host,str(leaf_file))
  pki['agentCABundle']=ca.decode('ascii');self.private('gateway-trust-values.private.json',self.values['gateway'])
  self.report.update(gatewayPublicCASHA256=digest(ca),gatewayPublicLeafSHA256=digest(leaf),gatewayServiceHost=service_host)
  self.save()
 def eligibleNodes(self):
  selected=[]
  for n in self.kube('get','nodes')['items']:
   m=n['metadata'];s=n['spec'];status=n['status'];labels=m.get('labels',{})
   if any(labels.get(k)!=v for k,v in self.config.get('computeNodeSelector',{}).items()):continue
   if m.get('deletionTimestamp') or s.get('unschedulable') or any(k in labels for k in ('node-role.kubernetes.io/control-plane','node-role.kubernetes.io/master')) or labels.get('kubernetes.io/os')!='linux' or labels.get('kubernetes.io/arch')!='amd64' or any(t.get('effect') in ('NoSchedule','NoExecute') for t in s.get('taints',[])):continue
   kvm=status.get('allocatable',{}).get('neonvm/kvm')
   if not any(c['type']=='Ready' and c['status']=='True' for c in status['conditions']) or kvm is None or quantity(kvm)<1:continue
   if m.get('annotations',{}).get('internal.autoscaling.neon.tech/dsga-host-ledger-v1'):raise RuntimeError('Existing Host domain requires original settlement and decommission')
   selected.append(n)
  if not 1<=len(selected)<=16:raise RuntimeError('Current qualified Host protocol requires 1..16 eligible observed nodes')
  return sorted(selected,key=lambda n:n['metadata']['name'])
 def hosts(self):
  selected=self.eligibleNodes();auto=self.values['autoscaler'];d=auto['dsga'];policy=self.config['hostPolicy'];profile=policy['profile']
  # Check every selected node before creating the first Lease. The final
  # binding uses the UID returned by the API, never a scheduler hint.
  rows=[];identities={}
  pools=policy.get('systemHugePools')
  if 'systemHugePools' in policy and pools is None:raise ValueError('Missing system pools')
  for n in selected:
   meta=n['metadata']
   host_bootstrap_row(n,{'node_name':meta['name'],'node_uid':meta['uid']},profile,policy['systemBytes'],pools)
  for n in selected:
   m=n['metadata'];name=m['name'];uid=m['uid'];lease=self.create({'apiVersion':'coordination.k8s.io/v1','kind':'Lease','metadata':{'name':'neon-dsga-host-'+name,'namespace':self.ns['workload'],'annotations':{'internal.autoscaling.neon.tech/dsga-host-lease-v1':'1:'+uid+':'+name},'ownerReferences':[{'apiVersion':'v1','kind':'Node','name':name,'uid':uid,'controller':True}]},'spec':{}})
   binding={'node_name':name,'node_uid':uid,'namespace':self.ns['workload'],'lease_name':lease['metadata']['name'],'lease_uid':lease['metadata']['uid']};rows.append(host_bootstrap_row(n,binding,profile,policy['systemBytes'],pools));identities[name]=uid
  d['hostIdentities']=identities;d['scheduler']['nodes']=rows;d['scheduler']['enabled']=False;pods=self.kube('get','pods','-A')['items'];d['scheduler']['podProtectionNamespaces']=pod_protection_namespaces(d['scheduler']['podProtectionNamespaces'], active_host_namespaces(pods, identities) - {self.ns['workload']});access=self.values['runtime-access'];access.update(allowedNodes=sorted(identities),hostLeaseNamespace=self.ns['workload'],hostLeaseNames=[r['binding']['lease_name'] for r in rows]);self.private('hosts.private.json',{'autoscaler':auto,'runtime-access':access});self.report['selectedHosts']=[{'name':n['metadata']['name'],'uid':n['metadata']['uid']} for n in selected];self.save()
 def prepareSockets(self):
  auto=self.values['autoscaler'];directories=[v['hostDirectory'] for v in [auto['dsga']['agent']['resourceReadSocket'],auto['dsga']['agent']['controlSocket']] if v['enabled']]
  if any(not re.fullmatch('/run/[a-zA-Z0-9_.-]+',p) for p in directories):raise RuntimeError('Socket bootstrap is limited to explicit private directories directly under /run')
  commands=[]
  for p in directories:
   path='/host-run/'+p.removeprefix('/run/');commands.append('p='+path+'; if test -L "$p"; then exit 1; fi; if test -e "$p"; then test -d "$p"; test "$(stat -c %u:%a "$p")" = 0:700; else mkdir -m 700 "$p"; fi')
  script='set -eu\n'+'\n'.join(commands)+'\nsleep 600\n';labels={'app':'neon-site-socket-bootstrap','neon.tech/site-bootstrap':self.config['name']};ds={'apiVersion':'apps/v1','kind':'DaemonSet','metadata':{'name':'neon-site-socket-bootstrap','namespace':self.ns['platform']},'spec':{'selector':{'matchLabels':{'app':labels['app']}},'template':{'metadata':{'labels':labels},'spec':{'automountServiceAccountToken':False,'nodeSelector':{'kubernetes.io/os':'linux','kubernetes.io/arch':'amd64'},'affinity':{'nodeAffinity':{'requiredDuringSchedulingIgnoredDuringExecution':{'nodeSelectorTerms':[{'matchExpressions':[{'key':'kubernetes.io/hostname','operator':'In','values':[h['name'] for h in self.report['selectedHosts']]}]}]}}},'containers':[{'name':'prepare','image':self.values['core']['global']['initImage'],'command':['sh','-ec',script],'resources':{'requests':{'cpu':'10m','memory':'16Mi'},'limits':{'cpu':'100m','memory':'32Mi'}},'securityContext':{'runAsUser':0,'allowPrivilegeEscalation':False},'volumeMounts':[{'name':'run','mountPath':'/host-run'}]}],'volumes':[{'name':'run','hostPath':{'path':'/run','type':'Directory'}}]}}}}
  self.checkImages({self.values['core']['global']['initImage']});self.create(ds);self.command('kubectl','-n',self.ns['platform'],'rollout','status','daemonset/neon-site-socket-bootstrap','--timeout=120s',timeout=140);self.command('kubectl','-n',self.ns['platform'],'delete','daemonset','neon-site-socket-bootstrap','--wait=true','--timeout=90s',timeout=110)
 def activateHosts(self):
  auto=self.values['autoscaler'];d=auto['dsga'];tool=(pathlib.Path(__file__).resolve().parent/'host-pod-preflight.mjs').as_uri();code='import fs from "node:fs";import {inspectHostPodLimits} from '+json.dumps(tool)+';let input=JSON.parse(fs.readFileSync(0,"utf8"));console.log(JSON.stringify(inspectHostPodLimits(input.pods,input.hosts)));';deadline=time.monotonic()+120
  while True:
   pods=self.kube('get','pods','-A');observed=json.loads(self.command(self.node,'--input-type=module','-e',code,input=json.dumps({'pods':pods,'hosts':sorted(d['hostIdentities'])}).encode()));self.private('host-hard-limits.json',observed)
   if observed['ready']:
    namespaces=active_host_namespaces(pods['items'],d['hostIdentities'])
    check_pod_protection(namespaces | set(d['scheduler']['podProtectionNamespaces']) | {self.ns['workload']})
    break
   self.private('host-preflight-history/'+str(time.time_ns())+'.json',observed)
   if time.monotonic()>deadline:raise RuntimeError('Original ordinary Pod hard limits or termination state are not confirmed; inspect host-hard-limits.json')
   time.sleep(3)
  nodes={n['metadata']['name']:n for n in self.kube('get','nodes')['items']}
  for row in d['scheduler']['nodes']:
   n=nodes[row['binding']['node_name']];m=n['metadata']
   if m['uid']!=row['binding']['node_uid'] or m.get('annotations',{}).get('internal.autoscaling.neon.tech/dsga-host-ledger-v1'):raise RuntimeError('First Host initialization requires original unused identity')
   approved=self.config['hostPolicy']
   observed=host_bootstrap_row(n,row['binding'],approved['profile'],approved['systemBytes'],approved.get('systemHugePools'))
   if (row['profile']!=observed['profile'] or row['system_bytes']!=observed['system_bytes']
    or ('system_huge_pools' in row)!=('system_huge_pools' in observed)
    or row.get('system_huge_pools')!=observed.get('system_huge_pools')):
    raise RuntimeError('Approved Host profile or reserved pools changed before activation')
   if row.get('initialize_mode')!='kubernetes-current-snapshot-v1' or row['kubernetes_budget']!=observed['kubernetes_budget']:raise RuntimeError('原 Host 预算策略在激活前变化，禁止自动刷新批准边界')
   if m.get('annotations',{}).get('internal.autoscaling.neon.tech/dsga-host-origin-v1') or 'autoscaling.neon.tech/dsga-host-ledger-protection' in m.get('finalizers',[]):raise RuntimeError('原 Host 存在残缺保护状态，不能重新建账')
  d['scheduler']['enabled']=True;self.private('host-activation-values.private.json',auto)
 def currentPhysicalHosts(self,first=False):
  policy=self.config['hostPolicy']
  if not accounted_profile(policy['profile']):return None
  d=self.values['autoscaler']['dsga'];scheduler=d['scheduler'];ns=self.ns['workload']
  host_require(scheduler['enabled'] is True,'scheduler not activated')
  rows=physical_bindings(scheduler['nodes'],d['hostIdentities'],ns,self.report,self.values['runtime-access'])
  prior=None
  if not first:
   raw=safe_path(self.state/'initial-host-ledgers.private.json').read_bytes()
   host_require(host_snapshot_hash(raw,scheduler['nodes'])==self.report.get('physicalHostSnapshotSHA256'),'original activation proof missing or changed')
   prior=host_document(raw)
   verify_activation_hosts(list(rows.values()),prior,policy)
  leases=sorted(row['binding']['lease_name'] for row in rows.values())
  def observe():
   return physical_objects(self.kube('-n',ns,'get','leases.coordination.k8s.io',*leases),'Lease',leases)
  before=observe()
  nodes=physical_objects(self.kube('get','nodes',*sorted(rows)),'Node',rows)
  after=observe()
  return physical_snapshot(rows,policy,before,nodes,after,time.time(),prior)
 def verifyHosts(self):
  deadline=time.monotonic()+120;expected=self.values['autoscaler']['dsga']['hostIdentities']
  while time.monotonic()<deadline:
   seen={}
   for n in self.kube('get','nodes')['items']:
    m=n['metadata'];raw=m.get('annotations',{}).get('internal.autoscaling.neon.tech/dsga-host-ledger-v1')
    if m['name'] in expected and m['uid']==expected[m['name']] and raw:seen[m['name']]=json.loads(raw)
   if len(seen)==len(expected):
    profile=self.config['hostPolicy']['profile']
    if accounted_profile(profile):
     seen=self.currentPhysicalHosts(first=True)
    self.private('initial-host-ledgers.private.json',seen)
    if accounted_profile(profile):
     raw=safe_path(self.state/'initial-host-ledgers.private.json').read_bytes()
     host_require(host_exact(host_document(raw),seen),'first observation readback')
     self.report['physicalHostSnapshotSHA256']=host_snapshot_hash(raw,self.values['autoscaler']['dsga']['scheduler']['nodes'])
    return
   time.sleep(3)
  raise RuntimeError('原 Host 首次建账未确认；保留原身份、预算策略与操作收据，只读核实后接续')
 def wireStorage(self):
  ns=self.ns['workload'];core=self.values['core'];mgmt=core['storageController']['management'];service=self.kube('-n',ns,'get','service',mgmt['serviceName']);adapter=self.values['adapter'];name=adapter['storageManagement']['profile']['credential_secret_name'];secret=self.kube('-n',ns,'get','secret',name);adapter['storageManagement']['profile'].update(service_uid=service['metadata']['uid'],credential_secret_uid=secret['metadata']['uid']);self.private('adapter-bound-values.private.json',adapter)
 def catalog(self):
  catalog=host_document((self.base/self.config['catalogTemplate']).read_bytes());ns=self.ns['workload'];nodes=self.values['runtime-access']['allowedNodes'];mgmt=self.values['core']['storageController']['management'];service=self.kube('-n',ns,'get','service',mgmt['serviceName'])
  for release in catalog['releases']:
   c=release['creation'];storage=c['storage'];storage.update(credential_namespace=ns,service_name=mgmt['serviceName'],service_uid=service['metadata']['uid']);secret=self.kube('-n',ns,'get','secret',storage['credential_secret_name']);storage['credential_secret_uid']=secret['metadata']['uid'];c['namespace']=ns;c['vm']['placement']['allowed_node_names']=nodes;supply=c['vm']['generic_guest']['supply'];supply.update(agent_namespace=self.ns['agent'],platform_namespace=self.ns['platform'],node_read_cluster_role=self.values['runtime-access']['nodeReadClusterRole'],host_leases=[{'namespace':ns,'name':name} for name in self.values['runtime-access']['hostLeaseNames']])
  refs=set()
  def collect(v):
   if isinstance(v,dict):
    for x in v.values():collect(x)
   elif isinstance(v,list):
    for x in v:collect(x)
   elif isinstance(v,str) and '@sha256:' in v:refs.add(v)
  verify_catalog_budget(catalog,self.config['hostPolicy'])
  collect(catalog);self.checkImages(refs)
  self.currentPhysicalHosts()
  self.secret(self.values['control']['dsga']['runtimeCatalogSecret'],{'catalog.json':json.dumps(catalog,separators=(',',':'))});self.private('catalog-bound.private.json',catalog)
 def verifySQLPublication(self):
  # 这里只核部署配置，实际拨号和数据库验收按原流程独立完成。
  sql=validate_sql_service(self.config['sqlService'],self.values['control']['service'])
  ns=self.ns['workload'];proxy=self.values['core']['proxy']['service']
  service=self.get('service',proxy['public']['name'],ns)
  # 与 charts/neon-control-plane/templates/_helpers.tpl 使用同一命名约定。
  prefix=self.values['control'].get('fullnameOverride') or self.entries['control']['release']+'-control'
  deployment=self.get('deployment.apps',prefix[:50].removesuffix('-')+'-api',ns)
  verify_sql_publication(sql,ns,self.domain,self.entries,proxy,service,deployment)
 def rollout(self,id):
  e=self.entries[id];manifest=self.command(self.helm,'get','manifest',e['release'],'-n',e['namespace'])
  for doc in self.manifests(manifest):
   if isinstance(doc,dict) and doc.get('kind') in ('Deployment','DaemonSet','StatefulSet'):
    ns=doc['metadata'].get('namespace',e['namespace']);self.command('kubectl','-n',ns,'rollout','status',doc['kind'].lower()+'/'+doc['metadata']['name'],'--timeout=300s',timeout=320)
 def reconcileRelease(self,id,attempt):
  if id=='gateway':raise RuntimeError('A failed Gateway bootstrap requires its original release history and a qualified recovery plan')
  self.checkContract()
  if id not in self.entries or not re.fullmatch('[0-9]{3}',attempt):raise RuntimeError('Explicit selected release and reconciliation attempt required')
  phase='helm-'+id;old=self.report['steps'].get(phase);result=self.state/('helm/'+id+'-result.json');frozen=self.state/('values/'+id+'.private.json');entry=self.entries[id]
  if old is None or old['status']=='completed' or not result.exists() or json.loads(result.read_text())['exitCode']==0:raise RuntimeError('Only an original confirmed failed native Helm process can be reconciled')
  history=json.loads(self.command(self.helm,'history',entry['release'],'-n',entry['namespace'],'--max','20','-o','json'));revision=history[-1]
  if revision['status']!='failed':raise RuntimeError('Original Helm revision is not a known failed terminal revision')
  values=json.loads(frozen.read_text());actual=json.loads(self.command(self.helm,'get','values',entry['release'],'-n',entry['namespace'],'-o','json'))
  if actual!=values:raise RuntimeError('Live Helm user inputs differ from the original frozen operation')
  intent='reconcile-'+id+'-'+attempt
  if intent in self.report.get('releaseReconciliations',{}):raise RuntimeError('Original reconciliation exists; inspect it instead of replaying')
  self.report.setdefault('releaseReconciliations',{})[intent]={'status':'submitted','originalPhase':phase,'originalFailedRevision':revision['revision'],'frozenValuesSHA256':digest(frozen.read_bytes()),'unix':time.time()};self.save();self.values[id]=values;self.helmApply(id,id+'-reconcile-'+attempt);self.rollout(id);old.update(status='completed',resolvedBy=intent,originalNativeExit=json.loads(result.read_text())['exitCode']);self.report['releaseReconciliations'][intent]['status']='completed';self.save();print(json.dumps({'status':'reconciled','originalPhase':phase,'reconciliation':intent,'originalFailurePreserved':True}))
 def install(self):
  # Also apply on resume, before any new cluster mutation.
  verify_catalog_budget(host_document((self.base/self.config["catalogTemplate"]).read_bytes()),self.config["hostPolicy"])
  self.bindGatewayArtifact()
  gateway_progress(self.report['steps'])
  self.phase('fresh-preflight',self.preflight);self.phase('new-credentials-and-pki',self.credentials)
  # 循环依赖只推迟等待，不用旧UID或降级认证填充；对象始终由其原Helm release创建。
  self.helmApply('metadata');self.helmApply('neonvm');self.bootstrapGateway()
  self.helmApply('pageserver','pageserver-pending-dependencies',False)
  ps=self.values['core']['storageController']['externalManagedPageserver'];ps['serviceUID']=self.kube('-n',self.ns['workload'],'get','service',ps['serviceName'])['metadata']['uid'];self.helmApply('core','core-pending-adapter',False);self.phase('bind-new-storage-identities',self.wireStorage);self.values['adapter']=json.loads((self.state/'adapter-bound-values.private.json').read_text());self.helmApply('adapter')
  for id in ('core','pageserver','gateway','metadata','neonvm'):self.phase('rollout-'+id,lambda id=id:self.rollout(id))
  self.phase('discover-and-bind-new-hosts',self.hosts);hosts=json.loads((self.state/'hosts.private.json').read_text());self.values.update(hosts);self.phase('private-owner-socket-directories',self.prepareSockets);self.helmApply('runtime-access');self.helmApply('autoscaler','autoscaler-agent-warmup');self.phase('agent-warmup-ready',lambda:self.rollout('autoscaler'));self.phase('freeze-first-host-cas',self.activateHosts);self.values['autoscaler']=json.loads((self.state/'host-activation-values.private.json').read_text());self.helmApply('autoscaler','autoscaler-host-activation');self.phase('confirm-original-host-cas',self.verifyHosts);self.phase('bind-new-runtime-catalog',self.catalog)
  if 'functions' in self.config:self.phase('functions-runtime-trust',lambda:install_functions(self))
  control=self.values['control'];ready_control_policy(control,self.config);self.helmApply('control');self.phase('control-runtime-ready',lambda:self.rollout('control'))
  if control.get('branchRelayCertificates'):self.phase('branch-relay-issuer-ready',lambda:verify_branch_issuer(self))
  if self.config.get('sqlService',{}).get('type')=='NodePort':
   self.checkContract()
   try:self.verifySQLPublication()
   except Exception:
    self.report.update(status='incomplete',sqlPublication='mismatch-or-unavailable');self.save();raise
   self.report['sqlPublication']='verified-configuration'
  self.report.update(status='installed',oldRuntimeLeaseOrServiceIdentityReused=False,existingPhysicalNodeUIDsObserved=True,businessE2E='NOT_RUN');self.save();print(json.dumps({'status':'installed','receipt':str(self.receipt),'businessE2E':'NOT_RUN'}))

def main():
 parser=argparse.ArgumentParser();parser.add_argument('action',choices=['install','inspect','reconcile-helm','bind-branch','authorize-node-stop']);parser.add_argument('--site',required=True);parser.add_argument('--state',required=True);parser.add_argument('--retry-phase');parser.add_argument('--release-id');parser.add_argument('--recovery-id');parser.add_argument('--branch-fixture');parser.add_argument('--node-stop-reference');args=parser.parse_args()
 if bool(args.branch_fixture)!=(args.action=='bind-branch'):parser.error('bind-branch requires --branch-fixture')
 if bool(args.node_stop_reference)!=(args.action=='authorize-node-stop'):parser.error('authorize-node-stop requires --node-stop-reference')
 site=Site(args)
 if args.action=='install':site.install()
 elif args.action=='reconcile-helm':site.reconcileRelease(args.release_id,args.recovery_id)
 elif args.action=='bind-branch':
  if site.report['status']!='installed' or 'branchServices' not in site.config:raise RuntimeError('Original site has no installed branch service contract')
  print(json.dumps(bind_branch(site,json.loads(safe_path(args.branch_fixture).read_text())),ensure_ascii=False))
 elif args.action=='authorize-node-stop':
  if site.report['status']!='installed':raise RuntimeError('Original site installation must be complete')
  reference=json.loads(safe_path(args.node_stop_reference).read_text())
  print(json.dumps(authorize_node_stop(site,reference),ensure_ascii=False))
 else:print(json.dumps({'status':site.report['status'],'steps':site.report['steps'],'receipt':str(site.receipt)},ensure_ascii=False))
if __name__=='__main__':main()
