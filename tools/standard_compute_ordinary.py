"""Prepare a private ordinary-page trial from the original VM5 release."""
from copy import deepcopy
from hashlib import sha256
import json
import re

from standard_cache_capacity import GRANULE
from standard_compute_profiles import MIB, identity
from standard_compute_sizing import _bounds, _bytes, _keys, _positive, _runner, _targets
from standard_guest_successor import native
from standard_release_profile import encode, pinned, require, require_document


REQUEST = 'neon-shared-ordinary-compute-pilot/v1'
CONTRACT = 'neon-ordinary-compute-pilot/v1'
COMMITTED_REQUEST = 'neon-shared-ordinary-compute-pilot/v2'
COMMITTED_CONTRACT = 'neon-ordinary-compute-pilot/v2'
SITE = ('clusterUID', 'namespaceUID', 'revision', 'namespace', 'release', 'image',
        'api', 'worker', 'publicCatalog', 'apiSecret', 'serviceAccount')
OWNER = ('actor', 'ownerKeyID', 'organization', 'project', 'projectName', 'requestKey', 'expiresUnix')


def _budgets(row, sizes):
    c = row['creation']
    vm = c['vm']
    budget, limits = c['budget'], vm['resource_limits']
    guest = vm['generic_guest']
    supply = guest['supply']
    slot = _positive(c['memory_slot_bytes'])
    minimum = sizes[0] * MIB
    outside = _bytes(limits['outside_upper_bytes'])
    require(slot % (8*MIB) == 0 and sizes[-1]*MIB // slot <= 512 and
            budget['minimum_guest_memory_bytes'] == minimum and
            _bytes(limits['system_memory_max_bytes']) <= outside,
            'Slot, minimum guest or outside budget differs')
    birth = native(row)
    split, = (p['policy'] for p in guest['policy_templates']['templates'] if p['asset'] == 'dsga-normal-split.json')
    partition = _bytes(split['private_memory_max_bytes']) + _bytes(split['initial_arrays_memory_max_bytes'])
    start, maximum = _positive(birth['startup_buffers']), _positive(birth['max_buffers'])
    require(birth['pg_major'] == c['postgres_version'] and
            start * 8192 == budget['bootstrap_buffer_bytes'] and maximum * 8192 == budget['maximum_buffer_bytes'] and
            _positive(budget['non_buffer_reserve_bytes']) + maximum * 8192 <= minimum and
            (minimum - budget['non_buffer_reserve_bytes']) // 1024 < 1 << 31,
            'Original native PG buffers and private reserve disagree')
    # Any target may be selected as the first one. selectBirthTargets changes
    # the normal ceiling, but the frozen minimum guest budget does not move.
    before = start
    for index, (target, policy) in enumerate(zip(supply['targets'], supply['automatic']['targets'], strict=True)):
        buffers = _positive(policy['buffers'])
        normal = _bytes(target['normal_memory_max_bytes'])
        require(normal % GRANULE == 0 and before <= buffers <= maximum and (index or buffers == start) and
                max(partition, buffers*8192) <= normal <= minimum - outside,
                'A target cannot start within the frozen ordinary-page budget')
        before = buffers


def trial_contract(version):
    require(version in (REQUEST, COMMITTED_REQUEST), 'Unknown ordinary qualification contract')
    return COMMITTED_CONTRACT if version == COMMITTED_REQUEST else CONTRACT


