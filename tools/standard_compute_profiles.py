"""Accept separately qualified ordinary fixed shapes and retain their original source hashes."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from standard_b3_release import bind_wiring
from standard_cache_capacity import MAX_BYTES
from standard_release_profile import PLACEHOLDER, document, encode, pinned, require

POOL = 'qualified-compute-profiles.json'
ROLES = {'plan', 'vm', 'pod', 'node', 'birth', 'qualification', 'cpu'}
MIB = 1 << 20


def valid_runner_memory(request, limit, guest):
    """Match the control plane's signed byte budget for a fixed guest."""
    return (type(request) is int and type(limit) is int and
            guest + (3 << 30) <= request == limit <= MAX_BYTES)


def identity(row):
    creation = row['creation']
    return creation['postgres_version'], creation['flavor_id']


def fixed_row(base, plan, fact, flavor):
    """Copy only qualified resource values from the original frozen creation plan."""
    require(isinstance(flavor, str) and re.fullmatch('[a-z0-9](?:[a-z0-9-]{0,46}[a-z0-9])?', flavor)
            and flavor not in ('standard', 'guest-hugetlb'), 'Expected a new explicit flavor ID')
    c = base['creation']
    vm = plan['vm']
    cpu, memory, slot = fact['cpu'], fact['memory'], fact['slot']
    require(all(type(n) is int for n in (cpu, memory, slot)) and 250 <= cpu <= 64000 and cpu % 250 == 0
            and slot >= 8*MIB and slot % (8*MIB) == 0 and memory % slot == 0 and 1 <= memory // slot <= 512,
            'Unsupported fixed CPU or memory slot geometry')
    require(plan['postgres_version'] == c['postgres_version'] and plan['flavor_id'] == flavor
            and plan['native_bootstrap_version'] == 3 and plan['memory_slot_bytes'] == slot
            and (plan['compute_instance_id'],plan['incarnation'],plan['namespace']) ==
            (fact['compute'],fact['incarnation'],fact['namespace']), 'Original plan identity differs')
    image = plan['image']
    require(image == fact['guest'] and '/' in image and image.endswith(c['image'].removeprefix(PLACEHOLDER))
            and c['image'].startswith(PLACEHOLDER) and '/'+c['image'].removeprefix(PLACEHOLDER) in image,
            'Original qualified guest image differs from the base release')
    registry = image[:-len(c['image'].removeprefix(PLACEHOLDER))]
    require(registry.endswith('/'), 'Qualified registry/project is malformed')
    src = json.loads(encode(plan).decode().replace(registry, PLACEHOLDER))
    local_vm = src['vm']
    expected = deepcopy(base)
    expected.pop('compute_sizing', None)  # Fixed release, separate from its ordinary base.
    expected['default_flavor'] = False
    expected['bounds'] = {'min_cpu_milli':cpu,'max_cpu_milli':cpu,'min_memory_mib':memory//MIB,'max_memory_mib':memory//MIB}
    target = expected['creation']
    target.update(flavor_id=flavor,memory_slot_bytes=slot,budget=deepcopy(plan['budget']))
    budget=target['budget']
    require(budget['minimum_guest_memory_bytes'] <= memory and budget['bootstrap_buffer_bytes'] == fact['initialBuffers']*8192
            and budget['maximum_buffer_bytes'] == fact['maxBuffers']*8192, 'Native PG initialization differs from the frozen buffer budget')
    tvm = target['vm']
    require(vm['protocol_version'] == 6 and vm['runtime_contract_version'] == 1
            and vm['resource_limits'] == fact['limits'] and all(int(p['pages'])==0 for p in fact['limits']['huge_pools'])
            and vm['runner_image'] == fact['runner'] and vm['kernel_image'] == fact['kernel'],
            'Original ordinary-page VM6, Runner, kernel or root limits differ')
    resources = {'cpu_request_milli':cpu,'cpu_limit_milli':cpu,'memory_request_bytes':fact['podMemory'],
                 'memory_limit_bytes':fact['podMemoryLimit']}
    require(vm['runner_pod_resources'] == resources and
            all(valid_runner_memory(r['memory_request_bytes'], r['memory_limit_bytes'], memory)
                for r in (resources, vm['runner_pod_resources'])),
            'Original Runner resources must match and cover the guest and overhead')
    for field in ('protocol_version','runtime_contract_version','runner_pod_resources','resource_limits'):
        tvm[field] = deepcopy(local_vm[field])
    supply = local_vm['generic_guest']['supply']
    require(len(supply['targets']) == 1 and int(supply['targets'][0]['vm_memory_bytes']) == memory
            and int(supply['targets'][0]['normal_memory_max_bytes']) == int(fact['limits']['memory_max_bytes'])
            and all(int(t['vmMemoryBytes'])==memory for t in supply['automatic']['targets']),
            'Only the exact measured fixed target can enter the Catalog')
    for field in ('targets','automatic'):
        tvm['generic_guest']['supply'][field] = deepcopy(supply[field])
    observed = deepcopy(expected)
    observed['creation'].update(namespace=plan['namespace'],storage=src['storage'],vm=local_vm,image=src['image'])
    require(bind_wiring(expected, observed) == observed, 'Unexpected changes to image, policy, placement, storage or service identity')
    return expected, bind_wiring(expected, observed)


def site_row(row, ordinary):
    if 'compact_boot' in row['creation']['vm']:
        from standard_compute_promotion import site_profile
        return site_profile(row, ordinary)
    relative = row['creation']['image'].removeprefix(PLACEHOLDER)
    actual = ordinary['creation']['image']
    require(row['creation']['image'].startswith(PLACEHOLDER) and actual.endswith('/' + relative),
            'Qualified material differs from the original site image')
    localized = json.loads(encode(row).replace(PLACEHOLDER.encode(),actual[:-len(relative)].encode()))
    return bind_wiring(localized, ordinary)


def canonical_sha(value):
    return sha256(json.dumps(value,sort_keys=True,separators=(',', ':'),ensure_ascii=False).encode()).hexdigest()


def verify_release(profile, control, release, dual_path, manifest_path, git):
    desc,raw = document(manifest_path)
    commit = git(control,'rev-parse','HEAD').decode().strip()
    require(set(desc)=={'apiVersion','controlCommit','profiles'} and desc['apiVersion']=='neon-qualified-compute/v1'
            and desc['controlCommit']==commit==release['source']['controlPlaneCommit'], 'Compute profile control source differs')
    catalog_path = profile/'runtime-catalog-template.json'
    catalog,catalog_raw = document(catalog_path,release['profileSHA256']['profiles/standard-site/runtime-catalog-template.json'])
    entries=desc['profiles']
    require(isinstance(entries,list) and 1<=len(entries)<=32-len(catalog['releases']), 'Invalid number of extra compute profiles')
    bases={identity(row):row for row in catalog['releases']}
    dual,_=document(dual_path,release['manifestSHA256'])
    held,_=document(Path(dual_path).parent/dual['proofs']['site']['path'],release['siteCatalogSHA256'])
    site={identity(row):row for row in held['releases']}
    keys=set(bases)
    out=[]
    site_hashes={}
    tools=Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory() as temp:
        d=Path(temp)
        verifier=d/'compute-profile-proof'
        subprocess.run(['go','build','-mod=readonly','-o',verifier,tools/'compute-profile-proof/main.go'],cwd=control/'api',check=True)
        for entry in entries:
            require(set(entry)=={'id','postgresVersion','nonce','sources'} and set(entry['sources'])==ROLES,
                    'Each profile requires original plan, VM, Pod, Node, birth, qualification and CPU observation')
            key=(entry['postgresVersion'],entry['id'])
            require(key not in keys and (key[0],'standard') in bases, 'Duplicate or unavailable PostgreSQL flavor')
            keys.add(key)
            sources={}
            sums={}
            for role,item in entry['sources'].items():
                require(isinstance(item,dict) and set(item)=={'path','sha256'} and pinned(item['sha256']), 'Unpinned compute proof')
                sources[role],_ = document(Path(manifest_path).parent/item['path'],item['sha256'])
                sums[role]=item['sha256']
            plan=sources.pop('plan')
            facts=json.loads(subprocess.check_output([verifier],input=encode(dict(sources,nonce=entry['nonce']))))
            row,bound=fixed_row(bases[(key[0],'standard')],plan,facts,key[1])
            # Use the actual packaged control source to re-read both colocated rows.
            bound['region']=row['region']
            ordinary=bind_wiring(bases[(key[0],'standard')],bound)
            pair={'protocol_version':3,'releases':[ordinary,bound]}
            # Production parser accepts immutable real pull references and site wiring.
            original_prefix = plan['image'][:-len(row['creation']['image'].removeprefix(PLACEHOLDER))]
            check=d/'catalog.json'
            check.write_bytes(encode(pair).replace(PLACEHOLDER.encode(),original_prefix.encode()))
            virtual=control/'api/internal/control/compute_profile_release_overlay_test.go'
            overlay=d/'overlay.json'
            overlay.write_text(json.dumps({'Replace':{str(virtual):str(tools/'compute-profile-proof/control_test.go.txt')}}))
            env=dict(os.environ,NEON_COMPUTE_PROOF_CATALOG=str(check),NEON_COMPUTE_PROOF_NAMESPACE=plan['namespace'])
            subprocess.run(['go','test','-mod=readonly','-overlay',overlay,'-count=1','-run','^TestQualifiedComputeReleaseCatalog$','./internal/control'],
                           cwd=control/'api',env=env,check=True)
            out.append({'row':row,'sources':sums,'qualificationSHA256':facts['qualificationSHA256']})
            site_hashes[f'{key[0]}/{key[1]}']=canonical_sha(site_row(row,site[(key[0],'standard')]))
    payload={'apiVersion':'neon-qualified-compute-pool/v1','baseSHA256':sha256(catalog_raw).hexdigest(),'profiles':out}
    data=encode(payload)
    (profile/POOL).write_bytes(data)
    return {'poolSHA256':sha256(data).hexdigest(),'manifestSHA256':sha256(raw).hexdigest(),'count':len(out),
            'controlCommit':commit,'apiWorkerImage':release['workloadImages']['apiWorker'],
            'retainedBaseSHA256':canonical_sha(held),'retainedRowsSHA256':site_hashes}


def validate_additions(binding, original, candidate):
    require(original['releases']==candidate['releases'][:len(original['releases'])] and
            {k:v for k,v in original.items() if k!='releases'}=={k:v for k,v in candidate.items() if k!='releases'},
            'An additional profile cannot remove, reorder or edit retained rows')
    expected={(pg,f) for pg in (17,18) for f in ('standard','guest-hugetlb')}
    base=[r for r in original['releases'] if identity(r) in expected]
    require(len(base)==4 and {identity(r) for r in base}==expected and
            canonical_sha(dict(original,releases=base))==binding['retainedBaseSHA256'], 'Retained Catalog base differs')
    seen=set()
    for row in candidate['releases']:
        pg,flavor=identity(row)
        require((pg,flavor) not in seen,'Duplicate retained profile')
        seen.add((pg,flavor))
        if (pg,flavor) not in expected:
            require(binding['retainedRowsSHA256'].get(f'{pg}/{flavor}')==canonical_sha(row),
                    'Unqualified site shape or changed source binding')
    require(len(seen)<=32,'Runtime Catalog exceeds the control-plane limit')


def pool_binding(lock):
    binding=lock.get('qualifiedComputeProfiles',{})
    release=lock.get('dualFlavorRelease',{})
    require(pinned(binding.get('poolSHA256')) and pinned(binding.get('controlCommit'),40)
            and binding['controlCommit']==lock.get('controlPlaneCommit')==release.get('source',{}).get('controlPlaneCommit')
            and binding.get('apiWorkerImage')==release.get('workloadImages',{}).get('apiWorker')
            and isinstance(binding.get('apiWorkerImage'),str),'Package has no compute profiles qualified for its current API/Worker')
    return binding


def select_profiles(profile, catalog, requested):
    if requested==[]:
        return catalog
    require(isinstance(requested,list) and 0<len(requested)<=32, 'computeProfiles must list explicit PG and flavor selections')
    lock,_=document(profile.parents[1]/'standard-source-lock.json')
    binding=pool_binding(lock)
    pool,_=document(profile/POOL,binding['poolSHA256'])
    require(sha256((profile/'runtime-catalog-template.json').read_bytes()).hexdigest()==pool['baseSHA256'],
            'Base Catalog differs')
    if 'apiVersion' in binding:
        from standard_compute_promotion import bind_pool
        available=bind_pool(lock, binding, catalog, pool)
    else:
        require(pool['apiVersion']=='neon-qualified-compute-pool/v1' and
                all('compact_boot' not in p['row']['creation']['vm'] for p in pool['profiles']),
                'Original fixed qualification cannot authorize a Compact release')
        available={identity(item['row']):item['row'] for item in pool['profiles']}
    result=deepcopy(catalog)
    seen={identity(row) for row in result['releases']}
    for item in requested:
        require(isinstance(item,dict) and set(item)=={'postgresVersion','id'} and type(item['postgresVersion']) is int
                and isinstance(item['id'],str), 'Expected explicit PostgreSQL version and flavor ID')
        key=(item['postgresVersion'], item['id'])
        require(key in available and key not in seen, 'Unknown, duplicate or already active flavor')
        seen.add(key)
        result['releases'].append(deepcopy(available[key]))
    require(len(seen)<=32,'Runtime Catalog exceeds the control-plane limit')
    return result
