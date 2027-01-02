"""Project verified ordinary-page v5 choices and v6 CPU ranges for standard sites."""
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


COMMITTED = 'neon-standard-compute-sizing/v2'
LEGACY = 'neon-standard-compute-sizing/v1'


def _cpu_steps(grid, bounds):
    # Keep the runtime protocol quantum. The offered step and its endpoints
    # come from this release, never from a site, node or UI default.
    _keys(grid, 'step_millicores qualified_millicores valid_for_seconds')
    lo, hi, _, _ = _bounds(bounds)
    step = _positive(grid['step_millicores'])
    cpus = grid['qualified_millicores']
    require(_positive(grid['valid_for_seconds']) < 1 << 63 and lo < hi <= 64000
            and not step % QUANTUM and not lo % step and not hi % step
            and type(cpus) is list and all(type(n) is int for n in cpus)
            and cpus == list(range(lo, hi + 1, step)), 'Incomplete or irregular CPU qualification')
    return tuple(cpus)


def _committed(row, profile, proofs):
    """Every interval needs explicit coverage and a real fixed birth at its ceiling."""
    from standard_compute_ordinary import ordinary_row, COMMITTED_CONTRACT

    _keys(profile, 'postgresVersion candidate automatic_cpu cases')
    offer = profile['candidate']
    grid = profile['automatic_cpu']
    cpus = _cpu_steps(grid, offer['bounds'])
    selected = offer['default_bounds']
    projected = ordinary_row(row, offer, selected, contract=COMMITTED_CONTRACT)
    pg = _positive(profile['postgresVersion'])
    require(pg == offer['postgresVersion'], 'Inconsistent runtime')
    # A portable row can only use data points read by the fixed VM verifier.
    lo, hi, low, high = _bounds(offer['bounds'])
    floor = _runner(offer['runner_floor'], lo, low)
    top = _runner(offer['runner_ceiling'], hi, high)
    require(floor[0] == lo and top[0] == hi, 'Unverified Runner CPU overhead')
    targets = projected['creation']['vm']['generic_guest']['supply']['targets']
    sizes = tuple(_bytes(t['vm_memory_bytes']) // MIB for t in targets)
    n, m = len(cpus), len(sizes)
    cases = profile['cases']
    require(type(cases) is list and len(cases) == n*(n+1)*m*(m+1)//4, 'Incomplete CPU and memory intervals')
    seen, cells = set(), {}
    for case in cases:
        _keys(case, 'bounds runner evidenceSHA256')
        choice = _bounds(case['bounds'])
        left, right, start, end = choice
        proof = case['evidenceSHA256']
        cell = right, end
        require(choice not in seen and left in cpus and right in cpus and start in sizes and end in sizes
                and pinned(proof), 'Repeated or unqualified resource choice')
        # Same reservation as projectRunner. One original can cover several
        # smaller minima only if the independent coverage document enumerates them.
        expected = (right, right, max(floor[2], top[2] - (high-end)*MIB))
        require(_runner(case['runner'], right, end) == expected, 'VM6 reservation differs')
        if cell not in cells:
            require(proof not in proofs, 'A fixed birth cannot establish a different ceiling')
            cells[cell] = proof
            proofs[proof] = []
        require(cells[cell] == proof, 'Inconsistent origins for a fixed ceiling')
        seen.add(choice)
        proofs[proof].append(dict(postgresVersion=pg, bounds=case['bounds'], runner=case['runner'],
                                  candidateSHA256=canonical_sha(offer), automatic_cpu=grid))
    require(_bounds(selected) in seen and len(cells) == n*m, 'Default or fixed birth missing')
    projected['compute_sizing']['automatic_cpu'] = deepcopy(grid)
    return projected


def _pinned_pilot(approval, lock):
    from standard_compute_compact import image

    pilot = lock['qualifiedComputePilot']
    require(pilot == lock['controlRelease']['qualifiedComputePilot']
            and pilot['source'] == approval['controlPlaneCommit']
            and pilot['sourceTree'] == approval['controlPlaneTree']
            and image(pilot['image'])[1] == image(approval['pilotImage'])[1],
            'Pilot source, tree or image differs from the CPU qualification')


def _committed_groups(helm, control, base, template, approval, proofs, source, original):
    from pathlib import Path
    from tempfile import TemporaryDirectory
    import os
    import subprocess

    from standard_compute_promotion import check_unique

    require(control is not None, 'Control source required for VM6 evidence')
    tool = 'tools/compute-profile-proof/main.go'
    api = control.resolve(strict=True) / 'api'
    reader = (helm / tool).resolve(strict=True)
    require(reader == helm.resolve(strict=True) / tool and reader.read_bytes() == base.git(helm, 'show', 'HEAD:' + tool)
            and base.text(control, 'rev-parse', 'HEAD') == source['controlPlaneCommit']
            and base.text(control, 'rev-parse', 'HEAD^{tree}') == source['controlPlaneTree']
            and not base.text(control, 'status', '--porcelain', '--untracked-files=all'),
            'Different CPU proof reader or control source')
    observed = set()
    # Reuse the same Go parser as fixed qualification. The subprocess decodes
    # immutable captures on stdin and opens no socket or live cluster client.
    with TemporaryDirectory() as wd:
        verifier = Path(wd) / 'compute-profile-proof'
        env = dict(os.environ, GOWORK='off', GOFLAGS='-p=2', GOPROXY='off', GONOPROXY='none',
                   GOSUMDB='off', GOTOOLCHAIN='local', GOMAXPROCS='2')
        subprocess.run(['go', 'build', '-mod=readonly', '-o', verifier, reader],
                       cwd=api, env=env, check=True, timeout=600)
        for pin, claims in proofs.items():
            record, _ = original(pin)
            tags = _verify_committed(record, claims, source, template, approval, original, verifier, env)
            check_unique(observed, tags)


def _verify_committed(record, claims, source, template, approval, original, verifier, env):
    import json
    import subprocess
    from standard_compute_acceptance import verify_receipts
    from standard_compute_ordinary import COMMITTED_CONTRACT, ordinary_row
    from standard_compute_promotion import check_outcome, check_facts, image, relocate
    from standard_release_profile import PLACEHOLDER, require_document
    from standard_b3_release import bind_wiring

    require(claims and record.get('status') == 'QUALIFIED'
            and all(record.get(k) == v for k, v in source.items()), 'Wrong CPU proof release')
    links = record['evidence']
    _keys(links, 'plan vm pod node birth qualification cpu policy public values accepted payload operation sql')
    require(all(pinned(v) for v in links.values()) and len(set(links.values())) == len(links),
            'Incomplete or reused CPU proof')
    docs = {k: original(v) for k, v in links.items()}
    data = {k: v[0] for k, v in docs.items()}
    plan, site, values = data['plan'], data['public'], data['values']
    contract, policy = values['contract'], data['policy']
    operation = plan['operation_uuid']
    nonce = record['nonce']
    require(pinned(nonce, 32) and type(operation) is str and
            re.fullmatch('[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', operation) and
            pinned(operation.replace('-', ''), 32) and record['operationUUID'] == operation and
            policy['apiVersion'] == 'neon-standard-compute-coverage/v2' and
            policy['operationUUID'] == operation and policy['nonce'] == nonce and policy['status'] == 'QUALIFIED'
            and all(policy[k] == v for k, v in source.items())
            and policy['evidence'] == {k: v for k, v in links.items() if k != 'policy'}
            and type(policy['coverage']) is list
            and sorted(map(canonical_sha, policy['coverage'])) == sorted(map(canonical_sha, claims)),
            'CPU approval does not cover these exact intervals and original measurements')
    pg = claims[0]['postgresVersion']
    profile, = [p for p in approval['profiles'] if p['postgresVersion'] == pg]
    offer = profile['candidate']
    require(canonical_sha(site) == approval['qualificationCatalogSHA256'] and
            links['public'] == contract['publicCatalog']['sha256'] and contract['apiVersion'] == COMMITTED_CONTRACT
            and image(contract['image'])[1] == image(source['apiWorkerImage'])[1]
            and image(values['image'])[1] == image(approval['pilotImage'])[1],
            'CPU evidence used another catalog or deployment')
    baseline, = [r for r in template['releases'] if identity(r) == (pg, 'standard')]
    installed, = [r for r in site['releases'] if identity(r) == (pg, 'standard')]
    prefix = image(installed['creation']['image'])[0].rsplit('/', 1)[0] + '/'
    expected = bind_wiring(relocate(baseline, PLACEHOLDER, prefix), installed)
    require(canonical_sha(expected) == canonical_sha(installed), 'Unrelated public release')
    shape = contract['bounds']
    cpu, limit, memory, end = _bounds(shape)
    require(cpu == limit and memory == end and
            all((_bounds(c['bounds'])[1], _bounds(c['bounds'])[3]) == (cpu, memory) for c in claims)
            and sum(c['bounds'] == shape for c in claims) == 1
            and all(_positive(data['payload'][k]) == n for k, n in shape.items())
            and 'automatic_cpu' not in plan and _positive(plan['vm']['protocol_version']) == 6
            and _positive(plan['vm']['runtime_contract_version']) == 1
            and canonical_sha(plan['vm']['runner_pod_resources']) == canonical_sha(claims[0]['runner']),
            'An interval requires its own fixed upper CPU and memory observation')
    trial = ordinary_row(installed, dict(offer, region=installed['region']), shape, contract=COMMITTED_CONTRACT)
    _accepted_candidate(site, trial, values)
    require(data['node']['metadata']['name'] == data['pod']['spec']['nodeName']
            and data['pod']['spec']['nodeName'] in contract['nodes'], 'Original VM outside the verified pool')
    entry = dict(id='standard', postgresVersion=pg)
    check_outcome(entry, contract, plan, docs['plan'][1], data['accepted'], data['payload'],
                  data['operation'], data['sql'])
    verify_receipts(contract, data['accepted'], data['payload'], data['operation'], data['sql'],
                    data['vm'], data['pod'], ordinary=True)
    inputs = dict(nonce=nonce, **{k: data[k] for k in ('vm', 'pod', 'node', 'birth', 'qualification', 'cpu')})
    raw = subprocess.check_output([verifier], input=encode(inputs), env=env, timeout=60)
    facts = json.loads(raw, object_pairs_hook=require_document)
    # Derive the frozen limits from the approved trial. Never let a plan
    # supply its own expected carriers, memory ceilings or bootstrap budget.
    fixed = _fixed_row(trial, shape, claims[0]['runner'], plan)
    check_facts(entry, fixed, plan, facts)
    return dict(operation=data['accepted']['operation'], planUUID=operation,
                project=data['accepted']['project'], compute=facts['compute'],
                vm=data['vm']['metadata']['uid'], pod=data['pod']['metadata']['uid'],
                nonce=nonce, birth=links['birth'], cpu=links['cpu'], plan=links['plan'])


def _fixed_row(trial, shape, runner, plan):
    row = deepcopy(trial)
    row['bounds'] = shape
    c = row['creation']
    vm = c['vm']
    supply = vm['generic_guest']['supply']
    size = str(shape['min_memory_mib'] * MIB)
    target, = [t for t in supply['targets'] if t['vm_memory_bytes'] == size]
    policy, = [t for t in supply['automatic']['targets'] if t['vmMemoryBytes'] == size]
    vm['runner_pod_resources'] = runner
    vm['resource_limits']['memory_max_bytes'] = target['normal_memory_max_bytes']
    c['budget']['bootstrap_buffer_bytes'] = policy['buffers'] * 8192
    observed = plan['vm']
    chosen = observed['generic_guest']['supply']
    require(all(vm[k] == observed[k] for k in ('runner_image', 'kernel_image', 'architecture'))
            and chosen['qualifier_image'] == supply['qualifier_image']
            and canonical_sha(chosen['targets']) == canonical_sha([target])
            and canonical_sha(chosen['automatic']['targets']) == canonical_sha([policy])
            and canonical_sha(vm['resource_limits']) == canonical_sha(observed['resource_limits'])
            and canonical_sha(c['budget']) == canonical_sha(plan['budget']),
            'Measured birth and issued ordinary limits differ')
    return row


def _accepted_candidate(site, trial, values):
    """Compare the full order input, including all unrelated profiles and the bound pool."""
    import json
    from standard_release_profile import require_document

    candidate = deepcopy(site)
    index, = [i for i, r in enumerate(site['releases']) if identity(r) == identity(trial)]
    contract = values['contract']
    vm = trial['creation']['vm']
    leases = vm['generic_guest']['supply']['host_leases']
    pool = vm['placement']['allowed_node_names']
    nodes = contract['nodes']
    source = {x['name']: x for x in leases}
    require(type(nodes) is list and nodes and nodes == sorted(set(nodes)) and set(nodes) <= set(pool)
            and contract['namespace'] == trial['creation']['namespace'] and contract['region'] == trial['region']
            and len(pool) == len(set(pool)) == len(source) == len(leases)
            and all(v['namespace'] == contract['namespace'] for v in leases)
            and set(source) == {'neon-dsga-host-' + n for n in pool}, 'Unqualified VM pool or lease')
    projected = candidate['releases'][index] = deepcopy(trial)
    vm = projected['creation']['vm']
    vm['placement']['allowed_node_names'] = nodes
    vm['generic_guest']['supply']['host_leases'] = [source['neon-dsga-host-' + n] for n in nodes]
    raw = values['candidateJSON'].encode()
    require(sha256(raw).hexdigest() == contract['candidateSHA256'] and
            canonical_sha(json.loads(raw, object_pairs_hook=require_document)) == canonical_sha(candidate),
            'Frozen qualification did not use this exact trial')


def project(template, approval, *, commit, tree, image, template_sha):
    """Inputs are from a reviewed release. Site settings never supply tiers, nodes or private paths."""
    committed = approval.get('apiVersion') == COMMITTED
    fields = 'apiVersion controlPlaneCommit controlPlaneTree apiWorkerImage templateSHA256 profiles'
    _keys(approval, fields + (' pilotImage qualificationCatalogSHA256' if committed else ''))
    if committed:
        from standard_compute_compact import image as carrier
        carrier(approval['pilotImage'])
        require(pinned(approval['qualificationCatalogSHA256']), 'Original site catalog required')
    require(approval['apiVersion'] in (LEGACY, COMMITTED) and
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
        render = _committed if committed else _project
        result['releases'][pos] = render(template['releases'][pos], offer, proofs)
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


def prepare(helm, root, base, evidence, foundations, expected, release, commit, tree, image, *, control=None):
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

    def original(digest):
        require(pinned(digest), 'Unpinned original')
        path = directory / (digest + '.json')
        require(path.resolve(strict=True) == directory.resolve(strict=True) / path.name,
                'Private qualification alias')
        return document(path, digest)

    def load(digest):
        return original(digest)[0]

    if data['apiVersion'] == COMMITTED:
        _committed_groups(helm, control, base, template, data, proofs, source, original)
    seen = set()
    for digest, claims in (proofs.items() if data['apiVersion'] == LEGACY else ()):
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
    if approved.get('apiVersion') == COMMITTED:
        _pinned_pilot(approved, lock)
    catalog, _ = project(template, approved, commit=commit, tree=source['controlPlaneTree'],
                         image=image, template_sha=template_sha)
    require(canonical_sha(catalog) == binding['catalogSHA256'], 'Sizing projection differs')
    return catalog


def fresh_catalog(profile, name, settings, qualification):
    root = profile.parents[1]
    source = root / 'standard-source-lock.json'
    template, raw = document(profile / name)
    require(not any(k in settings for k in ('computeSizing', 'compute_sizing', 'runner_floor', 'default_bounds',
                                             'automatic_cpu', 'qualified_millicores', 'step_millicores',
                                             'valid_for_seconds'))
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
            from standard_compute_promotion import BANDWIDTH, CHOICES, MODE
            binding = lock.get('qualifiedComputeProfiles', {})
            require(binding.get('apiVersion') in (MODE, CHOICES, BANDWIDTH) and
                    binding.get('effectiveCatalogSHA256') == canonical_sha(effective),
                    'Profile pool does not cover the active sizing approval')
    return effective
