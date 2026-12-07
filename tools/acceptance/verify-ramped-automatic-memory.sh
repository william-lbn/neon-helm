set -eu
toolDir="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
export PYTHONPATH="$toolDir:$toolDir/..${PYTHONPATH:+:$PYTHONPATH}"
export KUBECONFIG=${KUBECONFIG:?Explicit kubeconfig required}
export NEON_E2E_PG=${1:?Major required} NEON_E2E_CASE=${2:?Case required}
python3 -B - <<'PY'
import base64,concurrent.futures,datetime,decimal,http.cookiejar,json,math,os,pathlib,re,subprocess,time,urllib.error,urllib.parse,urllib.request,uuid,yaml
from hashlib import sha256
from memory_wal import WalProofError, bind_wal
from memory_wal_receipt import kube as bounded_kube, raw, verify_committed_receipt, write_receipt
from memory_app_probe import ContinuousSQLProbe
from memory_cycle import check_journal_identity, next_settled_resize, policy_generation, read_journal, wal_position
from standard_contract import verify_images
from standard_console import console_client
from standard_business_flavor import catalog_release, check_guest_images, release_sha256
os.umask(0o077);pg=int(os.environ['NEON_E2E_PG']);caseID=os.environ['NEON_E2E_CASE'];attempt=os.environ.get('NEON_MEMORY_ATTEMPT','003')
if pg not in (17,18) or not all(re.fullmatch('[0-9]{3}',s) for s in (caseID,attempt)):raise RuntimeError('Invalid acceptance case')
root=pathlib.Path(os.environ['NEON_SITE_ROOT']);case=root/('business-pg'+str(pg)+'-'+caseID);out=case/('automatic-memory-'+attempt)
if out.exists():raise SystemExit('Original load exists; inspect its running state, never replay unknown requests')
business=json.loads((case/'receipt.json').read_text());sqlProof=json.loads((case/'sql-001/receipt.json').read_text())
creation=json.loads((case/'creation-intent.private.json').read_text())['request']
active=json.loads((case/'active-compute.json').read_text()) if (case/'active-compute.json').exists() else {'endpointID':sqlProof['endpointID']}
sqlProof=dict(sqlProof,endpointID=active['endpointID'])
if business.get('operationStatus')!='succeeded' or sqlProof.get('sql')!='PASS':raise RuntimeError('Public creation and verified SQL must pass first')
entries={e['id']:e for e in json.loads((root/'site.json').read_text())['releases']};entry=entries['control'];ns=entry['namespace']
def run(*args):return subprocess.check_output(args,text=True,timeout=40)
def kube(*args):return json.loads(run('kubectl',*args,'-o','json'))
def quantity(value):
 match=re.fullmatch(r'([0-9.]+)(Ki|Mi|Gi|Ti|K|M|G|T)?',str(value));factors={'Ki':1<<10,'Mi':1<<20,'Gi':1<<30,'Ti':1<<40,'K':10**3,'M':10**6,'G':10**9,'T':10**12,None:1}
 if not match:raise RuntimeError('Unsupported exact memory quantity')
 return int(decimal.Decimal(match[1])*factors[match[2]])
cv=json.loads(run('helm','get','values',entry['release'],'-n',ns,'--all','-o','json'))
if cv['api']['pgTLSMode']!='verify-full':raise RuntimeError('Verified Proxy TLS required')
if creation['postgres_version']!=pg:raise RuntimeError('Original acceptance major differs')
if 'runtimeReleaseSHA256' in business:
 release=json.loads((case/'selected-runtime.private.json').read_bytes())
 if release_sha256(release)!=business['runtimeReleaseSHA256']:raise RuntimeError('Original selected release digest differs')
 release=catalog_release({'releases':[release]},creation)
else:
 catalogSecret=kube('-n',ns,'get','secret',cv['dsga']['runtimeCatalogSecret'])
 catalog=json.loads(base64.b64decode(catalogSecret['data']['catalog.json'],validate=True))
 release=catalog_release(catalog,creation)
