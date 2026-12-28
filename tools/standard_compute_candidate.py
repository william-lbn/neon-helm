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


def _uint(value, *, positive=False):
    # Host control.Uint64 uses canonical decimal strings on the wire.
    return (type(value) is str and re.fullmatch(r'0|[1-9][0-9]{0,19}', value) is not None
            and int(value) < 1 << 64 and (not positive or value != '0'))


def _pools(rows):
    if type(rows) is not list or len(rows) > 16:
        return False
    previous = 0
    for row in rows:
        if (type(row) is not dict or set(row) != {'page_size_bytes', 'bytes'} or
                not _uint(row['page_size_bytes'], positive=True) or not _uint(row['bytes'])):
            return False
        page, size = int(row['page_size_bytes']), int(row['bytes'])
        if not 4096 <= page < 1 << 63 or page <= previous or page & (page - 1) or size >= 1 << 63 or size % page:
            return False
        previous = page
    return True


def _active_lease(lease, ledger, now):
    from datetime import datetime

    def stamp(value):
        if type(value) is not str or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}(?:\.[0-9]{1,6})?Z', value):
            raise ValueError('Missing Lease timestamp')
        return datetime.fromisoformat(value[:-1] + '+00:00').timestamp()

    spec = lease.get('spec') or {}
    holder = spec.get('holderIdentity')
    duration = spec.get('leaseDurationSeconds')
    transitions = spec.get('leaseTransitions')
    if not (type(holder) is str and re.fullmatch('[!-~]{1,128}', holder) and
            type(duration) is int and 1 <= duration <= 86400 and type(transitions) is int and
            0 <= transitions < 1 << 31 and spec.get('strategy') is None and
            spec.get('preferredHolder') is None and ledger.get('lease_floor') ==
            {'holder_id': holder, 'epoch': str(transitions + 1)}):
        return False
    try:
        acquired, renewed = stamp(spec.get('acquireTime')), stamp(spec.get('renewTime'))
    except ValueError:
        return False
    return acquired <= renewed <= now + 5 and now < renewed + duration


def host_observation(name, namespace, node, lease, ledger, now):
    """Check eligibility, never reserve Node capacity or infer free memory."""
    meta, lm = node['metadata'], lease['metadata']
    binding, profile = ledger.get('binding', {}), ledger.get('profile') or {}
    lease_name = 'neon-dsga-host-' + name
    uid, lease_uid = meta.get('uid'), lm.get('uid')
    owners = lm.get('ownerReferences', [])
    bound = (all(type(x) is str and x for x in (uid, lease_uid)) and
             meta.get('name') == name == binding.get('node_name') and binding.get('node_uid') == uid and
             lease_name == lm.get('name') == binding.get('lease_name') and
             namespace == lm.get('namespace') == binding.get('namespace') and
             binding.get('lease_uid') == lease_uid and not lm.get('deletionTimestamp') and
             len(owners) == 1 and owners[0].get('uid') == uid and owners[0].get('name') == name and
             owners[0].get('kind') == 'Node' and owners[0].get('apiVersion') == 'v1' and
             owners[0].get('controller') is True and lease.get('apiVersion') == 'coordination.k8s.io/v1' and
             lease.get('kind') == 'Lease' and lm.get('annotations', {}).get(
                 'internal.autoscaling.neon.tech/dsga-host-lease-v1') == '1:' + uid + ':' + name)
    conditions = [c.get('status') for c in node['status']['conditions'] if c.get('type') == 'Ready']
    ready = (not node['spec'].get('unschedulable') and not meta.get('deletionTimestamp')
             and conditions == ['True'])
    version = ledger.get('protocol_version')
    cpu = profile.get('cpu_accounting_version', 0)
    memory = profile.get('host_memory_accounting_version', 0)
    reserve = profile.get('system_cpu_millicores')
    scheduler = profile.get('scheduler_name')
    # v12 keeps the v11 CPU contract and requires explicit physical accounting.
    # Never reinterpret an unknown version or a missing v12 pool list as v11.
    supported = (all(type(x) is int for x in (version, cpu, memory)) and cpu == 1 and
                 ((version == 11 and memory == 0 and 'system_huge_pools' not in ledger) or
                  (version == 12 and memory == 1 and _pools(ledger.get('system_huge_pools')))) and
                 _uint(reserve, positive=True) and int(reserve) < 1 << 63 and
                 _uint(ledger.get('outside_bytes')) and type(scheduler) is str and bool(scheduler) and
                 type(profile.get('id')) is str and bool(profile['id']))
    origin = ledger.get('origin')
    original = (type(origin) is str and re.fullmatch('[a-f0-9]{32}', origin) and int(origin, 16) and
                meta.get('annotations', {}).get('internal.autoscaling.neon.tech/dsga-host-origin-v1') == '1:' + origin)
    eligible = bool(bound and ready and supported and original and
                    _uint(ledger.get('sequence'), positive=True) and _active_lease(lease, ledger, now) and
                    _uint(profile.get('vm_overhead_bytes'), positive=True) and
                    _uint(profile.get('pod_overhead_bytes'), positive=True) and
                    all(type(ledger.get(field)) is list and len(ledger[field]) <= 256
                        for field in ('holds', 'placements')))
    # Keep host policy and identity, excluding usage, renewal times and resource
    # versions. Changing reservations or replacing a node invalidates review.
    identity = canonical_sha({key: ledger.get(key) for key in
                              ('protocol_version', 'origin', 'binding', 'profile',
                               'system_huge_pools', 'outside_bytes', 'lease_floor')}) if eligible else None
    return dict(uid=uid, leaseUID=lease_uid, hostProtocol=version, cpuAccounting=cpu,
                systemCPUMillicores=reserve, originalPlacementDomain=bound, ready=ready,
                scheduler=scheduler, hostIdentitySHA256=identity, fixedCPUReady=eligible,
                ordinaryCPUReady=eligible)


