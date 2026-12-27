"""Build an isolated qualification input. Its rows never enter a released profile pool."""
from copy import deepcopy
from decimal import Decimal
import re
import uuid

from standard_business_flavor import validate_flavor
from standard_compute_profiles import canonical_sha, identity, MIB, valid_runner_memory
from standard_release_profile import require


def node_millicores(value):
    match=re.fullmatch(r'([+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)([mun]?)',str(value))
    require(match is not None,'Invalid original Node CPU quantity')
    n=Decimal(match[1])*{'':1000,'m':1,'u':Decimal('.001'),'n':Decimal('.000001')}[match[2]]
    require(0<n<2**63 and n==int(n),'Node CPU must be positive and exactly representable as millicores')
    return int(n)


def qualification_catalog(template, settings, qualification):
    require(set(qualification)=={'apiVersion','clusterUID','candidates'} and
            qualification['apiVersion']=='neon-isolated-compute-qualification/v1' and
            str(uuid.UUID(qualification['clusterUID']))==qualification['clusterUID'], 'Original dedicated qualification cluster UID required')
    require(not settings.get('computeProfiles') and settings.get('consoleService',{'type':'ClusterIP'})=={'type':'ClusterIP'}
            and settings.get('sqlService',{'type':'ClusterIP'})=={'type':'ClusterIP'} and not settings.get('objectEntrances')
            and not settings.get('branchServices'), 'First qualification requires a fresh ClusterIP-only site')
    candidates=qualification['candidates']
    out=trial_catalog(template,candidates)
    return out,{'clusterUID':qualification['clusterUID'],'inputSHA256':canonical_sha(qualification),'purpose':'isolated-first-birth',
                'flavors':[{'postgresVersion':c['postgresVersion'],'id':c['id']} for c in candidates]}


def trial_catalog(template,candidates):
    out=deepcopy(template)
    existing={identity(r):r for r in out['releases']}
    require(isinstance(candidates,list) and 0<len(candidates)<=32-len(existing),'Invalid number of first-birth candidates')
    for item in candidates:
        require(set(item)=={'postgresVersion','id','cpuMilli','memoryMiB','memorySlotBytes','budget','resourceLimits',
                             'runnerMemoryRequestBytes','runnerMemoryLimitBytes','supplyTargets','automatic'},
                'First birth requires explicit CPU, memory, root, PG and Runner budget inputs')
        pg,flavor=item['postgresVersion'],item['id'];validate_flavor(flavor)
        require(bool(flavor) and (pg,flavor) not in existing and (pg,'standard') in existing,'Unavailable or duplicate qualification flavor')
        row=deepcopy(existing[(pg,'standard')]);c=row['creation'];vm=c['vm']
        row.pop('compute_sizing', None)  # A fixed v6 trial never inherits the public v5 offer.
        cpu,mem,slot=item['cpuMilli'],item['memoryMiB'],item['memorySlotBytes']
        require(all(type(i) is int for i in (cpu,mem,slot))
                and 250<=cpu<=64000 and cpu%250==0 and 0<mem<=2**31-1 and slot>=8*MIB and slot%(8*MIB)==0
                and (mem*MIB)%slot==0 and 1<=mem*MIB//slot<=512 and
                valid_runner_memory(item['runnerMemoryRequestBytes'], item['runnerMemoryLimitBytes'], mem*MIB),
                'First-birth bounds or Pod resources invalid')
        limits=item['resourceLimits'];budget=item['budget'];targets=item['supplyTargets']
        require(set(limits)==set(vm['resource_limits']) and all(int(i['pages'])==0 for i in limits['huge_pools'])
                and set(budget)==set(c['budget']) and all(type(i) is int and i>0 for i in budget.values())
                and int(limits['memory_max_bytes'])+int(limits['outside_upper_bytes'])<=budget['minimum_guest_memory_bytes']<=mem*MIB
                and budget['bootstrap_buffer_bytes']<=budget['maximum_buffer_bytes'] and
                budget['non_buffer_reserve_bytes']+budget['maximum_buffer_bytes']<=budget['minimum_guest_memory_bytes'],
                'Unreconciled ordinary-page root and shared buffer budget')
        require(len(targets)==1 and set(targets[0])=={'vm_memory_bytes','normal_memory_max_bytes'} and
                int(targets[0]['vm_memory_bytes'])==mem*MIB and targets[0]['normal_memory_max_bytes']==limits['memory_max_bytes']
                and len(item['automatic']['targets'])>=2 and all(int(t['vmMemoryBytes'])==mem*MIB for t in item['automatic']['targets']),
                'First-birth supply must describe the selected exact memory')
        row.update(default_flavor=False,bounds={'min_cpu_milli':cpu,'max_cpu_milli':cpu,'min_memory_mib':mem,'max_memory_mib':mem})
        c.update(flavor_id=flavor,memory_slot_bytes=slot,budget=deepcopy(budget))
        vm.update(protocol_version=6,runtime_contract_version=1,resource_limits=deepcopy(limits),runner_pod_resources={
            'cpu_request_milli':cpu,'cpu_limit_milli':cpu,'memory_request_bytes':item['runnerMemoryRequestBytes'],'memory_limit_bytes':item['runnerMemoryLimitBytes']})
        vm['generic_guest']['supply'].update(targets=deepcopy(targets),automatic=deepcopy(item['automatic']))
        existing[(pg,flavor)]=row;out['releases'].append(row)
    return out