supply=release['creation']['vm']['generic_guest']['supply'];policy=supply['automatic'];low,high=map(lambda t:int(t['vm_memory_bytes']),(supply['targets'][0],supply['targets'][-1]));normalMax=int(supply['targets'][0]['normal_memory_max_bytes'])
vms=kube('-n',ns,'get','virtualmachines.vm.neon.tech','-l','neon-control/endpoint-id='+active['endpointID'])['items']
if len(vms)!=1:raise RuntimeError('Unique active endpoint VM required')
vm=vms[0];vmName=vm['metadata']['name'];vmUID=vm['metadata']['uid'];podName=vm['status']['podName'];pod=kube('-n',ns,'get','pod',podName);podUID=pod['metadata']['uid'];restart=vm['status'].get('restartCount',0)
if active.get('vmUID',vmUID)!=vmUID:raise RuntimeError('Active replacement identity changed')
check_guest_images(vm,release)
if quantity(vm['status']['memorySize'])!=low:raise RuntimeError('Wait for original minimum capacity before starting new load')
targets={int(target['vmMemoryBytes']):int(target['buffers']) for target in policy['targets']}
if list(targets)!=[low,high] or normalMax>=int(supply['targets'][-1]['normal_memory_max_bytes']):
 raise RuntimeError('This acceptance requires a qualified two-target policy with distinct normal limits')
normalLimits={int(target['vm_memory_bytes']):int(target['normal_memory_max_bytes']) for target in supply['targets']}
baselineJournal=read_journal(vm)
if baselineJournal['active'] is not None or not baselineJournal.get('pg_instance'):
 raise RuntimeError('An idle original journal and established PG identity are required before load')
cursor=int(baselineJournal['sequence'])
birth=next(cm for cm in kube('-n',ns,'get','configmaps')['items'] if cm['metadata']['name'].startswith('dsga-b-') and any(o.get('uid')==vmUID for o in cm['metadata'].get('ownerReferences',[])))
runnerBinding=json.loads(birth['data']['runner.json'])
nativeRef=runnerBinding['state_claim']
threshold=(normalMax*int(policy['growThresholdPermille'])+999)//1000;perBytes=min(8<<20,max(1<<20,threshold//20));workers=8;rows=math.ceil(perBytes/1024);workMB=32
if workers*perBytes>normalMax//2:raise RuntimeError('Bounded SQL load would exceed half the original normal budget')
metadata=entries['metadata'];metadataDocs=[d for d in yaml.safe_load_all(run('helm','get','manifest',metadata['release'],'-n',metadata['namespace'])) if isinstance(d,dict)];metadataDeployment=next(d for d in metadataDocs if d.get('kind')=='Deployment');selector=','.join(k+'='+v for k,v in metadataDeployment['spec']['selector']['matchLabels'].items());clientPod=next(p for p in kube('-n',metadata['namespace'],'get','pods','-l',selector)['items'] if p['status']['phase']=='Running');clientContainer=next(c for c in clientPod['spec']['containers'] if c['name']==metadataDeployment['spec']['template']['spec']['containers'][0]['name'])
siteConfig=json.loads(pathlib.Path(json.loads((root/'site.json').read_text())['siteConfig']).read_text())
verify_images(siteConfig,set(json.loads((case/'harbor-images.json').read_text())['available']+[clientContainer['image']]))
loadSQL="SET statement_timeout='100s'; SET max_parallel_workers_per_gather=0; SET jit=off; SET work_mem='"+str(workMB)+"MB'; WITH ordered AS MATERIALIZED (SELECT repeat(md5(g::text),32) AS payload FROM generate_series(1,"+str(rows)+") g ORDER BY payload) SELECT count(*)::integer, pg_sleep(65) FROM ordered"
out.mkdir(mode=0o700);(out/'load-intent.json').write_text(json.dumps({'sql':loadSQL,'workers':workers,'declaredNormalMaxBytes':normalMax,'growThresholdBytes':threshold,'estimatedPayloadPerClientBytes':perBytes,'changesToPolicyOrVM':False},indent=2)+'\n')
report={'status':'starting','postgresVersion':pg,'vmUID':vmUID,'podUID':podUID,'node':vm['status']['node'],'runnerBirthUID':birth['metadata']['uid'],'runnerStateUID':nativeRef['uid'],'pgInstance':baselineJournal['pg_instance'],'baselineJournalSequence':cursor,'minMemoryBytes':low,'maxMemoryBytes':high,'sqlWorkers':workers,'loadTransport':'standard-psql-proxy-verify-full','clientImage':clientContainer['image'],'policyChanged':False,'vmPatchedByTest':False,'businessE2E':'NOT_COMPLETE','guestPhysicalConfirmation':'PENDING_ROOT_WATCH','phases':{},'loadWaves':{}}
def save():
 temp=out/'receipt.tmp'
 temp.write_text(json.dumps(report,indent=2)+'\n')
 temp.replace(out/'receipt.json')
