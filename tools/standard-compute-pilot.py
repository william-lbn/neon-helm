#!/usr/bin/env python3
"""Read an installed site's current resources and render one private first-birth Job."""
import argparse
import base64
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import time

from standard_compute_candidate import trial_catalog
from standard_compute_profiles import identity
from standard_release_profile import document, encode, require


def digest(data):
    return sha256(data).hexdigest()


def one(rows, message):
    require(len(rows)==1,message)
    return rows[0]


def fixed_vm_schema(crd):
    """Read the API server's ability to preserve the fixed-CPU birth contract."""
    require(crd.get('metadata',{}).get('name')=='virtualmachines.vm.neon.tech' and
            not crd['metadata'].get('deletionTimestamp') and
            any(c.get('type')=='Established' and c.get('status')=='True' for c in crd.get('status',{}).get('conditions',[])),
            'An established VirtualMachine CRD is required')
    version=one([v for v in crd.get('spec',{}).get('versions',[]) if v.get('name')=='v1' and v.get('served') and v.get('storage')],
                'The fixed CPU VM API must serve and store v1')
    root=version.get('schema',{}).get('openAPIV3Schema',{}).get('properties',{}).get('spec',{}).get('properties',{})
    bootstrap=root.get('dsgaBootstrap',{})
    field=bootstrap.get('properties',{}).get('runtimeContractVersion',{})
    require(field.get('type')=='integer' and field.get('minimum',1)<=1<=field.get('maximum',1),
            'The live VM API would drop or reject runtimeContractVersion=1')
    frozen='has(self.runtimeContractVersion)==has(oldSelf.runtimeContractVersion)&&(!has(self.runtimeContractVersion)||self.runtimeContractVersion==oldSelf.runtimeContractVersion)'
    require(any(''.join(v.get('rule','').split())==frozen for v in bootstrap.get('x-kubernetes-validations',[])),
            'The live VM API must retain the original fixed CPU contract across updates')


