#!/usr/bin/env python3
"""Plan and transact a retained MinIO transport change one original Helm owner at a time."""
import argparse
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid

from standard_contract import atomic_json, lock_state, private_state, safe_path
from standard_storage_material import bind_material, create_material, secure_values
from standard_storage_observation import native_state, object_readbacks, private_bucket, require, verify_native
from standard_storage_transition import STEPS, build_step, digest, indexed, plain, role, select

CHARTS={'core':'charts/neon-core','pageserver':'charts/neon-managed-pageserver','control':'control-plane-chart/neon-control-plane'}


def check_unbound_consumers(workload,release,account,listener=None):
    meta=workload['metadata']
    require(meta.get('annotations',{}).get('meta.helm.sh/release-name')==release,
            'Unexpected control workload owner')
    spec=workload['spec']['template']['spec']
    for container in spec['containers']+spec.get('initContainers',[]):
        # The API chart always emits this preference. Without storage wiring it
        # cannot create a listener. Permit only the exact original literal.
        policy=[]
        for row in container.get('env',[]):
            name=row['name']
            if name=='NEON_S3_LISTENER_ENABLED':
                policy.append(row)
                continue
            require(not name.startswith(('NEON_OBJECT_STORAGE_','NEON_S3_')) and
                    name not in ('NEON_STORAGE_BUFFER_DIR','NEON_STORAGE_LISTENER_TLS_DIR'),
                    'A control workload already uses object storage')
        if policy:
            require(type(listener) is bool and policy==[dict(name='NEON_S3_LISTENER_ENABLED',value=str(listener).lower())],
                    'S3 listener preference differs from the original control release')
    for volume in spec.get('volumes',[]):
        sources=volume.get('projected',{}).get('sources',[])
        require(volume.get('secret',{}).get('secretName')!=account and
                not any(source.get('secret',{}).get('name')==account for source in sources),
                'A control workload already mounts the product account')


def verified_unbound_inventory(transports):
    require(transports and '9000' in transports,'Missing native product listing')
    inventory=transports['9000'].get('inventory')
    require(inventory and inventory.get('currentKeys')==0 and inventory.get('bucketSHA256') and
            all(row.get('inventory')==inventory and row.get('bucketSHA256')==inventory['bucketSHA256']
                for row in transports.values()),'Original product listings disagree')
    return inventory


def observer_transition(record,planned,original,current,expected):
    # Only an operator-pinned pair of tools may reconcile the exact outstanding
    # Pageserver revision. Charts, renderers, material, binaries and inputs
    # remain bound to the original immutable package and approved plan.
    pending=record.get('pending') or {}
    require(pending.get('action')=='advance' and pending.get('owner')=='pageserver'
            and pending.get('step') in ('pages','pages-final') and record.get('phase')=='progress',
            'Expected an outstanding Pageserver change')
    require(planned['toolsSHA256']==record['toolsSHA256']==original and original.keys()==current.keys(),
            'Original operator tools changed')
    changed={k:v for k,v in current.items() if original[k]!=v}
    require(set(changed)=={'standard_storage_observation.py','standard-storage-maintenance.py'}
            and digest(changed)==expected,'Expected an explicitly approved observer update')
    return dict(operation='recover',step=pending['step'],plan=record['planSHA256'],
                previous=original,replacement=current,approval=expected)