report.update(flavorID=release['creation'].get('flavor_id',''),runtimeReleaseSHA256=release_sha256(release))
save();credentials=kube('-n',ns,'get','secret',cv['api']['existingSecret']);password=base64.b64decode(credentials['data']['admin-password']).decode().strip()
base,jar,client=console_client(json.loads((root/'site.json').read_text())['deploymentReceipt'],cv,entry,kube)
with client.open(urllib.request.Request(base+'/auth/login',data=json.dumps({'username':'admin','password':password}).encode(),headers={'Content-Type':'application/json'}),timeout=30) as response:response.read()
headers={'Content-Type':'application/json','X-CSRF-Token':next(c.value for c in jar if c.name=='neon_v2_csrf')};customerPassword=creation['password'];endpoint='/api/v1/projects/'+business['projectID']+'/endpoints/'+sqlProof['endpointID']
def query(suffix,sql=None,timeout=110):
 payload=None if sql is None else json.dumps({'password':customerPassword,'sql':sql}).encode()
 request=urllib.request.Request(base+endpoint+suffix,data=payload,headers=headers)
 try:
  with client.open(request,timeout=timeout) as response:return response.status,json.load(response)
 except urllib.error.HTTPError as error:
  try:body=json.loads(error.read(8192))
  except ValueError:body={'code':'non_json'}
  return error.code,body
def dataCheck(label):
 for attempt in range(8):
  code,body=query('/query',"SELECT count(*)::integer, sum(id)::bigint, md5(string_agg(payload, ',' ORDER BY id)), pg_current_wal_flush_lsn()::text, pg_postmaster_start_time()::text FROM public.helm_acceptance",45)
  (out/(label+'-attempt'+str(attempt)+'.json')).write_text(json.dumps({'httpStatus':code,'body':body},indent=2)+'\n')
  if code==200:
   row=body['rows'][0]
   if row[:3]!=[sqlProof['rowCount'],sqlProof['sumID'],sqlProof['dataChecksum']]:raise RuntimeError('Committed data changed during automatic resize')
   return {'rowCount':row[0],'sumID':row[1],'dataChecksum':row[2],'walLSN':row[3],'postmasterStartedAt':row[4]}
  if not body.get('retryable'):raise RuntimeError('Data verification read refused; inspect original response')
  time.sleep(2)
 raise RuntimeError('Bounded data verification read did not complete')
report['before']=dataCheck('before')
identityCode,identityBody=query('/query',"SELECT current_database(),current_user,current_setting('block_size')::integer",30)
if identityCode!=200:raise RuntimeError('Current endpoint SQL identity unavailable')
database,role,blockSize=identityBody['rows'][0];publicCA=kube('-n',ns,'get','secret',cv['api']['pgCASecret'])['data']['ca.crt'];selector='ep-'+sqlProof['endpointID'].removeprefix('ep_')
def confirm_load_idle(wave,app_name=None):
 sql="SELECT count(*)::integer FROM pg_stat_activity WHERE usename=current_user AND datname=current_database() AND pid<>pg_backend_pid() AND state='active'"
 if app_name is not None:
  if not re.fullmatch(r'neon-memory-app-[0-9a-f]{32}',app_name):
   raise RuntimeError('Unexpected original SQL probe application name')
  sql+=" AND application_name <> '"+app_name+"'"
 code,body=query('/query',sql,30)
 (out/f'prior-load-activity-{wave}.json').write_text(json.dumps({'httpStatus':code,'body':body},indent=2)+'\n')
 if code!=200 or body['rows'][0][0]!=0:
  raise RuntimeError('Original SQL load may still be active; do not submit another load')
