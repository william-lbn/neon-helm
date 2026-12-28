"""Project independently qualified ordinary v5 offers for new standard installations."""
from copy import deepcopy
from hashlib import sha256
import re

from standard_compute_profiles import MIB, canonical_sha, identity, valid_runner_memory
from standard_release_profile import document, encode, pinned, require


APPROVAL = 'docs/standard/releases/compute-sizing.json'
TEMPLATE = 'profiles/standard-site/runtime-catalog-template.json'
PROOF = 'compute/sizing.json'
QUANTUM = 250  # Public CPU granularity in dsgaProjectPolicy.containsCompute.


def _keys(value, fields):
    require(type(value) is dict and set(value) == set(fields.split()), 'Unexpected sizing fields')


def _positive(value):
    require(type(value) is int and value > 0, 'Positive integer required')
    return value


def _bytes(value):
    require(type(value) is str and re.fullmatch('[1-9][0-9]*', value), 'Expected exact decimal bytes')
    return int(value)


def _bounds(value):
    _keys(value, 'min_cpu_milli max_cpu_milli min_memory_mib max_memory_mib')
    a, b, c, d = (_positive(value[k]) for k in ('min_cpu_milli', 'max_cpu_milli', 'min_memory_mib', 'max_memory_mib'))
    require(a <= b < 1 << 31 and not a % QUANTUM and not b % QUANTUM and c <= d < 1 << 31,
            'Invalid compute bounds')
    return a, b, c, d


def _runner(pod, cpu, memory):
    _keys(pod, 'cpu_request_milli cpu_limit_milli memory_request_bytes memory_limit_bytes')
    request, limit = _positive(pod['cpu_request_milli']), _positive(pod['cpu_limit_milli'])
    require(cpu <= request <= limit <= cpu * 4 and
            valid_runner_memory(pod['memory_request_bytes'], pod['memory_limit_bytes'], memory * MIB),
            'Runner budget cannot cover the selected maximum')
    return request, limit, pod['memory_request_bytes']