def ordinary_row(original, offer, selection, *, contract=CONTRACT):
    """Return a copy with only the reviewed resource fields projected."""
    _keys(offer, 'postgresVersion region bounds default_bounds runner_floor runner_ceiling '
                 'non_buffer_reserve_bytes outside_upper_bytes targets')
    require(contract in (CONTRACT, COMMITTED_CONTRACT), 'Unknown private CPU contract')
    committed = contract == COMMITTED_CONTRACT
    row = deepcopy(original)
    c = row['creation']
    vm = c['vm']
    guest = vm['generic_guest']
    supply = guest['supply']
    require(identity(row) == (_positive(offer['postgresVersion']), 'standard') and row['region'] == offer['region']
            and c['native_bootstrap_version'] == 3 and guest['protocol_version'] == 2
            and guest['policy_templates']['protocol_version'] == 1
            and not vm.get('runtime_contract_version'), 'Original ordinary runtime differs')
    row.pop('compute_sizing', None)
    _targets(row)
    lo, hi, low, high = _bounds(offer['bounds'])
    items = offer['targets']
    require((committed or lo < hi) and low < high and type(items) is list and 2 <= len(items) <= 32,
            'Private sizing needs an eligible CPU envelope and explicit memory tiers')
    targets, policy = [], []
    for item in items:
        _keys(item, 'vm_memory_bytes normal_memory_max_bytes buffers')
        targets.append({name: item[name] for name in ('vm_memory_bytes', 'normal_memory_max_bytes')})
        policy.append(dict(vmMemoryBytes=item['vm_memory_bytes'], buffers=_positive(item['buffers'])))
    top = _runner(offer['runner_ceiling'], hi, high)
    floor = _runner(offer['runner_floor'], lo, low)
    # The absolute extra request is largest relative to the smallest selection.
    require(all(a <= b for a, b in zip(floor, top)) and top[0] - (hi-lo) <= 4*lo,
            'Runner projection cannot cover both ends')
    row['bounds'] = deepcopy(offer['bounds'])
    vm['runner_pod_resources'] = deepcopy(offer['runner_ceiling'])
    vm['resource_limits'].update(memory_max_bytes=targets[0]['normal_memory_max_bytes'],
                                 outside_upper_bytes=offer['outside_upper_bytes'])
    c['budget'].update(minimum_guest_memory_bytes=low*MIB,
                       non_buffer_reserve_bytes=_positive(offer['non_buffer_reserve_bytes']))
    supply['targets'] = targets
    supply['automatic'].update(targets=policy, minimumVMMemoryBytes=str(low*MIB), maximumVMMemoryBytes=str(high*MIB))
    sizes = _targets(row)
    require((sizes[0], sizes[-1]) == (low, high), 'Birth targets do not cover the envelope')
    _budgets(row, sizes)
    for choice in (offer['default_bounds'], selection):
        a, b, m, n = _bounds(choice)
        require(lo <= a <= b <= hi and m in sizes and n in sizes, 'Selection outside private sizing')
    row['compute_sizing'] = {k: deepcopy(offer[k]) for k in ('default_bounds', 'runner_floor')}
    if committed:
        # Only a fresh, single-value measurement. The site cannot grant an
        # automatic CPU range via a private request or upgrade a running VM.
        # RuntimeMaximumMillicores is the common VM protocol limit.
        require(top[0] == top[1] <= 64000 and floor[0] == floor[1] and
                (lo < hi or top[0] == floor[0]) and
                not ({'private_prewarm', 'runner_envelope', 'runtime_contract_version'} & vm.keys()) and
                _bytes(vm['resource_limits']['system_memory_max_bytes']) < _bytes(offer['outside_upper_bytes']),
                'VM6 requires guaranteed CPU and an ordinary Guest with outside headroom')
        for choice in (offer['default_bounds'], selection):
            left, right, _, _ = _bounds(choice)
            require(left == right, 'A private VM6 trial cannot grant a CPU interval')
        vm.update(protocol_version=6, runtime_contract_version=1)
    require(committed or any(row[k] != original.get(k) for k in ('bounds', 'compute_sizing')) or
            c['budget'] != original['creation']['budget'] or
            any(vm[k] != original['creation']['vm'][k] for k in ('resource_limits', 'runner_pod_resources')) or
            targets != original['creation']['vm']['generic_guest']['supply']['targets'] or
            policy != original['creation']['vm']['generic_guest']['supply']['automatic']['targets'],
            'Selection and placement alone are not a new qualification')
    return row


def _placement(row, approved, observed):
    c = row['creation']
    vm = c['vm']
    supply = vm['generic_guest']['supply']
    allowed = vm['placement']['allowed_node_names']
    leases = supply['host_leases']
    names = sorted(approved)
    require(type(approved) is dict and 0 < len(names) <= 128 and set(names) <= set(allowed)
            and len(set(allowed)) == len(allowed) == len(leases), 'Unknown or repeated placement')
    original = {x['name']: x for x in leases}
    require(len(original) == len(allowed), 'Ambiguous Host Lease')
    chosen = []
    for node in names:
        host = observed.get(node, {})
        lease = original.get('neon-dsga-host-' + node)
        require(host.get('ordinaryCPUReady') is True and host['scheduler'] == vm['scheduler_name'] and
                approved[node] == {k: host[k] for k in ('uid', 'leaseUID')} and
                lease and lease['namespace'] == c['namespace'], 'Original Host placement or UID changed')
        chosen.append(lease)
    vm['placement']['allowed_node_names'] = names
    supply['host_leases'] = chosen
    return names


def verify_pilot_source(control, control_tree, commit, tree, parent):
    """The standalone command can now be built from the exact API checkout.

    Earlier releases added the command in a direct child. Keep its real parent
    in both layouts. A matching tree alone cannot promote an unrelated commit.
    """
    require(all(pinned(v, 40) for v in (control, commit, tree, parent)) and parent != commit,
            'Missing or invalid pilot source identity')
    if commit == control:
        require(tree == control_tree, 'Integrated pilot and control trees differ')
    else:
        require(parent == control, 'Pilot is not a direct child of the deployed control source')