clientScript='''set -eu
umask 077
cert_path="$1"
read -r public_ca
read -r PGPASSWORD
export PGPASSWORD
printf '%s' "$public_ca" | base64 -d > "$cert_path"
trap 'rm -f -- "$cert_path"' EXIT
export PGHOST="$2" PGPORT="$3" PGUSER="$4" PGDATABASE="$5" PGSSLMODE=verify-full PGSSLROOTCERT="$cert_path" PGCONNECT_TIMEOUT=15 PGOPTIONS="endpoint=$6" PGAPPNAME="$7"
shift 7
psql -X -w -q -A -t --set=ON_ERROR_STOP=1 "$@"
'''
def psql_client(app,path,*args):
 return ['kubectl','-n',metadata['namespace'],'exec','-i',clientPod['metadata']['name'],'-c',
         clientContainer['name'],'--','sh','-ec',clientScript,'--',path,cv['api']['proxyHost'],
         str(cv['api']['proxyPort']),role,database,selector,app,*args]

clientInput=publicCA+'\n'+customerPassword+'\n'
probe=None
probeFinished=False

def load(wave,index):
 time.sleep(index*5)
 try:
  suffix=f'{pg}-{caseID}-{attempt}-{wave}-{index}'
  path='/tmp/neon-memory-pg'+suffix+'.ca.crt';app='neon-memory-e2e-'+suffix
  result=subprocess.run(psql_client(app,path,'-c',loadSQL),input=clientInput,
                        capture_output=True,text=True,timeout=110)
  (out/f'client-{wave}-{index}.private.log').write_text(result.stdout+result.stderr)
  passed=result.returncode==0;saved={'exit':result.returncode,'transport':'standard-psql','queryRows':rows,'completed':passed}
 except Exception as error:saved={'outcome':'unconfirmed','errorType':type(error).__name__};passed=False
 (out/f'load-{wave}-{index}.json').write_text(json.dumps(saved,indent=2)+'\n');return passed

def now():return datetime.datetime.now(datetime.timezone.utc).isoformat()

def observe_native():
 current=kube('-n',ns,'get','virtualmachines.vm.neon.tech',vmName)
 currentPod=kube('-n',ns,'get','pod',podName)
 native=kube('-n',ns,'get','configmap',nativeRef['name'])
 status=current['status']
 if (current['metadata']['uid']!=vmUID or currentPod['metadata']['uid']!=podUID or
     status['podName']!=podName or status['node']!=report['node'] or
     status.get('restartCount',0)!=restart or native['metadata']['uid']!=nativeRef['uid']):
  raise RuntimeError('Original Compute/Runner identity changed')
 nativeState=json.loads(native['data']['runner.json'])
 if nativeState['identity']!=runnerBinding['identity']:
  raise RuntimeError('Original Runner birth and native state differ')
 model=read_journal(current)
 check_journal_identity(baselineJournal,model)
 observation={'at':now(),'vmMemoryBytes':quantity(status['memorySize']),
              'runnerActualBytes':int(nativeState['actual']['actual_bytes']),
              'runnerRequestedBytes':int(nativeState['actual']['requested_bytes']),
              'vmUID':vmUID,'podUID':podUID,'ownerEpoch':model['owner']['epoch']}
 with (out/'native-observations.jsonl').open('a') as file:
  file.write(json.dumps(observation)+'\n')
 return model,observation

def public_policy(timeout=45,scope='settled-phase'):
 started=time.monotonic()
 try:
  code,body=query('/autoscaling',timeout=timeout)
 except TimeoutError:
  code,body=None,{'code':'transport_timeout','retryable':scope=='baseline'}
 observation={'scope':scope,'httpStatus':code,'errorCode':body.get('code') if code!=200 else None,
              'retryable':body.get('retryable') is True,'requestTimeoutSeconds':timeout,
              'latencySeconds':round(time.monotonic()-started,3),'body':body}
 with (out/'public-policy-observations.jsonl').open('a') as file:
  file.write(json.dumps(observation)+'\n')
 if code in (503,None) and observation['retryable']:return None
 if code!=200:raise RuntimeError('Public policy read failed')
 return body