def placement_pool(row, observed, labels):
    """Resolve all compatible members in the operator's original placement domain."""
    creation = row['creation']
    vm = creation['vm']
    placement = vm['placement']
    names = placement['allowed_node_names']
    selector = placement['node_selector']
    leases = vm['generic_guest']['supply']['host_leases']
    require(type(names) is list and 0 < len(names) <= 128 and
            len(set(names)) == len(names) == len(leases) and
            {('neon-dsga-host-' + n, creation['namespace']) for n in names} ==
            {(v['name'], v['namespace']) for v in leases}, 'Ambiguous original placement or lease set')
    require(type(selector) is dict and 2 <= len(selector) <= 16 and
            all(type(v) is str for v in selector.values()) and selector.get('kubernetes.io/os') == 'linux' and
            selector.get('kubernetes.io/arch') == vm['architecture'], 'Missing original VM selector')
    members = {}
    for name in sorted(names):
        host = observed[name]
        if (host['fixedCPUReady'] is True and host['scheduler'] == vm['scheduler_name'] and
                labels[name].get('kubernetes.io/hostname') == name and
                all(labels[name].get(k) == v for k, v in selector.items())):
            members[name] = {key: host[key] for key in ('uid', 'leaseUID', 'hostIdentitySHA256')}
    require(len({v['uid'] for v in members.values()}) == len(members) ==
            len({v['leaseUID'] for v in members.values()}), 'Duplicate Node or Lease identity')
    return dict(postgresVersion=creation['postgres_version'], region=row['region'], members=members)


def placement_offer(current, pool):
    """Bind review to the site, runtime and complete pool. No tenant chooses a host."""
    site = {k: current[k] for k in ('clusterUID', 'namespaceUID', 'namespace', 'release', 'revision',
                                    'api', 'worker', 'image', 'publicCatalog', 'serviceAccount', 'apiSecret')}
    return dict(postgresVersion=pool['postgresVersion'], region=pool['region'], eligible=len(pool['members']),
                placementSHA256=canonical_sha({'site': site, 'pool': pool}) if pool['members'] else None)


def resolve_pool(current, request, pools):
    """Project an independently pinned auto request onto the original pilot contract."""
    require('nodes' not in request, 'Conflicting node list and placement approval')
    selected = request['candidate']
    pg = selected['postgresVersion']
    matches = [p for p in pools if p['postgresVersion'] == pg and
               ('region' not in selected or p['region'] == selected['region'])]
    require(type(pg) is int and len(matches) == 1, 'No unique approved region and major')
    pool, = matches
    pin = request['placementSHA256']
    require(pool['members'] and type(pin) is str and pin == placement_offer(current, pool)['placementSHA256'],
            'No eligible Host or approved pool has changed')
    result = {k: v for k, v in request.items() if k != 'placementSHA256'}
    result['nodes'] = {name: {k: v[k] for k in ('uid', 'leaseUID')} for name, v in pool['members'].items()}
    return result