def tools_identity(root=None):
    if root is None:root=pathlib.Path(__file__).resolve().parent
    files=[root/name for name in ('standard-storage-maintenance.py','standard_storage_observation.py','standard_storage_material.py',
                                  'standard_storage_transition.py','standard_contract.py','standard_branch_relay.py','standard_console.py')]
    files.extend(pathlib.Path(shutil.which(name) or '/missing/'+name).resolve() for name in ('helm','kubectl','openssl'))
    return {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


def read(path):
    return json.loads(safe_path(path).read_bytes())


def checked_inventory(root,expected):
    inventory=safe_path(root/'SHA256SUMS').read_bytes()
    require(hashlib.sha256(inventory).hexdigest()==expected,'Packaged inventory differs')
    known=set()
    for row in inventory.decode().splitlines():
        checksum,name=row.split('  ',1);relative=pathlib.PurePosixPath(name)
        require(not relative.is_absolute() and '..' not in relative.parts and name not in known,'Invalid packaged inventory')
        known.add(name)
        require(hashlib.sha256(safe_path(root/relative).read_bytes()).hexdigest()==checksum,'Packaged file changed')
    actual={p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file() and p!=root/'SHA256SUMS' and '__pycache__' not in p.parts}
    require(actual==known,'Unexpected package contents')


def render_record(row,raw):
    import yaml
    require(digest(plain(indexed(raw,row['namespace'])))==row['input'],'Live Helm renderer differs from the approved candidate')
    return yaml.safe_dump_all(row['output'],explicit_start=True,sort_keys=False)


class Site:
    def __init__(self,args):
        self.state=private_state(args.state)
        self.file=self.state/'receipt.json';self.target=read(args.target);self.record=read(self.file) if self.file.exists() else {}
        self.namespace=self.target['namespace'];self.root=safe_path(self.target['packageRoot'])
        require(re.fullmatch('[a-z0-9][a-z0-9-]{0,61}[a-z0-9]|[a-z0-9]',self.namespace),'Expected a Kubernetes namespace')
        os.environ['KUBECONFIG']=str(safe_path(self.target['kubeconfig']))
        for r in self.target['releases'].values():
            require(re.fullmatch('[a-z0-9][a-z0-9.-]*',r['name']) and type(r['revision']) is int and r['revision']>0,'Invalid original Helm release')
        require(set(self.target['releases'])==set(CHARTS) and len({v['name'] for v in self.target['releases'].values()})==3,'Three separate original Helm releases required')

    def save(self):
        atomic_json(self.file,self.record)

    def archive_proof(self,proof):
        fingerprint=digest(proof)
        path=self.state/'observations'/(fingerprint+'.json')
        if path.exists():
            require(read(path)==proof,'An earlier observation with the same fingerprint differs')
        else:atomic_json(path,proof)
        return fingerprint

    def command(self,*cmd,data=None,env=None):
        result=subprocess.run(cmd,input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=env,timeout=660,pass_fds=(self.lockfd,))
        if result.returncode:raise ValueError(str(cmd[0])+' '+str(cmd[1])+' failed; recover against the recorded original release')
        return result.stdout

    def kube(self,*args):
        return json.loads(self.command('kubectl','-n',self.namespace,*args,'-o','json'))

    def optional_secret(self,name):
        raw=self.command('kubectl','-n',self.namespace,'get','secret',name,'--ignore-not-found','-o','json')
        return json.loads(raw) if raw.strip() else None

    def helm(self,which,*args):
        return self.command('helm',*args,'-n',self.namespace)

    def current(self,which):
        name=self.target['releases'][which]['name']
        history=json.loads(self.helm(which,'history',name,'-o','json'))
        last=history[-1]
        raw=self.helm(which,'get','manifest',name,'--revision',str(last['revision']))
        values=json.loads(self.helm(which,'get','values',name,'--revision',str(last['revision']),'-o','json') or '{}')
        return dict(revision=int(last['revision']),status=last['status'],description=last['description'],
                    manifest=digest(plain(indexed(raw,self.namespace))),values=digest(values)),raw

    def identities(self):
        ns=self.namespace;t=self.target
        for name,uid in [('kube-system',t['clusterUID']),(ns,t['namespaceUID'])]:
            require(uid and self.kube('get','namespace',name)['metadata']['uid']==uid,'Target namespace or cluster changed')
        secrets={}
        for name,uid in t['secretUIDs'].items():
            obj=self.kube('get','secret',name)
            require(uid and obj['metadata']['uid']==uid,'An original Secret UID changed')
            secrets[name]={'uid':uid,'dataSHA256':digest(obj['data'])}
        claims={}
        for name,expected in t['claims'].items():
            pvc=self.kube('get','pvc',name);pv=self.kube('get','pv',expected['volumeName'])
            row={'uid':pvc['metadata']['uid'],'volumeName':pvc['spec']['volumeName'],'volumeUID':pv['metadata']['uid']}
            ref=pv['spec']['claimRef']
            require(expected==row and pvc['status']['phase']=='Bound' and pv['status']['phase']=='Bound' and ref['name']==name and ref['namespace']==ns
                    and ref['uid']==row['uid'],'An original PVC or backing PV changed')
            claims[name]=row
        service=self.kube('get','service','minio')
        require(service['metadata']['uid']==t['minioServiceUID'] and service['spec']['type']=='ClusterIP','Original private MinIO Service changed')
        mounts={}
        for name in ('minio','safekeeper1','safekeeper2','safekeeper3','pageserver-managed'):
            dep=self.kube('get','deployment',name);pod=dep['spec']['template']['spec']
            volumes=[v['persistentVolumeClaim']['claimName'] for v in pod['volumes'] if 'persistentVolumeClaim' in v]
            require(len(volumes)==1 and volumes[0] in claims and dep['spec']['replicas']==1,'A storage owner no longer mounts its original volume')
            mounts[name]={'uid':dep['metadata']['uid'],'claim':volumes[0]}
        require(len({v['claim'] for v in mounts.values()})==5,'Storage workload mounts overlap')
        for name,row in self.record.get('preparedSecrets',{}).items():
            if 'uid' in row:
                sec=self.kube('get','secret',name)
                require(sec['metadata']['uid']==row['uid'] and sec.get('immutable') and digest(sec['data'])==row['dataSHA256'],'Prepared identity changed')
        return dict(secrets=secrets,claims=claims,workloads=mounts,minioServiceUID=service['metadata']['uid'])

    def steps(self):
        # No API upgrade, rollout or public listener when the original release has no product store.
        if self.record['material'].get('unboundProduct'):
            return tuple(step for step in STEPS if role(step)!='control')
        return STEPS

    def proof(self,steps=None):
        committed=steps if steps is not None else [r['step'] for r in self.record['history']]
        result={'native':native_state(self),'minio':private_bucket(self,committed)}
        if self.record['material'].get('unboundProduct'):
            material=self.record['material']
            for component in ('api','worker'):
                workload=self.kube('get','deployment',material['controlName']+'-'+component)
                check_unbound_consumers(workload,self.target['releases']['control']['name'],material['originalProduct'],
                                         material.get('listenerPreference') if component=='api' else None)
            result['objects']=verified_unbound_inventory(result['minio'])
        else:
            result['objects']=object_readbacks(self.target)
        if 'lastProof' in self.record:
            verify_native(result['native'],self.record['lastProof']['native'])
            require(result['objects']==self.record['lastProof']['objects'],'Original object receipt changed')
        return result

    def validate(self):
        require(digest(self.target)==self.record['targetSHA256'],'Original operation input changed')
        require(digest(read(self.state/'plan.json'))==self.record['planSHA256'],'Original private plan changed')
        require(tools_identity()==self.record['toolsSHA256'],'Operation source or execution binary changed')
        require(self.identities()==self.record['identity'],'Original storage credentials or volumes changed')

    def verify_owners(self,skip=None):
        for which,expect in self.record['owners'].items():
            if which!=skip:
                row,_=self.current(which)
                require(row==expect and row['status']=='deployed','A Helm release changed outside this transaction')

    def plan(self):
        require(not self.record,'Use the existing plan and its SHA-256')
        t=self.target
        require(t['site'] and re.fullmatch('[a-z0-9.-]+',t['clusterDomain']),'Original site and cluster domain required')
        checked_inventory(self.root,t['packageInventorySHA256'])
        lock=read(self.root/'standard-source-lock.json')
        identity=self.identities();owners={};settings={};manifests={}
        for which,entry in t['releases'].items():
            row,raw=self.current(which)
            require(row['status']=='deployed' and row['revision']==entry['revision'],'Original revision is no longer deployed')
            name=entry['name']
            settings[which]=json.loads(self.helm(which,'get','values',name,'--all','-o','json'))
            owners[which]=row;manifests[which]=raw.decode()
        referenced=set()
        for which,names in [('core',['minio','safekeeper1','safekeeper2','safekeeper3']),('pageserver',['pageserver-managed'])]:
            objects=indexed(manifests[which],self.namespace)
            for name in names:
                dep=select(objects,'Deployment',name)
                live=self.kube('get','deployment',name)
                require(live['metadata'].get('annotations',{}).get('meta.helm.sh/release-name')==t['releases'][which]['name'] and
                        live['spec']['replicas']==dep['spec']['replicas']==1 and live['spec']['selector']==dep['spec']['selector'],
                        'Storage workload belongs to another Helm owner')
                for workload in (dep,live):
                    vols=workload['spec']['template']['spec']['volumes']
                    data=[v['persistentVolumeClaim']['claimName'] for v in vols if 'persistentVolumeClaim' in v]
                    require(len(data)==1,'One original data claim per storage owner is required');referenced.update(data)
        require(len(referenced)==5 and referenced==set(t['claims']),'Bind the original five storage claims')
        material=bind_material(t,settings,lock)
        self.record={'material':material,'history':[]};proof=self.proof()
        private={'settings':settings,'manifests':manifests};atomic_json(self.state/'original.private.json',private)
        version=self.kube('version')['serverVersion']['gitVersion']
        self.record={'schema':1,'site':t['site'],'namespace':self.namespace,'targetSHA256':digest(t),'originalSHA256':digest(private),
                     'identity':identity,'owners':owners,'material':material,'lastProof':proof,'version':version,'history':[],'toolsSHA256':tools_identity(),
                     'namespaceUID':t['namespaceUID'],'clusterUID':t['clusterUID'],'phase':'planned'}
        self.record['previews']={}
        for step in self.steps():
            _,_,candidate,_=self.inputs(step,role(step))
            self.record['previews'][step]=candidate
        self.archive_proof(proof)
        atomic_json(self.state/'plan.json',self.record)
        self.record['planSHA256']=digest(self.record);self.save()

    def inputs(self,step,which,marker=None):
        private=read(self.state/'original.private.json')
        require(digest(private)==self.record['originalSHA256'],'Private original manifests or values changed')
        values=secure_values(private['settings'][which],which,self.record['material'],step)
        name=self.target['releases'][which]['name'];chart=self.root/CHARTS[which]
        valuesfile=atomic_json(self.state/'candidate-values.private.json',values)
        args=[name,str(chart),'-f',str(valuesfile)]
        proposed=json.loads(self.helm(which,'upgrade',*args,'--reset-values','--no-hooks','--dry-run=server','-o','json'))
        require(proposed['name']==name and proposed['namespace']==self.namespace,'Server-side preview returned another release')
        raw=proposed['manifest']
        resources=build_step(step,private['manifests'][which],raw,self.namespace,self.record['material'])
        preview=dict(manifest=digest(plain(resources)),values=digest(values))
        if marker:
            require(preview==self.record['previews'][step],'Candidate differs from the preview bound to this plan')
            name={'core':'minio','control':self.record['material']['controlName']+'-api','pageserver':'pageserver-managed'}[which]
            select(resources,'Deployment',name)['metadata'].setdefault('annotations',{})['neon.tech/storage-revision']=marker
        out=plain(resources)
        row={'namespace':self.namespace,'input':digest(plain(indexed(raw,self.namespace))),'output':out}
        atomic_json(self.state/'render.private.json',row)
        wrapper=self.state/'post-render'
        env=dict(os.environ,STORAGE_TRANSITION_RENDER=str(self.state/'render.private.json'),PYTHONDONTWRITEBYTECODE='1')
        wrapper.write_text('#!/bin/sh\nexec '+shlex.quote(sys.executable)+' '+shlex.quote(str(pathlib.Path(__file__).resolve()))+' _render\n')
        wrapper.chmod(0o700)
        return args,env,dict(manifest=digest(out),values=digest(values)),str(wrapper)

    def advance(self):
        require(not self.record.get('pending') and self.record['phase'] in ('prepared','progress'),'Observe or recover the outstanding phase first')
        self.verify_owners();self.record['lastProof']=self.proof();self.archive_proof(self.record['lastProof']);self.save()
        steps=self.steps()
        pos=len(self.record['history']);require(pos<len(steps),'All steps finished; settle the operation')
        step=steps[pos];which=role(step);old=self.record['owners'][which]
        mark='object-tls:'+self.record['planSHA256'][:12]+':'+uuid.uuid4().hex[:12]+':'+step
        args,env,expected,wrapper=self.inputs(step,which,mark)
        self.record['pending']=dict(action='advance',step=step,owner=which,previous=old,expected=expected,marker=mark,
                                    beforeProofSHA256=digest(self.record['lastProof']),startedUnix=time.time())
        self.save()
        self.command('helm','upgrade',*args,'-n',self.namespace,'--reset-values','--no-hooks','--post-renderer',wrapper,'--wait','--timeout','8m',
                     '--history-max','64','--description',mark,env=env)
        self.recover()

    def rollback(self):
        pending=self.record.get('pending')
        if pending:
            require(pending['action']=='advance','Recover outstanding rollback first')
            which=pending['owner'];self.verify_owners(skip=which)
            now,_=self.current(which)
            require(now['revision']==pending['previous']['revision']+1 and
                    (now['description']==pending['marker'] or now['status'] in ('failed','pending-upgrade')) and
                    now['status'] in ('failed','deployed','pending-upgrade') and all(now[k]==v for k,v in pending['expected'].items()),
                    'Outstanding release does not match this transaction')
            step=pending['step'];target=pending['previous'];pop=False
        else:
            require(self.record['history'] and self.record['phase'] in ('progress','rolling-back','settled-tls'),'No completed step to roll back')
            self.verify_owners()
            last=self.record['history'][-1];which=last['owner'];step=last['step'];target=last['previous'];now=self.record['owners'][which];pop=True
        name=self.target['releases'][which]['name']
        marker='Rollback to '+str(target['revision'])
        self.record['pending']=dict(action='rollback',step=step,owner=which,previous=now,expected={k:target[k] for k in ('values','manifest')},
                                    marker=marker,pop=pop,targetRevision=target['revision'],startedUnix=time.time())
        self.save()
        self.command('helm','rollback',name,str(target['revision']),'-n',self.namespace,'--no-hooks','--wait','--timeout','8m','--history-max','64')
        self.recover()

    def recover(self):
        p=self.record.get('pending');require(p,'No submitted revision to reconcile')
        which=p['owner'];self.verify_owners(skip=which);row,_=self.current(which)
        if row==p['previous']:
            require(p['action']=='advance','Rollback was not recorded; use retry-rollback')
            self.record['lastProof']=self.proof();self.record.pop('pending');self.save();return
        require(row['revision']==p['previous']['revision']+1 and row['description']==p['marker'] and row['status']=='deployed' and
                all(row[k]==v for k,v in p['expected'].items()),'Helm did not settle to the exact journalled revision')
        steps=[r['step'] for r in self.record['history']]
        if p['action']=='advance':steps.append(p['step'])
        elif p['pop']:steps.pop()
        self.validate();proof=self.proof(steps)
        if p['action']=='advance':
            self.record['history'].append(dict(step=p['step'],owner=which,previous=p['previous'],result=row))
            self.record['phase']='progress'
        else:
            if p['pop']:self.record['history'].pop()
            self.record['phase']='rolling-back' if self.record['history'] else 'rolled-back'
        self.record['owners'][which]=row;self.record['lastProof']=proof
        self.record.setdefault('events',[]).append(dict(action=p['action'],step=p['step'],revision=row['revision'],observedUnix=time.time(),
            beforeProofSHA256=p.get('beforeProofSHA256'),proofSHA256=self.archive_proof(proof)))
        self.record.pop('pending');self.save()

    def retry_rollback(self):
        p=self.record.get('pending')
        require(p and p['action']=='rollback','No outstanding rollback')
        which=p['owner'];self.verify_owners(skip=which)
        row,_=self.current(which)
        if row!=p['previous']:
            require(row['revision']==p['previous']['revision']+1 and row['status'] in ('failed','pending-rollback') and
                    all(row[k]==v for k,v in p['expected'].items()),'Observe the current rollback revision first')
            p['previous']=row;self.save()
        self.command('helm','rollback',self.target['releases'][which]['name'],str(p['targetRevision']),'-n',self.namespace,
                     '--no-hooks','--wait','--timeout','8m','--history-max','64')
        self.recover()

    def execute(self,op,expect,observer=None):
        require(observer is None or op=='recover','Observer updates require exact revision recovery')
        if op=='plan':self.plan();return
        require(self.record and expect==self.record['planSHA256'],'Supply the original plan SHA-256')
        checked_inventory(self.root,self.target['packageInventorySHA256'])
        if observer is not None:
            transition=observer_transition(self.record,read(self.state/'plan.json'),tools_identity(self.root/'tools'),
                                           tools_identity(),observer)
            pending=self.record['pending']
            row,_=self.current(pending['owner'])
            require(row!=pending['previous'],'No new revision for observer recovery')
            # Stage in memory. Only recover() persists the transition, together
            # with a matched revision and the complete new proof.
            self.record.setdefault('observerUpdates',[]).append(transition)
            self.record['toolsSHA256']=transition['replacement']
        self.validate()
        if op=='prepare':
            require(self.record['phase'] in ('planned','prepared'),'Operation already advanced')
            self.verify_owners();self.record['lastProof']=self.proof();create_material(self)
            self.record['phase']='prepared';self.save()
        elif op=='advance':self.advance()
        elif op=='recover':self.recover()
        elif op=='rollback':self.rollback()
        elif op=='retry-rollback':self.retry_rollback()
        elif op=='observe':
            self.verify_owners(skip=(self.record.get('pending') or {}).get('owner'));self.proof()
        elif op=='settle':
            require(not self.record.get('pending') and (tuple(r['step'] for r in self.record['history'])==self.steps() or
                    not self.record['history'] and self.record['phase'] in ('rolled-back','prepared','planned')),
                    'Complete or reverse every owned revision before settling')
            self.verify_owners();self.record['lastProof']=self.proof()
            self.record['retainedForRollback']=sorted(self.record.get('preparedSecrets',{}))
            self.record['settlementProofSHA256']=self.archive_proof(self.record['lastProof'])
            self.record['phase']='settled-tls' if self.record['history'] else 'settled-original';self.save()


if __name__=='__main__':
    os.umask(0o077)
    if sys.argv[1:]==['_render']:
        print(render_record(read(os.environ['STORAGE_TRANSITION_RENDER']),sys.stdin.buffer.read()),end='')
    else:
        p=argparse.ArgumentParser(description=__doc__)
        p.add_argument('action',choices=['plan','observe','prepare','advance','recover','rollback','retry-rollback','settle'])
        p.add_argument('--target',required=True);p.add_argument('--state',required=True);p.add_argument('--expect')
        p.add_argument('--expect-observer-sha256',help='Digest of the replacement observer and CLI, only for recovery')
        a=p.parse_args()
        try:
            with lock_state(private_state(a.state)) as owner_lock:
                site=Site(a);site.lockfd=owner_lock.fileno();site.execute(a.action,a.expect,a.expect_observer_sha256)
                print(json.dumps({k:site.record[k] for k in ('site','planSHA256','phase')},ensure_ascii=False))
        except (ValueError,KeyError,RuntimeError,OSError,subprocess.TimeoutExpired) as err:
            sys.exit('Storage transaction stopped: '+str(err))