def await_baseline_policy():
 budget=145
 report['baselinePolicyBudgetSeconds']=budget
 started=time.monotonic()
 try:
  for attempt in range(3):
   remaining=budget-(time.monotonic()-started)
   if remaining<=0:break
   view=public_policy(min(45,remaining),'baseline')
   if view is not None:return view
   if attempt<2:time.sleep(min(4,max(0,budget-(time.monotonic()-started))))
  raise RuntimeError('Original public policy not confirmed within three read-only baseline observations')
 finally:
  report['baselinePolicyElapsedSeconds']=round(time.monotonic()-started,3)
  save()

def at_target(observation,target):
 return all(observation[field]==target for field in ('vmMemoryBytes','runnerActualBytes','runnerRequestedBytes'))

def verify_public_actual(view,target):
 actual=view['actual']
 if (int(actual['vm_memory_bytes'])!=target or
     int(actual['shared_buffer_bytes'])!=targets[target]*blockSize or
     int(actual['work_memory_max_bytes'])!=normalLimits[target] or
     actual['sql_admission_open'] is not True):
  raise RuntimeError('Public resource observation does not match the original settled target')
 return actual

def run_wave(wave,growth,shrink):
 global cursor,lastData,capacity,committedSequence
 confirm_load_idle(wave,probe.application_name)
 model,native=observe_native()
 if model['active'] is not None or not at_target(native,low):
  raise RuntimeError('Original idle low-water state required before submitting load')
 if any(int(record['closed_sequence'])>cursor for record in model['history']):
  raise RuntimeError('An unexpected resize settled before the new SQL load')
 report['status']=f'load-wave-{wave}'
 report['loadWaves'][str(wave)]={'submittedAt':now(),'sqlLoadPassed':None,
                                'sqlProbe':probe.mark(f'before-wave-{wave}')}
 save()
 deadline=time.monotonic()+780
 with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
  futures=[executor.submit(load,wave,index) for index in range(workers)]
  for phase,kind,target in ((growth,'grow',high),(shrink,'shrink',low)):
   while time.monotonic()<deadline:
    if all(f.done() for f in futures):
     passed=all(f.result() for f in futures)
     report['loadWaves'][str(wave)]['sqlLoadPassed']=passed
     save()
     if not passed:raise RuntimeError('An original SQL load did not complete; inspect the saved result')
    model,native=observe_native()
    record=next_settled_resize(model,cursor,kind,target,targets[target],capacity)
    if record and at_target(native,target) and (kind=='grow' or all(f.done() for f in futures)):
     view=public_policy()
     if view is not None:
      if policy_generation(view,pg,low,high)!=report['policyGeneration']:
       raise RuntimeError('Original applied policy generation changed')
      actual=verify_public_actual(view,target)
      nextCapacity=int(actual['capacity_generation'])
      if nextCapacity<=capacity:raise RuntimeError('Original PG capacity generation did not advance')
      data=dataCheck(phase)
      if (data['postmasterStartedAt']!=lastData['postmasterStartedAt'] or
          wal_position(data['walLSN'])<wal_position(lastData['walLSN'])):
       raise RuntimeError('Original PG start or WAL continuity changed')
      key=record['operationKey']['operation_id']
      if any(p['resize']['operationKey']['operation_id']==key for p in report['phases'].values()):
       raise RuntimeError('Original resize operation identity was reused')
      marker=probe.mark(phase)
      if marker['committedSequence']<=committedSequence:
       raise RuntimeError('The same SQL session did not confirm a new commit through this resize phase')
      committedSequence=marker['committedSequence']
      report['phases'][phase]={'resize':record,'native':native,'publicActual':actual,'sql':data,'sqlProbe':marker}
      (out/f'journal-{phase}.private.json').write_text(json.dumps(model,indent=2)+'\n')
      lastData,capacity,cursor=data,nextCapacity,record['closedSequence']
      report['status']=phase
      save()
      print('MEMORY_PHASE',phase,json.dumps(report['phases'][phase]),flush=True)
      break
    time.sleep(5)
   else:
    raise TimeoutError(f'Waiting for {phase} timed out; inspect the original load and resize, do not replay')

def query_rows(sql,timeout_seconds):
 code,body=query('/query',sql,timeout_seconds)
 if code!=200 or body.get('truncated') is True:
  raise RuntimeError('Independent SQL probe read refused or truncated')
 return body['rows']