def snapshot(config,install,kube,helm,*,ordinary=False):
    require(install['status']=='installed' and install['site']==config['name'],'Original installation receipt required')
    ns=config['namespaces']['workload']
    release=config['releases']['control']['release']
    cluster=kube('get','namespace','kube-system')['metadata']['uid']
    target=kube('get','namespace',ns)['metadata']['uid']
    require(cluster==install['clusterUID'] and any(v['kind']=='Namespace' and v['name']==ns and v['uid']==target for v in install['createdResources']),
            'Installed cluster or workload namespace changed')
    history=helm('history',release,'-n',ns,'-o','json')[-1]
    require(history['status']=='deployed','Existing control release is not deployed')
    dep=kube('-n',ns,'get','deployments','-l','app.kubernetes.io/instance='+release)['items']
    roles={};containers={}
    for role in ('api','worker'):
        d=one([o for o in dep if o['spec']['template']['metadata']['labels'].get('app.kubernetes.io/component')==role], 'Expected one existing '+role)
        c=one([c for c in d['spec']['template']['spec']['containers'] if c['name']==role],'Expected original container')
        require(not d['metadata'].get('deletionTimestamp') and d['metadata']['generation']==d['status']['observedGeneration'] and
                0<d['spec']['replicas']==d['status']['updatedReplicas']==d['status']['availableReplicas'],'Existing deployment is changing')
        roles[role]={'uid':d['metadata']['uid'],'name':d['metadata']['name']};containers[role]=c
        if role=='api':
            api_spec=d['spec']['template']['spec'];account=api_spec['serviceAccountName']
    image=containers['api']['image'];require(image==containers['worker']['image'] and '@sha256:' in image,'API and Worker need one immutable compatible carrier')
    env={v['name']:v for v in containers['api']['env']}
    ref=env['NEON_DSGA_RUNTIME_CATALOG']['valueFrom']['secretKeyRef'];require(ref['key']=='catalog.json','Unexpected public Catalog key')
    sec=kube('-n',ns,'get','secret',ref['name']);raw=base64.b64decode(sec['data']['catalog.json'],validate=True)
    base=json.loads(raw)
    source=env['NEON_V2_DATABASE_URL']['valueFrom']['secretKeyRef'];require(source['key']=='database-url','Original metadata credential differs')
    signed=Path(env['NEON_V2_IDEMPOTENCY_KEY_FILE']['value'])
    mount=one([m for m in containers['api']['volumeMounts'] if m['mountPath']==str(signed.parent) and m.get('readOnly') and not m.get('subPath')], 'Original HMAC file mount required')
    secret=one([v['secret'] for v in api_spec['volumes'] if v['name']==mount['name'] and 'secret' in v], 'Original HMAC Secret volume required')
    require(secret['secretName']==source['name'] and (any(i['key']=='idempotency-key' and i['path']==signed.name for i in secret['items']) if 'items' in secret else signed.name=='idempotency-key'), 'DB and HMAC must use the original API credential sources')
    current={'clusterUID':cluster,'namespaceUID':target,'namespace':ns,'release':release,'revision':int(history['revision']),'image':image,
             'api':roles['api'],'worker':roles['worker'],'publicCatalog':{'name':ref['name'],'uid':sec['metadata']['uid'],'sha256':digest(raw)},
             'serviceAccount':account,'apiSecret':source['name'],'createEnabled':all(env.get(k,{}).get('value')=='true' for k in ('NEON_V2_CREATE_ENABLED','NEON_DSGA_CREATE_ENABLED'))}
    nrows={}
    for row in base['releases']:
        if identity(row)[1]!='standard':continue
        for node in row['creation']['vm']['placement']['allowed_node_names']:
            if node in nrows:continue
            n=kube('get','node',node);m=n['metadata'];host=json.loads(m.get('annotations',{}).get('internal.autoscaling.neon.tech/dsga-host-ledger-v1','{}'))
            bind=host.get('binding',{});profile=host.get('profile') or {}
            lease_name='neon-dsga-host-'+node
            lease=kube('-n',ns,'get','lease',lease_name);lm=lease['metadata']
            placed=(bind.get('node_uid')==m['uid'] and bind.get('lease_uid')==lm['uid'] and bind.get('node_name')==node and bind.get('lease_name')==lease_name and
                    any(o.get('uid')==m['uid'] and o.get('kind')=='Node' for o in lm.get('ownerReferences',[])))
            ready=not n['spec'].get('unschedulable') and not m.get('deletionTimestamp') and any(c['type']=='Ready' and c['status']=='True' for c in n['status']['conditions'])
            nrows[node]={'uid':m['uid'],'leaseUID':lm['uid'],'hostProtocol':host.get('protocol_version'),'cpuAccounting':profile.get('cpu_accounting_version',0),
                         'systemCPUMillicores':str(profile.get('system_cpu_millicores','0')),'originalPlacementDomain':placed,'ready':ready,
                         'fixedCPUReady':bool(placed and ready and host.get('protocol_version')==11 and profile.get('cpu_accounting_version')==1 and int(profile.get('system_cpu_millicores',0))>0)}
            if ordinary:
                hp=host.get('protocol_version')
                cpu=profile.get('cpu_accounting_version')
                memory=profile.get('host_memory_accounting_version',0)
                reserve=profile.get('system_cpu_millicores')
                original=(placed and bind.get('namespace')==ns and lm.get('namespace')==ns and lm.get('name')==lease_name
                          and not lm.get('deletionTimestamp') and m.get('name')==node)
                supported=(type(hp) is int and type(cpu) is int and cpu==1 and type(memory) is int
                           and (hp,memory) in ((11,0),(12,1)) and re.fullmatch('[1-9][0-9]*',str(reserve))
                           and int(reserve)<1<<63)
                nrows[node].update(scheduler=profile.get('scheduler_name'),
                                   ordinaryCPUReady=bool(original and ready and supported))
    if ordinary:
        # Bind the two running deployments and reject ambiguous or rolling sources.
        for role in ('api','worker'):
            d=one([d for d in dep if d['metadata']['uid']==roles[role]['uid']], 'Original deployment UID differs')
            status=d['status']
            desired=d['spec']['replicas']
            require(d['metadata']['labels']['app.kubernetes.io/instance']==release and
                    status['replicas']==status['readyReplicas']==desired and not status.get('unavailableReplicas') and
                    len({c['name'] for c in containers[role]['env']})==len(containers[role]['env']),
                    'Ambiguous or changing control deployment')
        require(not sec['metadata'].get('deletionTimestamp') and not ref.get('optional')
                and sec['metadata']['namespace']==ns and sec['metadata']['name']==ref['name'],
                'Original public catalog is not available')
    current['nodes']=nrows
    return current,(raw if ordinary else base)


