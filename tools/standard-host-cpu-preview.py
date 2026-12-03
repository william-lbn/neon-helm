#!/usr/bin/env python3
"""Preview only one existing original Host CPU-accounting migration via Helm."""
import argparse
import copy
import decimal
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import time

import yaml
from standard_release_profile import document, encode, require


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def cpu(value):
    match=re.fullmatch(r'([+]?(?:[0-9]+(?:[.][0-9]*)?|[.][0-9]+)(?:[eE][+-]?[0-9]+)?)([mun]?)',str(value))
    require(match is not None,'Unrecognized CPU quantity')
    qty=decimal.Decimal(match[1])*{'':1000,'m':1,'u':decimal.Decimal('.001'),'n':decimal.Decimal('.000001')}[match[2]]
    require(0<=qty<=2**63-1 and qty==int(qty),'CPU must be exact millicores')
    return int(qty)


def request_cpu(pod):
    spec=pod['spec']
    require(spec['containers'] and not spec.get('ephemeralContainers') and not spec.get('resources'), 'Unqualified Pod resource sources')
    def container(c):return cpu(c.get('resources',{}).get('requests',{}).get('cpu','0'))
    total=sum(container(c) for c in spec['containers']);sidecars=peak=0
    for c in spec.get('initContainers',[]):
        value=container(c)
        if c.get('restartPolicy')=='Always':
            sidecars+=value;total+=value;value=sidecars
        else:value+=sidecars
        peak=max(peak,value)
    return max(total,peak)+cpu(spec.get('overhead',{}).get('cpu','0'))


def objects(raw):
    result={}
    for o in yaml.safe_load_all(raw):
        if o is None:continue
        m=o['metadata'];key=(o['kind'],m.get('namespace','default'),m['name'])
        require(key not in result,'Duplicate rendered identity');result[key]=o
    return result


FLOOR_MODE = 'original-ordinary-placement-snapshot-v1'


def original_memory_budget(old, node, model, protocol):
    name=node['metadata']['name'];uid=node['metadata']['uid'];prefix=Path(__file__).resolve().parent
    spec=importlib.util.spec_from_file_location('original_site',prefix/'standard-site.py');site=importlib.util.module_from_spec(spec);spec.loader.exec_module(site)
    require(model['protocol_version']==protocol and isinstance(model['placements'],list) and model['binding']==old['binding'] and
        old['binding']['node_name']==name and old['binding']['node_uid']==uid and model['profile']==old['profile'] and
        model['outside_bytes']==old['system_bytes'] and not old.get('cpu_accounting_upgrade_mode') and
        not old.get('memory_accounting_upgrade_mode') and 'cpu_accounting_version' not in old['profile'] and
        'system_cpu_millicores' not in old['profile'] and 'host_memory_accounting_version' not in old['profile'],
        'Expected an intact original memory-only v'+str(protocol)+' domain')
    baseline=site.host_bootstrap_row(node,old['binding'],old['profile'],old['system_bytes'])
    require(old['kubernetes_budget']==baseline['kubernetes_budget'],'Original Kubernetes memory policy drifted')
    return site


def project_floor(old,node,model):
    original_memory_budget(old,node,model,5)
    require(not old.get('placement_floor_upgrade_mode') and not model.get('holds') and
            all(not any(row.get(key) for key in ('managed','vm_uid','vm_name','incarnation','settled','barrier','pod_memory_limit_bytes','cpu_accounting_version','committed_cpu_millicores')) for row in model['placements']),
            'Original v5 Host contains nonordinary resources or a floor transition')
    return dict(old,placement_floor_upgrade_mode=FLOOR_MODE)


def project(old,node,model,reserve):
    site=original_memory_budget(old,node,model,10)
    require(type(reserve) is int and 0<reserve<cpu(node['status']['allocatable']['cpu']),'Explicit in-allocatable system CPU reserve required')
    profile=dict(old['profile'],cpu_accounting_version=1,system_cpu_millicores=str(reserve))
    new=copy.deepcopy(old);new['profile']=profile
    new.pop('placement_floor_upgrade_mode',None)
    new['kubernetes_budget']=site.host_bootstrap_row(node,old['binding'],profile,old['system_bytes'])['kubernetes_budget']
    new['cpu_accounting_upgrade_mode']='original-placement-snapshot-v1'
    return new


