#!/usr/bin/env python3
"""全新站点的有界初始化。Helm管理工作负载，原Controller/Owner管理运行身份与预算。"""
import argparse,base64,copy,decimal,fcntl,hashlib,json,os,pathlib,re,secrets,subprocess,time,urllib.parse,urllib.request
import yaml
from standard_pod_protection import active_host_namespaces, check_pod_protection, pod_protection_namespaces
from standard_contract import OperationContract,atomic_json,private_state,lock_state,safe_path,verify_images,preflight_image_references,ready_control_policy
from standard_contract import require_external_sql_host,verify_sql_publication,require_node_port_free,require_sql_node_port_free,sql_certificate_san,validate_sql_service
from standard_console import console_identity,install_console_certificate
from standard_branch_relay import install_branch_trust,bind_branch
from standard_branch_issuer import platform as branch_issuer_platform, verify_ready as verify_branch_issuer
from standard_object_entries import preflight_entries
from standard_object_tls import object_tls_mode,prepare_credentials as prepare_object_credentials
from standard_node_stop_access import authorize as authorize_node_stop
from standard_realtime import validate_site as validate_realtime_site


def digest(data):return hashlib.sha256(data).hexdigest()
def quantity(value):
 match=re.fullmatch(r'([+]?(?:\d+(?:\.\d*)?|\.\d+))([eE][+-]?\d+|[KMGTPE]i|[numkMGTPE])?',str(value))
 if not match:raise ValueError('Invalid positive Kubernetes memory quantity')
 number=decimal.Decimal(match[1]);suffix=match[2] or '';binary={'Ki':10,'Mi':20,'Gi':30,'Ti':40,'Pi':50,'Ei':60};powers={'':0,'n':-9,'u':-6,'m':-3,'k':3,'M':6,'G':9,'T':12,'P':15,'E':18}
 number*=decimal.Decimal(2)**binary[suffix] if suffix in binary else decimal.Decimal(10)**(int(suffix[1:]) if suffix.startswith(('e','E')) and len(suffix)>1 else powers[suffix])
 if number<=0 or number!=int(number) or number>2**63-1:raise ValueError('Memory must be positive integral int64 bytes')
 return int(number)

def host_bootstrap_row(node,binding,profile,system_bytes):
 # 原身份和预算策略是批准边界；本轮 RV 由实际 Scheduler 在启动时获取并 CAS。
 # 不把 Node 心跳或标签产生的版本推进误当成另一台 Host，也不刷新预算边界。
 if node['metadata']['name']!=binding['node_name'] or node['metadata']['uid']!=binding['node_uid']:raise RuntimeError('原 Host 身份变化')
 profile=copy.deepcopy(profile)
 policy={'protocol_version':1,'scope':'kubernetes-node-memory-budget-v1','node_name':binding['node_name'],'node_uid':binding['node_uid'],'capacity_bytes':str(quantity(node['status']['capacity']['memory'])),'allocatable_bytes':str(quantity(node['status']['allocatable']['memory'])),'system_reservation_bytes':system_bytes}
 fields=('id','scheduler_name','vm_overhead_bytes','pod_overhead_bytes')
 if 'cpu_accounting_version' in profile or 'system_cpu_millicores' in profile:
  from standard_compute_candidate import node_millicores
  if profile.get('cpu_accounting_version')!=1 or not re.fullmatch('[1-9][0-9]*',str(profile.get('system_cpu_millicores',''))):raise ValueError('Explicit Host CPU reserve required')
  capacity=node_millicores(node['status']['capacity']['cpu']);allocatable=node_millicores(node['status']['allocatable']['cpu'])
  if not int(profile['system_cpu_millicores'])<allocatable<=capacity:raise ValueError('Original Node cannot cover explicit CPU reserve')
  fields=('cpu_accounting_version','system_cpu_millicores')+fields
  policy.update(protocol_version=2,capacity_cpu_millicores=str(capacity),allocatable_cpu_millicores=str(allocatable))
 policy['profile_sha256']=digest(json.dumps({k:profile[k] for k in fields},separators=(',',':')).encode())
 return {'binding':copy.deepcopy(binding),'profile':profile,'system_bytes':system_bytes,'initialize_mode':'kubernetes-current-snapshot-v1','kubernetes_budget':policy}

