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

from standard_compute_candidate import (host_observation, placement_offer, placement_pool,
                                        resolve_pool, trial_catalog)
from standard_compute_profiles import identity
from standard_release_profile import document, encode, pinned, require, require_document


def digest(data):
    return sha256(data).hexdigest()


def one(rows, message):
    require(len(rows)==1,message)
    return rows[0]


def fixed_guest_contract(creation, memory_bytes):
    """Project one ordinary Guest birth from its installed supply targets.

    Allocate the original outside share at the selected size, without using
    the profile's unassigned margin to pay for a larger normal limit. This is
    an offer only. The issuer must still cover every measured outside term
    and check the complete offer against the actual usable memory at birth.
    """
    from copy import deepcopy

    page = 4096  # PhysicalKernelObservation.PageSizeBytes
    def integer(n):
        require(type(n) is int and 0 < n < 1 << 64 and n % page == 0,
                'Expected page-aligned Guest memory')
        return n

    def decimal(n):
        require(isinstance(n, str) and re.fullmatch(r'[1-9][0-9]{0,19}', n),
                'Expected canonical Guest byte count')
        return integer(int(n))

    selected = integer(memory_bytes)
    vm = creation['vm']
    limits = deepcopy(vm['resource_limits'])
    require(not vm.get('compact_boot') and not vm.get('runtime_contract_version') and
            isinstance(limits.get('huge_pools'), list) and
            all(pool.get('pages') == '0' for pool in limits['huge_pools']),
            'Ordinary fixed birth requires an ordinary page contract')
    budget = dict(creation['budget'])
    origin = integer(budget['minimum_guest_memory_bytes'])
    slot = integer(creation['memory_slot_bytes'])
    supply = vm['generic_guest']['supply']
    targets = {}
    previous = 0
    for target in supply['targets']:
        size = decimal(target['vm_memory_bytes'])
        normal = decimal(target['normal_memory_max_bytes'])
        require(size % slot == 0 and size > previous and normal < size,
                'Invalid or ambiguous Guest memory target')
        targets[size] = target
        previous = size
    require(targets and min(targets) == origin and selected in targets and
            limits['memory_max_bytes'] == targets[origin]['normal_memory_max_bytes'],
            'Fixed birth must match the installed supply and original limits')
    outside = decimal(limits['outside_upper_bytes'])
    margin = origin - decimal(limits['memory_max_bytes']) - outside
    require(margin > 0 and decimal(limits['system_memory_max_bytes']) <= outside,
            'Invalid original Guest partition')
    target = targets[selected]
    normal = decimal(target['normal_memory_max_bytes'])
    # Integer arithmetic on whole pages. Round protected space up and the
    # offer down. Do not relax the source contract to force a target to fit.
    denominator = origin * page
    protected = (margin * selected + denominator - 1) // denominator * page
    offered = min(outside * selected // denominator * page, selected - normal - protected)
    require(offered >= outside and (selected == origin or offered > outside),
            'Insufficient space for fixed Guest partition')
    limits.update(memory_max_bytes=str(normal), outside_upper_bytes=str(offered))
    budget['minimum_guest_memory_bytes'] = selected
    automatic = deepcopy(supply['automatic'])
    automatic.update(minimumVMMemoryBytes=str(selected), maximumVMMemoryBytes=str(selected))
    for row in automatic['targets']:
        row['vmMemoryBytes'] = str(selected)
    return dict(resourceLimits=limits, budget=budget, supplyTargets=[deepcopy(target)],
                automatic=automatic)


def startup_capacity(runner, qualifier, *, control_image, profile, host, kube):
    """Check a single ordinary-page birth against both independent ledgers.

    runner is the pending Pod contract, not the user's current CPU quota.
    qualifier comes from the same release as the controller that creates
    the collector. It has to fit on this node while the Runner is live.
    Never add its short-lived request to the VM's permanent limits.
    """
    def count(value, positive=False):
        require(type(value) is int and (not positive or value > 0) and
                -(1 << 63) < value < (1 << 63), 'Invalid startup resource count')
        return value

    def demand(row):
        require(isinstance(row, dict), 'A measured Pod contract is required')
        cpu, mem, cpu_limit, mem_limit = (count(row.get(k), True) for k in
            ('cpuMilli', 'memoryBytes', 'cpuLimitMilli', 'memoryLimitBytes'))
        require(cpu <= cpu_limit and mem <= mem_limit, 'Pod request exceeds limit')
        return cpu, mem, cpu_limit, mem_limit

    cpu, memory, _, hard = demand(runner)
    qcpu, qmemory, _, qhard = demand(qualifier)
    require(isinstance(control_image, str) and re.fullmatch(r'.+@sha256:[0-9a-f]{64}', control_image)
            and qualifier.get('controlImage') == control_image, 'Collector and control image differ')
    guest = count(runner.get('guestBytes'), True)
    overhead = count(profile.get('vmOverheadBytes'), True)
    pod = count(profile.get('podOverheadBytes'), True)
    require(memory == hard and hard >= guest + overhead,
            'Runner limit must cover guest and qualified host overhead')
    # HostGuard charges the managed memory floor, and the full Pod limit
    # plus the ordinary placement overhead for the co-located collector.
    # The Kubernetes scheduler uses requests and needs two Pod slots.
    peak = dict(hostMemoryBytes=max(guest + overhead, hard) + qhard + pod,
                hostCpuMilli=cpu + qcpu, kubeMemoryBytes=memory + qmemory,
                kubeCpuMilli=cpu + qcpu, pods=2, kvm=1, vhostNet=1)
    available = dict(hostMemoryBytes=host.get('memoryBytes'), hostCpuMilli=host.get('cpuMilli'),
                     kubeMemoryBytes=kube.get('memoryBytes'), kubeCpuMilli=kube.get('cpuMilli'),
                     pods=kube.get('pods'), kvm=kube.get('kvm'), vhostNet=kube.get('vhostNet'))
    gaps = {key:max(0, count(required, True) - count(available[key])) for key,required in peak.items()}
    return dict(peak=peak, gaps=gaps, fits=not any(gaps.values()))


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


def snapshot(config,install,kube,helm,*,ordinary=False,raw_catalog=False):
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
    require(len(env)==len(containers['api']['env']),'Duplicate API environment keys')
    ref=env['NEON_DSGA_RUNTIME_CATALOG']['valueFrom']['secretKeyRef'];require(ref['key']=='catalog.json','Unexpected public Catalog key')
    sec=kube('-n',ns,'get','secret',ref['name']);raw=base64.b64decode(sec['data']['catalog.json'],validate=True)
    base=json.loads(raw,object_pairs_hook=require_document)
    source=env['NEON_V2_DATABASE_URL']['valueFrom']['secretKeyRef'];require(source['key']=='database-url','Original metadata credential differs')
    signed=Path(env['NEON_V2_IDEMPOTENCY_KEY_FILE']['value'])
    mount=one([m for m in containers['api']['volumeMounts'] if m['mountPath']==str(signed.parent) and m.get('readOnly') and not m.get('subPath')], 'Original HMAC file mount required')
    secret=one([v['secret'] for v in api_spec['volumes'] if v['name']==mount['name'] and 'secret' in v], 'Original HMAC Secret volume required')
    require(secret['secretName']==source['name'] and (any(i['key']=='idempotency-key' and i['path']==signed.name for i in secret['items']) if 'items' in secret else signed.name=='idempotency-key'), 'DB and HMAC must use the original API credential sources')
    current={'clusterUID':cluster,'namespaceUID':target,'namespace':ns,'release':release,'revision':int(history['revision']),'image':image,
             'api':roles['api'],'worker':roles['worker'],'publicCatalog':{'name':ref['name'],'uid':sec['metadata']['uid'],'sha256':digest(raw)},
             'serviceAccount':account,'apiSecret':source['name'],'createEnabled':all(env.get(k,{}).get('value')=='true' for k in ('NEON_V2_CREATE_ENABLED','NEON_DSGA_CREATE_ENABLED'))}
    # Freeze the installed authority, not a node chosen by the tenant. Take
    # the lease time after collection so expired early samples never qualify.
    sources = [row for row in base['releases'] if identity(row)[1] == 'standard']
    allowed = sorted({n for row in sources for n in row['creation']['vm']['placement']['allowed_node_names']})
    require(allowed and all(row['creation']['namespace'] == ns for row in sources), 'Unknown placement')
    observations = {}
    labels = {}
    for name in allowed:
        node = kube('get', 'node', name)
        labels[name] = node['metadata'].get('labels', {})
        raw_host = node['metadata'].get('annotations', {}).get(
            'internal.autoscaling.neon.tech/dsga-host-ledger-v1', '{}')
        ledger = json.loads(raw_host, object_pairs_hook=require_document)
        lease = kube('-n', ns, 'get', 'lease', 'neon-dsga-host-' + name)
        observations[name] = (node, lease, ledger)
    observed_at = time.time()
    # Reusing a name cannot adopt a different installed Host or Lease.
    for name, (node, lease, _) in observations.items():
        original = [x['uid'] for x in install['selectedHosts'] if x['name'] == name]
        created = [x['uid'] for x in install['createdResources'] if x['kind'] == 'Lease'
                   and x['namespace'] == ns and x['name'] == 'neon-dsga-host-' + name]
        require(original == [node['metadata']['uid']] and created == [lease['metadata']['uid']],
                'Installed Host or Lease replaced since original installation')
    nrows = {name: host_observation(name, ns, *objects, observed_at)
             for name, objects in observations.items()}
    pools = [placement_pool(row, nrows, labels) for row in sources]
    current['placementPools'] = [placement_offer(current, pool) for pool in pools]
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
    return current,(raw if ordinary or raw_catalog else base),pools


def append_fixed_release(original, release):
    """Keep issued policy bytes intact. Encode only the new fixed release."""
    text = original.decode('utf-8')
    decoder = json.JSONDecoder(object_pairs_hook=require_document)
    # The complete document was already decoded and validated. Locate the
    # top-level array using JSON boundaries, never by searching nested text.
    pos = text.index('{') + 1
    while True:
        pos = re.compile(r'\s*').match(text, pos).end()
        key, pos = decoder.raw_decode(text, pos)
        pos = re.compile(r'\s*:\s*').match(text, pos).end()
        value, pos = decoder.raw_decode(text, pos)
        if key == 'releases':
            require(isinstance(value, list) and value, 'Missing public releases')
            break
        pos = re.compile(r'\s*,').match(text, pos).end()

    # The native projection copies the original through Go encoding/json.
    # Its embedded RawMessage fields retain order and compact JSON escaping.
    row = json.dumps(release, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    for char in ('<', '>', '&', '\u2028', '\u2029'):
        row = row.replace(char, '\\u%04x' % ord(char))
    return (text[:pos-1] + ',' + row + text[pos-1:]).encode('utf-8')


def values(current,base,request,*,compact=None):
    version = 'neon-shared-compute-pilot/v1'
    if compact is not None:
        from standard_compute_compact import REQUEST, CONTRACT, project as compact_project, keys
        from standard_compute_ordinary import OWNER, SITE
        version = REQUEST
        keys(request, 'apiVersion site candidate nodes pilotImage pilotMaterialSHA256 sourceLockSHA256 '
                      'credentialSecret compactReleaseSHA256 ' + ' '.join(OWNER))
        require(request['site'] == {k:current[k] for k in SITE} and
                request['compactReleaseSHA256'] == compact[2] and pinned(compact[2]),
                'Compact site or approved input changed')
        require(current['createEnabled'] is True and
                all(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,100}', request[k])
                    for k in ('actor', 'ownerKeyID', 'organization')) and
                re.fullmatch(r'[A-Za-z][A-Za-z0-9 _.-]{0,63}', request['projectName']) and
                request['projectName'] == request['projectName'].strip(), 'Invalid Compact owner or name')
    require(request.get('apiVersion')==version and current['createEnabled'],'Pilot or original creation gate unavailable')
    for k in ('clusterUID','namespaceUID','revision','image','publicCatalog'):
        require(request['site'][k]==current[k],'Approved original site differs at '+k)
    original_inputs=request['credentialSecret']
    require(set(original_inputs)=={'name','uid'} and original_inputs['name']!=current['apiSecret'],'Use a dedicated credential Secret')
    now = time.time()
    require(re.fullmatch(r'pilot-[0-9a-f]{32}',request['requestKey']) and
            type(request['expiresUnix']) is int and now<request['expiresUnix']<=now+86400,
            'Fresh, bounded trial window and stable request key required')
    source=request['candidate'];nodes=request['nodes']
    require(type(nodes) is dict and 0<len(nodes)<=128 and all(n in current['nodes'] and current['nodes'][n]['fixedCPUReady'] is True and
            type(bind) is dict and set(bind)=={'uid','leaseUID'} and
            current['nodes'][n]['uid']==bind['uid'] and current['nodes'][n]['leaseUID']==bind['leaseUID'] for n,bind in nodes.items()),
            'Original Host CPU placement or Lease identity changed')
    if compact is None:
        require(isinstance(base, bytes) and digest(base) == current['publicCatalog']['sha256'],
                'Original public Catalog digest changed')
        public = json.loads(base, object_pairs_hook=require_document)
        require(set(public) == {'protocol_version', 'releases'} and public['protocol_version'] == 3 and
                isinstance(public['releases'], list) and public['releases'], 'Expected installed v3 releases')
        result=trial_catalog(public,[source])
    else:
        result, binding = compact_project(base, source, compact)
        require(result['releases'][-1]['creation']['namespace'] == current['namespace'],
                'Selected Compact source is not from the installed namespace')
    trial=result['releases'][-1];vm=trial['creation']['vm']
    require(set(nodes)<=set(vm['placement']['allowed_node_names']),'Selected node is outside the original material')
    ordered=sorted(nodes);vm['placement']['allowed_node_names']=ordered
    sup=vm['generic_guest']['supply'];allowed={l['name']:l for l in sup['host_leases']}
    sup['host_leases']=[allowed['neon-dsga-host-'+n] for n in ordered]
    candidate = encode(result) if compact is not None else append_fixed_release(base, trial)
    scope='POST:/organizations/'+request['organization']+'/projects'
    project='prj_'+digest(('\0'.join((request['actor'],scope,request['requestKey']))).encode())[:16]
    require(request['project']==project,'Trial organization, named actor and request key must identify one approved project')
    contract={k:current[k] for k in ('release','namespace','api','worker','image','publicCatalog')}
    contract.update({k:request[k] for k in ('actor','ownerKeyID','organization','project','projectName','requestKey','expiresUnix')},
                    apiVersion='neon-compute-pilot/v1',candidateSHA256=digest(candidate),flavor=source['id'],postgresVersion=source['postgresVersion'],
                    region=trial['region'],bounds=trial['bounds'],nodes=ordered)
    if compact is not None:
        contract.update(apiVersion=CONTRACT, compact=binding)
    return {'contract':contract,'candidateJSON':candidate.decode(),'image':request['pilotImage'],'apiSecret':current['apiSecret'],
            'serviceAccount':current['serviceAccount'],'credentialsSecret':original_inputs['name']}


def confirm_carriers(current,request,material,package,*,lock=None):
    if lock is None:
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
    p.add_argument('action',choices=('inspect','prepare','verify','inspect-ordinary','prepare-ordinary','verify-ordinary',
                                     'prepare-compact','verify-compact'))
    for field in ('site','receipt','out'):p.add_argument('--'+field,type=Path,required=True)
    p.add_argument('--request-sha256',help='Independently reviewed pilot request')
    p.add_argument('--compact-release',type=Path)
    p.add_argument('--compact-release-sha256',help='Independent approval of Compact assembly and limits')
    p.add_argument('--request',type=Path);p.add_argument('--material',type=Path);p.add_argument('--package',type=Path);args=p.parse_args()
    os.umask(0o077);config,_=document(args.site);install,_=document(args.receipt)
    require(install['inputSHA256']==digest(args.site.read_bytes()),'Original site config differs')
    env=dict(os.environ,KUBECONFIG=config['kubeconfig'])
    def run(bin,*cmd):return subprocess.check_output([bin,*cmd],env=env,timeout=45)
    kube=lambda *cmd:json.loads(run('kubectl','--request-timeout=15s',*cmd,'-o','json'), object_pairs_hook=require_document)
    helm=lambda *cmd:json.loads(run(os.environ.get('HELM_BIN','helm'),*cmd))
    ordinary=args.action.endswith('-ordinary')
    compact = args.action.endswith('-compact')
    require((compact and args.compact_release and pinned(args.compact_release_sha256)) or
            (not compact and args.compact_release is None and args.compact_release_sha256 is None),
            'Compact approval is exclusive to the Compact path')
    fixed = args.action in ('prepare', 'verify')
    state,base,pools=snapshot(config,install,kube,helm,ordinary=ordinary,raw_catalog=fixed)
    artifact=state
    if compact or args.action in ('prepare','verify','prepare-ordinary','verify-ordinary'):
        require(args.request is not None and args.material is not None and args.package is not None,
                'Private request, release and pilot material required')
        request,_=document(args.request,args.request_sha256)
        auto = 'placementSHA256' in request
        committed = False
        if ordinary:
            from standard_compute_ordinary import COMMITTED_CONTRACT, trial_contract
            committed = trial_contract(request['apiVersion']) == COMMITTED_CONTRACT
            require(not committed or (auto and 'nodes' not in request),
                    'VM6 qualification needs the live placement pool')
        if not ordinary or committed:
            fixed_vm_schema(kube('get','customresourcedefinition','virtualmachines.vm.neon.tech'))
        require((compact and auto and 'nodes' not in request) or
                (not compact and 'compactReleaseSHA256' not in request),
                'Compact requires the approved dynamic pool, never explicit nodes')
        lock = None
        if auto or ordinary:
            from standard_compute_ordinary import values as private_values, verify_carrier
            require(pinned(args.request_sha256) and pinned(request.get('sourceLockSHA256')) and
                    pinned(request.get('pilotMaterialSHA256')), 'Independent request and release pins required')
            lock,_=document(args.package/'standard-source-lock.json',request['sourceLockSHA256'])
        if auto:
            request = resolve_pool(state, request, pools)
            if not ordinary and not compact:
                require('region' not in request['candidate'], 'Unexpected fixed candidate region')
        elif not ordinary:
            require(args.request_sha256 is None, 'A placement pin cannot authorize an explicit node list')
        if not auto:
            # Older requests retain their exact, narrower approval. They may
            # never fall back to all compatible Hosts or extend a v11 approval.
            selected = request['candidate']
            domain = one([v for v in pools if v['postgresVersion'] == selected['postgresVersion']
                          and (not ordinary or v['region'] == selected['region'])], 'Ambiguous original placement')
            require(type(request['nodes']) is dict and set(request['nodes']) <= set(domain['members']) and
                    (ordinary or all(state['nodes'][n]['hostProtocol'] == 11 for n in request['nodes'])),
                    'Original node identities are no longer eligible')
        material,_=document(args.material,request['pilotMaterialSHA256'])
        confirm_carriers(state,request,material,args.package,lock=lock)
        if auto or ordinary:
            verify_carrier(lock,request,material)
            if not ordinary:
                from standard_compute_ordinary import _chart_inputs
                _chart_inputs(state,request['credentialSecret'],request['pilotImage'])
        if ordinary:
            artifact=private_values(state,base,request,time.time())
        elif compact:
            from standard_compute_compact import released
            artifact=values(state, base, request,
                            compact=released(args.compact_release, args.compact_release_sha256, request))
        else:
            artifact=values(state,base,request)
        require(0 < len(encode(artifact['contract'])) <= 32 << 10 and
                len(encode(artifact['contract'])) + len(artifact['candidateJSON'].encode()) <= 1 << 20,
                'Pilot contract or candidate exceeds its delivery limit')
        # Only the UID, immutability bit, and key names are read for trial credentials.
        name=artifact['credentialsSecret']
        source=run('kubectl','-n',state['namespace'],'get','secret',name,'-o','go-template={{.metadata.uid}} {{.immutable}} {{range $k, $v := .data}}{{$k}} {{end}}').decode().split()
        require(len(source)==4 and source[:2]==[request['credentialSecret']['uid'],'true'] and set(source[2:])=={'owner-token','database-password'},
                'A distinct immutable trial credential Secret with both original fields is required')
    if args.action in ('verify','verify-ordinary','verify-compact'):
        require(document(args.out)[1]==encode(artifact),'Existing trial values differ from the fresh projection')
    else:
        with args.out.open('xb') as fd:fd.write(encode(artifact))
    if ordinary:
        print(json.dumps({'status':args.action,'revision':state['revision'],'valuesSHA256':digest(encode(artifact)),
              'ordinaryCPUReady':sum(v['ordinaryCPUReady'] for v in state['nodes'].values()),
              'clusterMutations':0,'orders':0,'qualified':False}))
        return
    public = json.loads(base, object_pairs_hook=require_document) if fixed else base
    print(json.dumps({'status':args.action,'revision':state['revision'],'publicRows':len(public['releases']),
          'fixedCPUNodes':sum(v['fixedCPUReady'] for v in state['nodes'].values()),'clusterMutations':0}))

if __name__=='__main__':main()