def values(current,base,request):
    require(request.get('apiVersion')=='neon-shared-compute-pilot/v1' and current['createEnabled'],'Pilot or original creation gate unavailable')
    for k in ('clusterUID','namespaceUID','revision','image','publicCatalog'):
        require(request['site'][k]==current[k],'Approved original site differs at '+k)
    original_inputs=request['credentialSecret']
    require(set(original_inputs)=={'name','uid'} and original_inputs['name']!=current['apiSecret'],'Use a dedicated credential Secret')
    require(re.fullmatch(r'pilot-[0-9a-f]{32}',request['requestKey']) and time.time()<request['expiresUnix']<=time.time()+86400,
            'Fresh, bounded trial window and stable request key required')
    source=request['candidate'];nodes=request['nodes']
    require(isinstance(nodes,dict) and nodes and all(n in current['nodes'] and current['nodes'][n]['fixedCPUReady'] and
            current['nodes'][n]['uid']==bind['uid'] and current['nodes'][n]['leaseUID']==bind['leaseUID'] for n,bind in nodes.items()),
            'Original selected nodes lack a verified v11 CPU placement domain')
    result=trial_catalog(base,[source]);trial=result['releases'][-1];vm=trial['creation']['vm']
    require(set(nodes)<=set(vm['placement']['allowed_node_names']),'Selected node is outside the original material')
    ordered=sorted(nodes);vm['placement']['allowed_node_names']=ordered
    sup=vm['generic_guest']['supply'];allowed={l['name']:l for l in sup['host_leases']}
    sup['host_leases']=[allowed['neon-dsga-host-'+n] for n in ordered]
    candidate=encode(result);scope='POST:/organizations/'+request['organization']+'/projects'
    project='prj_'+digest(('\0'.join((request['actor'],scope,request['requestKey']))).encode())[:16]
    require(request['project']==project,'Trial organization, named actor and request key must identify one approved project')
    contract={k:current[k] for k in ('release','namespace','api','worker','image','publicCatalog')}
    contract.update({k:request[k] for k in ('actor','ownerKeyID','organization','project','projectName','requestKey','expiresUnix')},
                    apiVersion='neon-compute-pilot/v1',candidateSHA256=digest(candidate),flavor=source['id'],postgresVersion=source['postgresVersion'],
                    region=trial['region'],bounds=trial['bounds'],nodes=ordered)
    return {'contract':contract,'candidateJSON':candidate.decode(),'image':request['pilotImage'],'apiSecret':current['apiSecret'],
            'serviceAccount':current['serviceAccount'],'credentialsSecret':original_inputs['name']}