def _targets(row):
    c = row['creation']
    vm = c['vm']
    supply = vm['generic_guest']['supply']
    limits = vm['resource_limits']
    require(row['default_flavor'] is True and c['flavor_id'] == 'standard' and c['retained_catalog'] is True
            and 'compute_sizing' not in row and _positive(vm['protocol_version']) == 5 and 'compact_boot' not in vm
            and _positive(supply['protocol_version']) == 1 and _positive(supply['qualified_birth_version']) == 1
            and 'cache_allocation' not in supply and 'huge_pool_ceiling' not in supply
            and type(limits['huge_pools']) is list and limits['huge_pools']
            and all(p['pages'] == '0' and _bytes(p['page_size_kb']) for p in limits['huge_pools']),
            'Expected ordinary qualified v5')
    slot = _positive(c['memory_slot_bytes'])
    sizes = []
    for target in supply['targets']:
        _keys(target, 'vm_memory_bytes normal_memory_max_bytes')
        size = _bytes(target['vm_memory_bytes'])
        require(size % slot == size % MIB == 0 and
                _bytes(target['normal_memory_max_bytes']) + _bytes(limits['outside_upper_bytes']) <= size,
                'Unrepresentable guest supply')
        sizes.append(size // MIB)
    policy = supply['automatic']['targets']
    require(len(sizes) >= 2 and sizes == sorted(set(sizes)) and
            all(type(p.get('buffers')) is int and p['buffers'] > 0 for p in policy) and
            [_bytes(p['vmMemoryBytes']) for p in policy] == [m * MIB for m in sizes] and
            supply['targets'][0]['normal_memory_max_bytes'] == limits['memory_max_bytes'] and
            _positive(c['budget']['minimum_guest_memory_bytes']) <= sizes[0] * MIB,
            'Original birth and automatic tiers differ')
    return sizes


def _project(row, offer, proofs):
    _keys(offer, 'postgresVersion bounds default_bounds runner_floor cases')
    sizes = _targets(row)
    lo, hi, low, high = _bounds(offer['bounds'])
    original, cap, first, last = _bounds(row['bounds'])
    require(lo < hi and lo <= original and hi == cap and (low, high) == (first, last) == (sizes[0], sizes[-1]),
            'Do not replace the existing ceiling or invent memory targets')
    top = _runner(row['creation']['vm']['runner_pod_resources'], hi, high)
    floor = _runner(offer['runner_floor'], lo, low)
    require(all(a <= b for a, b in zip(floor, top)), 'Runner floor exceeds the release')
    default = _bounds(offer['default_bounds'])
    cases = offer['cases']
    # Count the closed intervals before iterating. Missing interior choices must fail.
    n, m = (hi-lo)//QUANTUM + 1, len(sizes)
    require(type(cases) is list and len(cases) == (n*(n+1)//2) * (m*(m+1)//2), 'Incomplete qualification matrix')
    choices = set()
    for case in cases:
        _keys(case, 'bounds runner evidenceSHA256')
        choice = _bounds(case['bounds'])
        left, right, a, b = choice
        proof = case['evidenceSHA256']
        require(lo <= left <= right <= hi and a in sizes and b in sizes and choice not in choices and
                pinned(proof), 'Unknown or repeated selection')
        # Same integer projection as the control plane. Verify the qualified result for every pair.
        request = max(floor[0], top[0] - (hi-right))
        burst = (top[1]*right + hi-1)//hi
        expected = (request, max(request, floor[1], burst), max(floor[2], top[2] - (high-b)*MIB))
        require(_runner(case['runner'], right, b) == expected, 'Qualified Runner differs from the projection')
        choices.add(choice)
        # A single frozen plan may qualify several intervals. They still need
        # separate, explicit attestations in the approved original receipt.
        claim = dict(postgresVersion=offer['postgresVersion'], bounds=case['bounds'], runner=case['runner'],
                     runner_floor=offer['runner_floor'], envelope=offer['bounds'], default_bounds=offer['default_bounds'])
        group = proofs.setdefault(proof, [])
        require(not group or (group[0]['postgresVersion'], group[0]['runner']) ==
                (claim['postgresVersion'], claim['runner']), 'One frozen plan cannot change runtime or Runner')
        group.append(claim)
    require(default in choices, 'Default has no qualification')
    projected = deepcopy(row)
    projected['bounds'] = deepcopy(offer['bounds'])
    projected['compute_sizing'] = {k: deepcopy(offer[k]) for k in ('default_bounds', 'runner_floor')}
    return projected


def project(template, approval, *, commit, tree, image, template_sha):
    """Inputs are from a reviewed release. Site settings never supply tiers, nodes or private paths."""
    _keys(approval, 'apiVersion controlPlaneCommit controlPlaneTree apiWorkerImage templateSHA256 profiles')
    require(approval['apiVersion'] == 'neon-standard-compute-sizing/v1' and
            pinned(commit, 40) and pinned(tree, 40) and pinned(template_sha) and
            re.fullmatch(r'[^\s@]+@sha256:[a-f0-9]{64}', image) and
            (approval['controlPlaneCommit'], approval['controlPlaneTree'], approval['apiWorkerImage'],
             approval['templateSHA256']) == (commit, tree, image, template_sha), 'Sizing source differs')
    offers = approval['profiles']
    require(type(offers) is list and offers and template['protocol_version'] == 3, 'No qualified profiles')
    result = deepcopy(template)
    positions = {identity(r): i for i, r in enumerate(template['releases'])}
    require(len(positions) == len(template['releases']) and
            all('compute_sizing' not in row for row in template['releases']), 'Ambiguous original catalog')
    proofs = {}
    for offer in offers:
        key = _positive(offer['postgresVersion']), 'standard'
        require(key in positions, 'Duplicate or unknown standard runtime')
        pos = positions.pop(key)
        result['releases'][pos] = _project(template['releases'][pos], offer, proofs)
    return result, proofs


def _verify_group(record, claims, source, load):
    """Bind the exact requested vectors to one independently reviewed operation."""
    require(record.get('status') == 'QUALIFIED' and all(record.get(k) == v for k, v in source.items()),
            'Private qualification belongs to another release')
    originals = record['evidence']
    _keys(originals, 'plan vm pod node birth qualification runner policy')
    require(all(pinned(pin) for pin in originals.values()) and len(set(originals.values())) == len(originals),
            'Ambiguous qualification originals')
    data = {role: load(pin) for role, pin in originals.items()}
    plan = data['plan']
    operation = plan['operation_uuid']
    require(type(operation) is str and re.fullmatch('[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', operation)
            and pinned(operation.replace('-', ''), 32) and operation == record.get('operationUUID')
            and plan['flavor_id'] == 'standard' and _positive(plan['vm']['protocol_version']) == 5,
            'Wrong frozen creation operation')
    policy = data['policy']
    require(policy.get('apiVersion') == 'neon-standard-compute-coverage/v1' and policy.get('status') == 'QUALIFIED'
            and policy.get('operationUUID') == operation and all(policy.get(k) == v for k, v in source.items())
            and policy.get('evidence') == {k: v for k, v in originals.items() if k != 'policy'},
            'Coverage is not bound to the original operation and source')
    coverage = policy['coverage']
    # Every claimed combination, including the floor and default, must occur
    # exactly once. Neither endpoints nor a shared Runner imply coverage.
    require(type(coverage) is list and len(coverage) == len(claims) > 0 and
            sorted(map(canonical_sha, coverage)) == sorted(map(canonical_sha, claims)),
            'Explicitly qualified vectors differ')
    require(all(_positive(plan['postgres_version']) == c['postgresVersion'] and
                canonical_sha(plan['vm']['runner_pod_resources']) == canonical_sha(c['runner']) for c in claims),
            'Frozen creation plan differs')
    return operation


def prepare(helm, root, base, evidence, foundations, expected, release, commit, tree, image):
    """The operator pin and a reviewed Git blob must refer to the same public approval."""
    require(pinned(expected), 'Pin the independently approved sizing manifest')
    data, raw = document(helm / APPROVAL, expected)
    require(base.git(helm, 'show', 'HEAD:' + APPROVAL) == raw == encode(data), 'Uncommitted sizing approval')
    template_sha = release['profileSHA256'][TEMPLATE]
    template, _ = document(root / TEMPLATE, template_sha)
    projected, proofs = project(template, data, commit=commit, tree=tree, image=image, template_sha=template_sha)
    # Each original qualification dossier is private. Only its reviewed digest enters the public package.
    directory = foundations / 'compute-sizing'
    source = dict(controlPlaneCommit=commit, controlPlaneTree=tree, apiWorkerImage=image, templateSHA256=template_sha)

    def load(digest):
        path = directory / (digest + '.json')
        require(path.resolve(strict=True) == directory.resolve(strict=True) / path.name,
                'Private qualification alias')
        return document(path, digest)[0]

    seen = set()
    for digest, claims in proofs.items():
        record = load(digest)
        operation = _verify_group(record, claims, source, load)
        unique = {operation} | {record['evidence'][k] for k in ('plan', 'vm', 'pod', 'birth', 'runner')}
        require(seen.isdisjoint(unique), 'Originals cannot be split across different proofs')
        seen.update(unique)
    require(evidence.read(PROOF, helm / APPROVAL, expected) == data, 'Changed sizing approval')
    return {'approvalSHA256': expected, 'catalogSHA256': canonical_sha(projected)}


def activated(root, lock, template, template_sha):
    descriptor = lock.get('controlRelease', {})
    if 'computeSizing' not in descriptor:
        return template
    binding = descriptor['computeSizing']
    _keys(binding, 'approvalSHA256 catalogSHA256')
    expected = binding['approvalSHA256']
    release = lock['dualFlavorRelease']
    source = release['source']
    image = release['workloadImages']['apiWorker']
    commit = lock['controlPlaneCommit']
    path = 'docs/standard/evidence/site-control-' + commit[:12] + '/' + PROOF
    require(pinned(expected) and descriptor['evidenceSHA256'][PROOF] == release['evidenceSHA256'][path] == expected and
            lock['helmCommit'] == descriptor['helmCommit'] and
            source['controlPlaneCommit'] == descriptor['controlPlaneCommit'] == commit and
            source['workloadCommits']['apiWorker'] == commit and
            source['controlPlaneTree'] == descriptor['controlInputs']['controlTree'] and
            descriptor['workloadImages']['apiWorker'] == image and
            release['profileSHA256'][TEMPLATE] == template_sha, 'Sizing lock differs')
    control = 'profiles/standard-site/values/control.json'
    require(document(root / control, release['profileSHA256'][control])[0]['api']['image']['reference'] == image,
            'Installed API pin differs from the approval')
    approved, raw = document(root / path, expected)
    require(document(root / APPROVAL, expected)[1] == raw, 'Sizing approval differs')
    catalog, _ = project(template, approved, commit=commit, tree=source['controlPlaneTree'],
                         image=image, template_sha=template_sha)
    require(canonical_sha(catalog) == binding['catalogSHA256'], 'Sizing projection differs')
    return catalog


def fresh_catalog(profile, name, settings, qualification):
    root = profile.parents[1]
    source = root / 'standard-source-lock.json'
    template, raw = document(profile / name)
    require(not any(k in settings for k in ('computeSizing', 'compute_sizing', 'runner_floor', 'default_bounds'))
            and all('compute_sizing' not in row for row in template['releases']), 'Untrusted sizing override')
    if not source.exists():
        return template
    lock, _ = document(source)
    effective = activated(root, lock, template, sha256(raw).hexdigest())
    if 'computeSizing' in lock.get('controlRelease', {}):
        require(name == 'runtime-catalog-template.json' and qualification is None,
                'Do not mix a sizing release and a qualification request')
        if settings.get('computeProfiles'):
            # A legacy pool covers only the original, unsized catalog.
            from standard_compute_promotion import CHOICES, MODE
            binding = lock.get('qualifiedComputeProfiles', {})
            require(binding.get('apiVersion') in (MODE, CHOICES) and
                    binding.get('effectiveCatalogSHA256') == canonical_sha(effective),
                    'Profile pool does not cover the active sizing approval')
    return effective