def original_writer_sql():
 settings=('project_id','branch_id','endpoint_id','tenant_id','timeline_id','safekeepers')
 fields=', '.join(f"current_setting('neon.{name}')" for name in settings)
 sql=f"SELECT {fields}, current_setting('fsync'), current_setting('synchronous_standby_names'), current_setting('synchronous_commit'), pg_is_in_recovery()"
 rows=query_rows(sql,35)
 names=settings+('fsync','synchronous_standby_names','synchronous_commit','in_recovery')
 if len(rows)!=1 or len(rows[0])!=len(names):
  raise RuntimeError('Original Writer WAL routing was not observed through SQL')
 return dict(zip(names,rows[0]))

try:
 initialPolicy=await_baseline_policy()
 report['policyGeneration']=policy_generation(initialPolicy,pg,low,high)
 baselineActual=verify_public_actual(initialPolicy,low)
 capacity=int(baselineActual['capacity_generation'])
 if capacity<=0:raise RuntimeError('Missing original PG capacity generation')
 lastData=report['before']
 report['baselinePublicActual']=baselineActual
 confirm_load_idle('before-application-probe')
 endpointCode,endpointRecord=query('',timeout=35)
 if (endpointCode!=200 or endpointRecord['id']!=active['endpointID'] or
     endpointRecord['project_id']!=business['projectID'] or not endpointRecord['branch_id']):
  raise RuntimeError('Original public endpoint branch could not be confirmed')
 writerSQL=original_writer_sql()
 walBinding=bind_wal(bounded_kube,raw,entries['core']['namespace'],vm,writerSQL,
                  project_id=business['projectID'],branch_id=endpointRecord['branch_id'],
                  endpoint_id=active['endpointID'])
 bindingFile=out/'wal-binding.private.json'
 write_receipt(bindingFile,walBinding)
 report['walBindingSHA256']=sha256(bindingFile.read_bytes()).hexdigest()
 report['walEvidence']='WAITING_FOR_CONTINUOUS_SQL_COMPLETION'
 save()
 runID=uuid.uuid4().hex
 app='neon-memory-app-'+runID
 path='/tmp/neon-memory-app-'+runID+'.ca.crt'
 probe=ContinuousSQLProbe(psql_client(app,path),clientInput,out/'application-probe',run_id=runID)
 appBaseline=probe.start()
 committedSequence=appBaseline['committedSequence']
 report['applicationProbe']={'status':'running','runID':runID,
                             'evidence':'application-probe/receipt.json'}
 save()
 run_wave(1,'grow','shrink')
 run_wave(2,'regrow','automatic-return')
 appResult=probe.stop_and_verify(query_rows)
 probeFinished=True
 if appResult['status']!='completed' or appResult['verification']['status']!='PASS':
  raise RuntimeError('The original continuous SQL session could not be independently verified')
 if original_writer_sql()!=writerSQL:
  raise RuntimeError('Original Writer and Timeline changed during the SQL load')
 report['applicationProbe'].update(status='completed',committedSequence=appResult['committedSequence'],
                                   receiptSHA256=sha256((out/'application-probe/receipt.json').read_bytes()).hexdigest())
 report.update(status='completed',automaticVmMemory='PASS',sqlLoadPassed=True,
               nativeGrowthConfirmed=True,nativeShrinkConfirmed=True,nativeRegrowthConfirmed=True,
               nativeAutomaticReturnConfirmed=True,witnessScope='VM_RUNNER_PUBLIC_PG_AND_CONTINUOUS_SQL',
               walEvidence='PENDING_READBACK')
 save()
 try:
  wal=verify_committed_receipt(out)
 except WalProofError as error:
  # 连续 SQL 和伸缩已独立完成。后续用原目录重读 WAL，保留原运行身份。
  report.update(walEvidence='PENDING_READBACK',walReadCode=str(error))
  save()
  raise SystemExit(1) from None
 report.update(walEvidence='PASS',walReadCode=None,walReceipt='wal-proof.json',
               walCommitSequence=wal['commitSequence'])
 save()
 print(json.dumps(report),flush=True)
except Exception as error:
 report.update(status='failed',errorType=type(error).__name__)
 save()
 if probe is not None and not probeFinished:
  probe.abort()
 raise
PY