def confirm_carriers(current,request,material,package):
    lock,_=document(package/'standard-source-lock.json')
    release=lock['dualFlavorRelease']
    tree=release['source'].get('controlPlaneTree')
    same_tree=isinstance(tree,str) and re.fullmatch('[a-f0-9]{40}',tree) and tree==material.get('source_tree')
    require(lock['controlPlaneCommit']==release['source']['controlPlaneCommit'] and
            current['image'].split('@')[-1]==release['workloadImages']['apiWorker'].split('@')[-1] and
            (lock['controlPlaneCommit'] in (material['source_commit'],material['source_parent']) or same_tree),
            'Running API and Worker must use the control source qualified for this command')
    path='/opt/neon-control/control-compute-pilot'
    require(material['status']=='PUBLISHED_VERIFIED' and material['image']==request['pilotImage'] and
            material['entrypoint']==[path] and material['cmd']==[] and set(material['elf'])=={path} and
            re.fullmatch('[a-f0-9]{64}',material['elf'][path]) and material['verified_descriptors']>=3,
            'Original published single-command pilot material required')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=('inspect','prepare','inspect-ordinary','prepare-ordinary','verify-ordinary'))
    for field in ('site','receipt','out'):p.add_argument('--'+field,type=Path,required=True)
    p.add_argument('--request-sha256',help='Independently reviewed private VM5 request')
    p.add_argument('--request',type=Path);p.add_argument('--material',type=Path);p.add_argument('--package',type=Path);args=p.parse_args()
    os.umask(0o077);config,_=document(args.site);install,_=document(args.receipt)
    require(install['inputSHA256']==digest(args.site.read_bytes()),'Original site config differs')
    env=dict(os.environ,KUBECONFIG=config['kubeconfig'])
    def run(bin,*cmd):return subprocess.check_output([bin,*cmd],env=env,timeout=45)
    kube=lambda *cmd:json.loads(run('kubectl','--request-timeout=15s',*cmd,'-o','json'))
    helm=lambda *cmd:json.loads(run(os.environ.get('HELM_BIN','helm'),*cmd))
    ordinary=args.action.endswith('-ordinary')
    require(ordinary or args.request_sha256 is None,'An ordinary pin cannot authorize a fixed trial')
    state,base=snapshot(config,install,kube,helm,ordinary=ordinary)
    artifact=state
    if args.action in ('prepare','prepare-ordinary','verify-ordinary'):
        require(args.request is not None and args.material is not None and args.package is not None,
                'Private request, release and pilot material required')
        if ordinary:
            from standard_compute_ordinary import values as private_values, verify_carrier
            from standard_release_profile import pinned
            require(pinned(args.request_sha256),'Independent private request digest required')
            request,_=document(args.request,args.request_sha256)
            require(pinned(request.get('sourceLockSHA256')) and pinned(request.get('pilotMaterialSHA256')),
                    'Private request lacks original release pins')
            lock,_=document(args.package/'standard-source-lock.json',request['sourceLockSHA256'])
        else:
            fixed_vm_schema(kube('get','customresourcedefinition','virtualmachines.vm.neon.tech'))
            request,_=document(args.request)
        material,_=document(args.material,request['pilotMaterialSHA256'])
        confirm_carriers(state,request,material,args.package)
        if ordinary:
            verify_carrier(lock,request,material)
            artifact=private_values(state,base,request,time.time())
        else:
            artifact=values(state,base,request)
        # Only the UID, immutability bit, and key names are read for trial credentials.
        name=artifact['credentialsSecret']
        source=run('kubectl','-n',state['namespace'],'get','secret',name,'-o','go-template={{.metadata.uid}} {{.immutable}} {{range $k, $v := .data}}{{$k}} {{end}}').decode().split()
        require(len(source)==4 and source[:2]==[request['credentialSecret']['uid'],'true'] and set(source[2:])=={'owner-token','database-password'},
                'A distinct immutable trial credential Secret with both original fields is required')
    if args.action=='verify-ordinary':
        require(document(args.out)[1]==encode(artifact),'Existing ordinary trial values differ from the fresh projection')
    else:
        with args.out.open('xb') as fd:fd.write(encode(artifact))
    if ordinary:
        print(json.dumps({'status':args.action,'revision':state['revision'],'valuesSHA256':digest(encode(artifact)),
              'ordinaryCPUReady':sum(v['ordinaryCPUReady'] for v in state['nodes'].values()),
              'clusterMutations':0,'orders':0,'qualified':False}))
        return
    print(json.dumps({'status':args.action,'revision':state['revision'],'publicRows':len(base['releases']),
          'fixedCPUNodes':sum(v['fixedCPUReady'] for v in state['nodes'].values()),'clusterMutations':0}))

if __name__=='__main__':main()