def verify_delta(before,after,role_namespace,oldrow,newrow,scheduler_image=None):
    cm=('ConfigMap',role_namespace,'scheduler-plugin-config');dep=('Deployment',role_namespace,'autoscale-scheduler')
    expect=copy.deepcopy(before)
    source=expect[cm]['data'];newsource=after[cm]['data'];key='autoscale-enforcer-config.json'
    config=json.loads(source[key]);rows=config['dsgaHost']['nodes']
    require(rows.count(oldrow)==1,'Original Scheduler config omits or duplicates the target')
    rows[rows.index(oldrow)]=newrow
    require(config==json.loads(newsource[key]),'Scheduler config changed outside one original Node')
    source[key]=newsource[key]
    field='checksum/runtime-config';newhash=after[dep]['spec']['template']['metadata']['annotations'][field]
    require(re.fullmatch('[a-f0-9]{64}',newhash) and newhash!=before[dep]['spec']['template']['metadata']['annotations'][field],'Scheduler reload was not triggered')
    expect[dep]['spec']['template']['metadata']['annotations'][field]=newhash
    if scheduler_image is not None:
        previous,candidate=scheduler_image
        one,=[c for c in expect[dep]['spec']['template']['spec']['containers'] if c['name']=='autoscale-scheduler']
        require(one['image']==previous and previous!=candidate and previous.partition('@')[0]==candidate.partition('@')[0]
                and re.fullmatch(r'[^@]+@sha256:[a-f0-9]{64}',candidate),'Scheduler OCI lineage is not explicit')
        one['image']=candidate
    require(expect==after,'Rendered delta exceeds one Scheduler ConfigMap and its workload checksum or image')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for key in ('site','request','chart','out'):p.add_argument('--'+key,type=Path,required=True)
    p.add_argument('--server-dry-run',action='store_true')
    p.add_argument('--ordinary-floor',action='store_true')
    args=p.parse_args();os.umask(0o077)
    site,raw=document(args.site);req,_=document(args.request)
    require(req['apiVersion']=='neon-original-host-cpu/v1' and req['siteSHA256']==digest(raw) and
        time.time()<req['expiresUnix']<=time.time()+86400 and 0<req['candidateCPUMilli']<=64000 and
        type(req['candidateRunnerBytes']) is int and req['candidateRunnerBytes']>0,'Original site and bounded CPU/memory plan required')
    env=dict(os.environ,KUBECONFIG=site['kubeconfig']);helm=os.environ.get('HELM_BIN','helm')
    def run(*a,timeout=40):
        result=subprocess.run(a,env=env,capture_output=True,timeout=timeout)
        if result.returncode:raise ValueError(str(a[1])+' failed: '+result.stderr.decode(errors='replace')[-450:])
        return result.stdout
    def get(*a):return json.loads(run('kubectl','--request-timeout=15s',*a,'-o','json'))
    entry=site['releases']['autoscaler'];rel=entry['release'];ns=entry['namespace'];role=site['namespaces']['agent']
    require(get('get','ns','kube-system')['metadata']['uid']==req['clusterUID'] and rel==req['release'] and ns==req['releaseNamespace'],'Original cluster and Helm release required')
    history=json.loads(run(helm,'history',rel,'-n',ns,'-o','json'))[-1];rev=str(req['revision'])
    require(str(history['revision'])==rev and history['status']=='deployed','Original Helm release revision changed')
    dep=get('-n',role,'get','deployment','autoscale-scheduler');ds=get('-n',role,'get','daemonset','autoscaler-agent')
    for kind,item in [('scheduler',dep),('agent',ds)]:
        m=item['metadata'];require(m['uid']==req[kind]['uid'] and item['status']['observedGeneration']==m['generation'] and
            m['annotations']['meta.helm.sh/release-name']==rel and m['annotations']['meta.helm.sh/release-namespace']==ns and
            [c['image'] for c in item['spec']['template']['spec']['containers']]==[req[kind]['image']],'Original '+kind+' changed')
    require(dep['status'].get('availableReplicas')==dep['spec']['replicas'] and ds['status']['desiredNumberScheduled']==ds['status']['numberReady'],'Scheduler or Agent not ready')
    name=req['node'];node=get('get','node',name);meta=node['metadata'];raw_model=meta['annotations']['internal.autoscaling.neon.tech/dsga-host-ledger-v1'];model=json.loads(raw_model)
    require(req['nodeUID']==meta['uid'] and not meta.get('deletionTimestamp') and not node['spec'].get('unschedulable') and any(c['type']=='Ready' and c['status']=='True' for c in node['status']['conditions']),'Target Node not ready')
    values=json.loads(run(helm,'get','values',rel,'-n',ns,'--revision',rev,'-o','json'));rows=values['dsga']['scheduler']['nodes']
    selected=[v for v in rows if v['binding']['node_name']==name];require(len(selected)==1,'Expected one original configured Node');old=selected[0]
    new=project_floor(old,node,model) if args.ordinary_floor else project(old,node,model,req['systemCPUMillicores'])
    successor=req['scheduler'].get('nextImage')
    require(bool(successor)==args.ordinary_floor,'The ordinary floor phase requires its verified Scheduler image')
    b=old['binding'];lease=get('-n',b['namespace'],'get','lease',b['lease_name']);lm=lease['metadata'];ls=lease['spec']
    require(lm['uid']==b['lease_uid']==req['leaseUID'] and not lm.get('deletionTimestamp') and
        any(o.get('controller') and o.get('uid')==meta['uid'] and o.get('kind')=='Node' for o in lm.get('ownerReferences',[])) and ls.get('holderIdentity'),'Original Host Owner/Lease required')
    import datetime as dt
    age=time.time()-dt.datetime.fromisoformat(ls['renewTime'].replace('Z','+00:00')).timestamp()
    require(-5<=age<=ls['leaseDurationSeconds']+5,'Original Host Owner lease renewal is stale')
    pods=get('get','pods','-A','--field-selector','spec.nodeName='+name)['items'];byuid={p['metadata']['uid']:p for p in pods}
    charged=memory=0
    # This narrow first-node maintenance path excludes live VM/hold/barrier settlement.
    require(not model.get('holds') and all(not p.get('vm_uid') and not p.get('settled') and not p.get('barrier') for p in model['placements']),'First-node migration requires a domain with no VM, pending hold or settlement')
    for row in model['placements']:
        p=byuid.get(row['pod_uid']);require(p and p['metadata']['name']==row['pod_name'] and p['metadata']['namespace']==row['namespace'] and not p['metadata'].get('deletionTimestamp') and p['spec']['nodeName']==name,'Original ledger Pod changed')
        charged+=request_cpu(p);memory+=max(int(row['memory_bytes'])+int(row['host_overhead_bytes']),int(row.get('pod_memory_limit_bytes',0)))
    alloc=cpu(node['status']['allocatable']['cpu'])
    active=[p for p in pods if p['status'].get('phase') not in ('Succeeded','Failed')]
    require({p['metadata']['uid'] for p in active}=={row['pod_uid'] for row in model['placements']},
            'Authoritative active Pods differ from the old ledger')
    live=sum(request_cpu(p) for p in active)
    require(max(charged+req['systemCPUMillicores'],live)+req['candidateCPUMilli']<=alloc and memory+int(old['system_bytes'])+req['candidateRunnerBytes']<=int(old['kubernetes_budget']['allocatable_bytes']),'Held or live Kubernetes budgets cannot cover the proposed node reserve and candidate')
    args.out.mkdir(mode=0o700,exist_ok=False);chart=str(args.chart.resolve(strict=True));vf=args.out/'original-values.private.json';vf.write_bytes(encode(values))
    version=json.loads(run('kubectl','version','-o','json'))['serverVersion']['gitVersion'].split('+')[0].lstrip('v')
    template=lambda f:objects(run(helm,'template',rel,chart,'-n',ns,'--kube-version',version,'-f',str(f)))
    original=objects(run(helm,'get','manifest',rel,'-n',ns,'--revision',rev));require(template(vf)==original,'Candidate Chart does not reproduce full original inventory')
    rows[rows.index(old)]=new
    images=None
    if args.ordinary_floor:
        require(values['images']['scheduler']==req['scheduler']['image'],'Frozen Scheduler values differ from deployment')
        images=(values['images']['scheduler'],successor)
        values['images']['scheduler']=successor
    vf=args.out/'next-values.private.json';vf.write_bytes(encode(values))
    after=template(vf);verify_delta(original,after,role,old,new,images)
    cm=get('-n',role,'get','cm','scheduler-plugin-config');key='autoscale-enforcer-config.json'
    require(cm['data']==original['ConfigMap',role,'scheduler-plugin-config']['data'] and dep['spec']['template']['metadata']['annotations']['checksum/runtime-config']==original['Deployment',role,'autoscale-scheduler']['spec']['template']['metadata']['annotations']['checksum/runtime-config'],'Live Scheduler differs from original Helm manifest')
    if args.server_dry_run:
        run(helm,'upgrade',rel,chart,'-n',ns,'--dry-run=server','--hide-secret','-f',str(vf),timeout=80)
    trace={'status':'SERVER_DRY_RUN' if args.server_dry_run else 'RENDER_VERIFIED','time':time.time(),'originalRevision':int(rev),'nodeUID':meta['uid'],'leaseUID':lm['uid'],'originalNodeRV':meta['resourceVersion'],'currentLeaseRV':lm['resourceVersion'],'hostLedgerSHA256':digest(raw_model.encode()),'heldPods':len(model['placements']),'heldCPUMilli':charged,'allActivePodRequestMilli':live,'heldPlacementBytes':memory,'old':old,'new':new,'nextValuesSHA256':digest(vf.read_bytes()),'mutatedResources':0,'phase':'ordinary-floor-5-10' if args.ordinary_floor else 'cpu-10-11','schedulerImages':images,'originalManifestSHA256':digest(run(helm,'get','manifest',rel,'-n',ns,'--revision',rev))}
    (args.out/'preview.json').write_bytes(encode(trace));print(json.dumps({k:trace[k] for k in ('status','originalRevision','nodeUID','heldPods','heldCPUMilli','allActivePodRequestMilli','mutatedResources')}))


if __name__=='__main__':main()