def verify_carrier(lock, request, material):
    """Match the signed command, source ancestry and running API carrier."""
    pilot = lock['qualifiedComputePilot']
    control = lock['controlPlaneCommit']
    source = lock['dualFlavorRelease']['source']
    verify_pilot_source(control, source.get('controlPlaneTree'), pilot['source'],
                        pilot['sourceTree'], pilot['sourceParent'])
    require(control == source['controlPlaneCommit'] and pilot == lock['controlRelease']['qualifiedComputePilot'] and
            pilot['sourceParent'] == material['source_parent'] and
            pilot['source'] == material['source_commit'] and pilot['sourceTree'] == material['source_tree'] and
            pilot['harborReceiptSHA256'] == request['pilotMaterialSHA256'] and
            pilot['image'].split('@')[-1] == material['image'].split('@')[-1] and
            material['base_manifest'] == request['site']['image'].split('@')[-1],
            'Pilot command or API source does not match the reviewed release')


def _chart_inputs(current, credential, image):
    """Match the pilot chart before looking up the private credential."""
    _keys(credential, 'name uid')
    for name in (credential['name'], current['apiSecret'], current['serviceAccount'], current['namespace']):
        require(type(name) is str and len(name) <= 63 and re.fullmatch(r'[a-z0-9](?:[-a-z0-9]*[a-z0-9])?', name),
                'Compute pilot chart requires a DNS label of at most 63 characters')
    require(type(credential['uid']) is str and credential['uid'] and
            credential['name'] not in (current['apiSecret'], current['publicCatalog']['name']),
            'Dedicated credential required')
    require(type(image) is str and re.fullmatch(r'[a-z0-9][a-z0-9./:_-]*@sha256:[a-f0-9]{64}', image),
            'Compute pilot chart requires a digest-pinned image')


def values(current, raw, request, now):
    """The caller must independently pin the request, release and publication receipt."""
    _keys(request, 'apiVersion site candidate selection nodes pilotImage pilotMaterialSHA256 sourceLockSHA256 '
                   'credentialSecret ' + ' '.join(OWNER))
    version = trial_contract(request['apiVersion'])
    require(current['createEnabled'] is True and
            request['site'] == {k: current[k] for k in SITE} and
            pinned(request['sourceLockSHA256']) and pinned(request['pilotMaterialSHA256']) and
            sha256(raw).hexdigest() == current['publicCatalog']['sha256'], 'Approved public site differs')
    cred = request['credentialSecret']
    _chart_inputs(current, cred, request['pilotImage'])
    require(re.fullmatch('pilot-[0-9a-f]{32}', request['requestKey']) and
            type(request['expiresUnix']) is int and now < request['expiresUnix'] <= now + 86400,
            'Bounded request window required')
    require(all(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,100}', request[k]) for k in ('actor', 'ownerKeyID', 'organization'))
            and re.fullmatch(r'[A-Za-z][A-Za-z0-9 _.-]{0,63}', request['projectName'])
            and request['projectName'] == request['projectName'].strip(), 'Invalid qualification owner or name')
    scope = 'POST:/organizations/' + request['organization'] + '/projects'
    key = '\0'.join((request['actor'], scope, request['requestKey'])).encode()
    require(request['project'] == 'prj_' + sha256(key).hexdigest()[:16], 'Qualification project differs')
    base = json.loads(raw, object_pairs_hook=require_document)
    rows = base['releases']
    offer = request['candidate']
    matches = [i for i, row in enumerate(rows) if identity(row) == (offer['postgresVersion'], 'standard')
               and row['region'] == offer['region'] and row['creation']['namespace'] == current['namespace']]
    require(base['protocol_version'] == 3 and len(matches) == 1, 'Expected exactly one original standard row')
    slot, = matches
    rows[slot] = row = ordinary_row(rows[slot], offer, request['selection'], contract=version)
    selected = _placement(row, request['nodes'], current['nodes'])
    candidate = encode(base)
    contract = {k: current[k] for k in ('release', 'namespace', 'api', 'worker', 'image', 'publicCatalog')}
    contract.update({k: request[k] for k in OWNER}, apiVersion=version, candidateSHA256=sha256(candidate).hexdigest(),
                    flavor='standard', postgresVersion=offer['postgresVersion'], region=row['region'],
                    bounds=request['selection'], nodes=selected)
    require(len(raw) <= 1 << 20 and len(encode(contract)) <= 32 << 10 and
            len(encode(contract)) + len(candidate) <= 1 << 20, 'Private Pilot input exceeds the command or ConfigMap limit')
    return dict(contract=contract, candidateJSON=candidate.decode(), image=request['pilotImage'],
                apiSecret=current['apiSecret'], serviceAccount=current['serviceAccount'], credentialsSecret=cred['name'])