class Site:
 def __init__(self,args):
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
  for value,key in [(control['api'],'computeGatewayURL'),(auto['dsga']['agent'],'gatewayURL')]:
   u=urllib.parse.urlsplit(value[key])
   if u.scheme!='https' or u.port is None:raise RuntimeError('Explicit TLS Gateway port required')
   value[key]='https://'+self.entries['gateway']['release']+'.'+ns+'.svc:'+str(u.port)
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
  if 'computeQualification' in self.config:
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
  collect(self.values);catalog=json.loads((self.base/self.config['catalogTemplate']).read_text())
  validate_realtime_site(self,catalog)
  collect(catalog);refs,deferred=preflight_image_references(self.config,self.values,catalog);self.report['nonSiteValueReferencesDeferredToRender']=deferred;self.checkImages(refs)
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
 def credentials(self):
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
  catalog=json.loads((self.base/self.config['catalogTemplate']).read_text());client=catalog['releases'][0]['creation']['storage']['credential_secret_name'];self.secret(client,{'public_key':public,'ca.crt':ca,'observe_token':jwt('scrubber'),'create_token':jwt('pageserverapi')})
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
  chart=(self.base/e['chart']).resolve();render=self.command(self.helm,'template',e['release'],str(chart),'-n',e['namespace'],'--kube-version',self.report['serverVersion'],'-f',str(valuesFile));docs=[d for d in yaml.safe_load_all(render) if isinstance(d,dict)];refs=set()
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
  if old and old['status']!='completed' and self.args.retry_phase==phase:
   resultFile=self.state/('helm/'+(stage or id)+'-result.json')
   if not resultFile.exists() or json.loads(resultFile.read_text())['exitCode']==0:raise RuntimeError('Retry requires a confirmed failed native Helm process')
   releases=json.loads(self.command(self.helm,'list','-A','--all','-o','json'))
   if any(r['name']==e['release'] and r['namespace']==e['namespace'] for r in releases):raise RuntimeError('Original release exists; reconcile its exact history instead of replaying install')
   self.report.setdefault('reconciliations',[]).append({'phase':phase,'previous':copy.deepcopy(old),'proof':'known-failed-helm-exit-and-release-absent','unix':time.time()});del self.report['steps'][phase];self.save()
  def apply():
   for doc in docs:self.claimBootstrapNamespace(doc,e)
   args=[self.helm,'upgrade','--install',e['release'],str(chart),'-n',e['namespace'],'--reset-values','-f',str(valuesFile),'--timeout','8m']
   if wait:args+=['--wait']
   result=subprocess.run(args,capture_output=True,timeout=520);self.private('helm/'+(stage or id)+'-result.json',{'exitCode':result.returncode,'stdoutSHA256':digest(result.stdout),'stderrSHA256':digest(result.stderr)});(self.state/('helm/'+(stage or id)+'.private.log')).write_bytes(result.stdout+result.stderr)
   if result.returncode:raise RuntimeError('Helm application failed; inspect original release history')
  self.phase(phase,apply)
 def trustGateway(self):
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
  for url,port in ((self.values['control']['api']['computeGatewayURL'],8443),(self.values['autoscaler']['dsga']['agent']['gatewayURL'],8444)):
   endpoint=urllib.parse.urlsplit(url)
   if (endpoint.scheme,endpoint.hostname,endpoint.port)!=('https',service_host,port):raise RuntimeError('Gateway Service routes differ from the release')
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
  selected=self.eligibleNodes();auto=self.values['autoscaler'];d=auto['dsga'];policy=self.config['hostPolicy'];profile=policy['profile'];profileHash=digest(json.dumps({k:profile[k] for k in ('id','scheduler_name','vm_overhead_bytes','pod_overhead_bytes')},separators=(',',':')).encode());rows=[];identities={}
  for n in selected:
   m=n['metadata'];name=m['name'];uid=m['uid'];lease=self.create({'apiVersion':'coordination.k8s.io/v1','kind':'Lease','metadata':{'name':'neon-dsga-host-'+name,'namespace':self.ns['workload'],'annotations':{'internal.autoscaling.neon.tech/dsga-host-lease-v1':'1:'+uid+':'+name},'ownerReferences':[{'apiVersion':'v1','kind':'Node','name':name,'uid':uid,'controller':True}]},'spec':{}})
   binding={'node_name':name,'node_uid':uid,'namespace':self.ns['workload'],'lease_name':lease['metadata']['name'],'lease_uid':lease['metadata']['uid']};rows.append(host_bootstrap_row(n,binding,profile,policy['systemBytes']));identities[name]=uid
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
   observed=host_bootstrap_row(n,row['binding'],row['profile'],row['system_bytes'])
   if row.get('initialize_mode')!='kubernetes-current-snapshot-v1' or row['kubernetes_budget']!=observed['kubernetes_budget']:raise RuntimeError('原 Host 预算策略在激活前变化，禁止自动刷新批准边界')
   if m.get('annotations',{}).get('internal.autoscaling.neon.tech/dsga-host-origin-v1') or 'autoscaling.neon.tech/dsga-host-ledger-protection' in m.get('finalizers',[]):raise RuntimeError('原 Host 存在残缺保护状态，不能重新建账')
  d['scheduler']['enabled']=True;self.private('host-activation-values.private.json',auto)
 def verifyHosts(self):
  deadline=time.monotonic()+120;expected=self.values['autoscaler']['dsga']['hostIdentities']
  while time.monotonic()<deadline:
   seen={}
   for n in self.kube('get','nodes')['items']:
    m=n['metadata'];raw=m.get('annotations',{}).get('internal.autoscaling.neon.tech/dsga-host-ledger-v1')
    if m['name'] in expected and m['uid']==expected[m['name']] and raw:seen[m['name']]=json.loads(raw)
   if len(seen)==len(expected):
    profile=self.config['hostPolicy']['profile']
    if profile.get('cpu_accounting_version')==1 and any(model.get('protocol_version')!=11 or model.get('profile')!=profile for model in seen.values()):
     raise RuntimeError('Original Host v11 and its explicit CPU reserve must be established before enabling the Catalog')
    self.private('initial-host-ledgers.private.json',seen);return
   time.sleep(3)
  raise RuntimeError('原 Host 首次建账未确认；保留原身份、预算策略与操作收据，只读核实后接续')
 def wireStorage(self):
  ns=self.ns['workload'];core=self.values['core'];mgmt=core['storageController']['management'];service=self.kube('-n',ns,'get','service',mgmt['serviceName']);adapter=self.values['adapter'];name=adapter['storageManagement']['profile']['credential_secret_name'];secret=self.kube('-n',ns,'get','secret',name);adapter['storageManagement']['profile'].update(service_uid=service['metadata']['uid'],credential_secret_uid=secret['metadata']['uid']);self.private('adapter-bound-values.private.json',adapter)
 def catalog(self):
  catalog=json.loads((self.base/self.config['catalogTemplate']).read_text());ns=self.ns['workload'];nodes=self.values['runtime-access']['allowedNodes'];mgmt=self.values['core']['storageController']['management'];service=self.kube('-n',ns,'get','service',mgmt['serviceName'])
  for release in catalog['releases']:
   c=release['creation'];storage=c['storage'];storage.update(credential_namespace=ns,service_name=mgmt['serviceName'],service_uid=service['metadata']['uid']);secret=self.kube('-n',ns,'get','secret',storage['credential_secret_name']);storage['credential_secret_uid']=secret['metadata']['uid'];c['namespace']=ns;c['vm']['placement']['allowed_node_names']=nodes;supply=c['vm']['generic_guest']['supply'];supply.update(agent_namespace=self.ns['agent'],platform_namespace=self.ns['platform'],node_read_cluster_role=self.values['runtime-access']['nodeReadClusterRole'],host_leases=[{'namespace':ns,'name':name} for name in self.values['runtime-access']['hostLeaseNames']])
  refs=set()
  def collect(v):
   if isinstance(v,dict):
    for x in v.values():collect(x)
   elif isinstance(v,list):
    for x in v:collect(x)
   elif isinstance(v,str) and '@sha256:' in v:refs.add(v)
  collect(catalog);self.checkImages(refs);self.secret(self.values['control']['dsga']['runtimeCatalogSecret'],{'catalog.json':json.dumps(catalog,separators=(',',':'))});self.private('catalog-bound.private.json',catalog)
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
  for doc in yaml.safe_load_all(manifest):
   if isinstance(doc,dict) and doc.get('kind') in ('Deployment','DaemonSet','StatefulSet'):
    ns=doc['metadata'].get('namespace',e['namespace']);self.command('kubectl','-n',ns,'rollout','status',doc['kind'].lower()+'/'+doc['metadata']['name'],'--timeout=300s',timeout=320)
 def reconcileRelease(self,id,attempt):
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
  self.phase('fresh-preflight',self.preflight);self.phase('new-credentials-and-pki',self.credentials)
  # 循环依赖只推迟等待，不用旧UID或降级认证填充；对象始终由其原Helm release创建。
  self.helmApply('metadata');self.helmApply('neonvm');self.helmApply('gateway');self.phase('gateway-public-trust',self.trustGateway)
  if 'gateway-public-trust' in self.report['steps'] and self.report['steps']['gateway-public-trust']['status']=='completed':self.values['gateway']=json.loads((self.state/'gateway-trust-values.private.json').read_text())
  self.helmApply('gateway','gateway-trust');self.helmApply('pageserver','pageserver-pending-dependencies',False)
  ps=self.values['core']['storageController']['externalManagedPageserver'];ps['serviceUID']=self.kube('-n',self.ns['workload'],'get','service',ps['serviceName'])['metadata']['uid'];self.helmApply('core','core-pending-adapter',False);self.phase('bind-new-storage-identities',self.wireStorage);self.values['adapter']=json.loads((self.state/'adapter-bound-values.private.json').read_text());self.helmApply('adapter')
  for id in ('core','pageserver','gateway','metadata','neonvm'):self.phase('rollout-'+id,lambda id=id:self.rollout(id))
  self.phase('discover-and-bind-new-hosts',self.hosts);hosts=json.loads((self.state/'hosts.private.json').read_text());self.values.update(hosts);self.phase('private-owner-socket-directories',self.prepareSockets);self.helmApply('runtime-access');self.helmApply('autoscaler','autoscaler-agent-warmup');self.phase('agent-warmup-ready',lambda:self.rollout('autoscaler'));self.phase('freeze-first-host-cas',self.activateHosts);self.values['autoscaler']=json.loads((self.state/'host-activation-values.private.json').read_text());self.helmApply('autoscaler','autoscaler-host-activation');self.phase('confirm-original-host-cas',self.verifyHosts);self.phase('bind-new-runtime-catalog',self.catalog)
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
