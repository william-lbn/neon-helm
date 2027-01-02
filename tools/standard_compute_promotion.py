"""Promote a first birth from private evidence into the same standard site release.

Run at packaging time, never from the tenant API. Reconstruct the approved
profile from the portable base. The original site's wiring and private
operation files are evidence, never package inputs for a future install.
"""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from standard_b3_release import bind_wiring
from standard_compute_acceptance import FIXED_CONTRACT, business_checksum, verify_receipts
from standard_compute_compact import CONTRACT, image, keys, positive, project, released, required_runner_memory
from standard_compute_profiles import MIB, POOL, ROLES, canonical_sha, identity, valid_runner_memory
from standard_release_profile import PLACEHOLDER, document, encode, pinned, require, require_document

FIXED_SITE = 'neon-qualified-fixed-site/v1'
MODE = 'neon-qualified-compact-compute/v1'
CHOICES = 'neon-qualified-compact-compute/v2'
BANDWIDTH = 'neon-qualified-compact-compute/v3'
TEMPLATE = 'runtime-catalog-template.json'
TOOLS = Path(__file__).resolve().parent
SOURCES = 'export material public values accepted payload operation sql'
STANDARD = {(pg, flavor) for pg in (17, 18) for flavor in ('standard', 'guest-hugetlb')}


def digest(data):
    return sha256(data).hexdigest()


def original(directory, ref):
    keys(ref, 'path sha256')
    name, pin = ref['path'], ref['sha256']
    require(type(name) is str and name and '\\' not in name and pinned(pin) and
            all(x not in ('', '.', '..') for x in name.split('/')), 'Unpinned or non-relative original')
    path = directory / name
    require(path.is_relative_to(directory) and path.resolve(strict=True) == path, 'Aliased evidence')
    doc, raw = document(path, pin)
    return path, doc, raw


def reference_paths(row):
    vm = row['creation']['vm']
    return ((row['creation'], 'image'), (vm, 'kernel_image'), (vm, 'runner_image'),
            (vm['generic_guest']['supply'], 'qualifier_image'))


def relocate(row, before, after):
    """Change only immutable pull prefixes, never arbitrary strings in policies."""
    rebound = deepcopy(row)
    for holder, key in reference_paths(rebound):
        value = holder[key]
        repo, _ = image(value)
        require(repo.startswith(before) and '/' not in repo[len(before):] and repo != before,
                'A carrier is not from the original image project')
        holder[key] = after + value[len(before):]
    return rebound


def site_profile(row, standard):
    origin = standard['creation']['image']
    prefix = image(origin)[0].rsplit('/', 1)[0] + '/'
    projected = relocate(row, PLACEHOLDER, prefix)
    c, src = projected['creation'], standard['creation']
    require((c['postgres_version'], src['flavor_id']) == (src['postgres_version'], 'standard')
            and src['vm']['runner_image'] == c['vm']['runner_image']
            and src['vm']['generic_guest']['supply']['qualifier_image'] ==
                c['vm']['generic_guest']['supply']['qualifier_image']
            and all(image(old)[0] == image(new)[0] and old != new for old, new in (
                (src['image'], c['image']), (src['vm']['kernel_image'], c['vm']['kernel_image']))),
            'Site has a different original Guest, kernel, Runner or qualifier')
    return bind_wiring(projected, standard)


def check_base(template, public):
    require(positive(template['protocol_version']) == positive(public['protocol_version']) == 3 and
            len(template['releases']) == len(public['releases']) == len(STANDARD) and
            {identity(r) for r in template['releases']} == STANDARD, 'Unexpected base catalog')
    normalized = deepcopy(template)
    for i, (src, bound) in enumerate(zip(template['releases'], public['releases'], strict=True)):
        prefix = image(bound['creation']['image'])[0].rsplit('/', 1)[0] + '/'
        normalized['releases'][i] = bind_wiring(relocate(src, PLACEHOLDER, prefix), bound)
    require(canonical_sha(normalized) == canonical_sha(public), 'Qualification changed the original release')


def check_outcome(selection, contract, plan, raw_plan, accepted, payload, operation, sql):
    """A successful order, its exact credentials reference and real SQL all belong to one endpoint."""
    pg = positive(selection['postgresVersion'])
    project_id, endpoint = payload['project_id'], payload['endpoint_id']
    require(pg in (17, 18) and accepted['status'] == 'accepted' and
            accepted['candidateSHA256'] == contract['candidateSHA256'] and
            accepted['frozenPlanSHA256'] == digest(raw_plan) and canonical_sha(payload['dsga_creation']) == canonical_sha(plan)
            and accepted['operation'] == operation['operationID'] and operation['operationID']
            and operation['operationStatus'] in ('completed', 'succeeded')
            and operation['projectID'] == accepted['project'] == contract['project'] == project_id
            and project_id and endpoint and contract['postgresVersion'] == positive(plan['postgres_version']) == pg
            and plan['flavor_id'] == contract['flavor'] == selection['id']
            and contract['namespace'] == plan['namespace'] and plan['credentials'], 'Mismatch in frozen acceptance')
    require(sql['status'] == 'completed' and sql['sql'] == 'PASS' and sql['projectID'] == project_id
            and sql['endpointID'] == endpoint and positive(sql['postgresVersion']) == pg
            and sql['pgTLSMode'] == sql['proxyClientTLSMode'] == 'verify-full'
            and re.fullmatch('[1-9][0-9]{5}', str(sql['actualVersionNum']))
            and int(sql['actualVersionNum']) // 10000 == pg
            and positive(sql['rowCount']) == 10000 and positive(sql['sumID']) == 50005000
            and sql['dataChecksum'] == business_checksum(), 'Missing original business SQL receipt')


def check_facts(entry, row, plan, facts):
    c, limits = row['creation'], row['bounds']
    vm, budget = c['vm'], c['budget']
    cpu, memory = positive(facts['cpu']), positive(facts['memory'])
    require(identity(row) == (entry['postgresVersion'], entry['id']) and
            positive(limits['min_cpu_milli']) == positive(limits['max_cpu_milli']) == cpu and
            limits['min_memory_mib'] * MIB == limits['max_memory_mib'] * MIB == memory and
            positive(facts['slot']) == c['memory_slot_bytes'] == plan['memory_slot_bytes'] and
            (facts['compute'], facts['incarnation'], facts['namespace']) ==
            (plan['compute_instance_id'], plan['incarnation'], plan['namespace']) and
            facts['guest'] == c['image'] == plan['image'] and facts['runner'] == vm['runner_image'] and
            facts['kernel'] == vm['kernel_image'] and canonical_sha(facts['limits']) == canonical_sha(vm['resource_limits'])
            and positive(facts['podMemory']) == positive(facts['podMemoryLimit']) ==
            vm['runner_pod_resources']['memory_request_bytes'] and
            positive(facts['initialBuffers']) * 8192 == budget['bootstrap_buffer_bytes'] and
            positive(facts['maxBuffers']) * 8192 == budget['maximum_buffer_bytes'] and pinned(facts['qualificationSHA256']),
            'Original Runner, VM or native PG measurements differ')


def reconstruct(template, public, values, entry, material, *, active_raw=None):
    if active_raw is None:
        check_base(template, public)
    else:
        # Only site admission supplies the independently pinned, complete wire document.
        require(json.loads(active_raw, object_pairs_hook=require_document) == public,
                'Qualification used a different site catalog')
        check_base(template, _standard_rows(public))
    contract = values['contract']
    selection = dict(id=entry['id'], postgresVersion=entry['postgresVersion'], region=contract['region'])
    actual, binding = project(public, selection, material)
    full = actual['releases'][-1]
    vm = full['creation']['vm']
    # A pilot may have selected only an eligible subset. Reproduce the
    # approved subset for receipt checks, without persisting that subset.
    nodes = contract['nodes']
    leases = vm['generic_guest']['supply']['host_leases']
    by_name = {r['name']: r for r in leases}
    require(type(nodes) is list and nodes and sorted(set(nodes)) == nodes and len(by_name) == len(leases)
            and set(nodes) <= set(vm['placement']['allowed_node_names'])
            and contract['apiVersion'] == CONTRACT and binding == contract['compact']
            and contract['bounds'] == full['bounds'] and contract['namespace'] == full['creation']['namespace'],
            'Different original authority or placement')
    trial = deepcopy(actual)
    tvm = trial['releases'][-1]['creation']['vm']
    tvm['placement']['allowed_node_names'] = nodes
    tvm['generic_guest']['supply']['host_leases'] = [by_name['neon-dsga-host-'+n] for n in nodes]
    raw = values['candidateJSON'].encode()
    require(digest(raw) == contract['candidateSHA256'] and
            canonical_sha(json.loads(raw, object_pairs_hook=require_document)) == canonical_sha(trial),
            'Pilot did not use the approved projection')
    prefix = image(full['creation']['image'])[0].rsplit('/', 1)[0] + '/'
    base, = [r for r in template['releases'] if identity(r) == (selection['postgresVersion'], 'standard')]
    standard, = [r for r in public['releases'] if identity(r) == identity(base)]
    portable = bind_wiring(relocate(full, prefix, PLACEHOLDER), base)
    require(canonical_sha(site_profile(portable, standard)) == canonical_sha(full), 'Non-portable Compact policy')
    return portable, full


def reconstruct_fixed(public, values, entry, selection):
    """Reproduce the private fixed birth and return the same quota with full site placement."""
    from standard_compute_candidate import trial_catalog

    contract = values['contract']
    require(contract['apiVersion'] == FIXED_CONTRACT and 'compact' not in contract
            and (positive(entry['postgresVersion']), entry['id']) ==
            (positive(selection['postgresVersion']), selection['id']) ==
            (positive(contract['postgresVersion']), contract['flavor']), 'Unrelated fixed selection')
    trial = trial_catalog(public, [selection])
    row = trial['releases'][-1]
    full = deepcopy(row)
    vm = row['creation']['vm']
    supply = vm['generic_guest']['supply']
    nodes = contract['nodes']
    allowed = vm['placement']['allowed_node_names']
    leases = supply['host_leases']
    by_name = {lease['name']: lease for lease in leases}
    require(row['default_flavor'] is False and 'compute_sizing' not in row and 'compact_boot' not in vm
            and contract['region'] == row['region'] and contract['namespace'] == row['creation']['namespace']
            and canonical_sha(row['bounds']) == canonical_sha(contract['bounds'])
            and type(nodes) is list and nodes and sorted(set(nodes)) == nodes and set(nodes) <= set(allowed)
            and len(allowed) == len(set(allowed)) == len(leases) == len(by_name)
            and set(by_name) == {'neon-dsga-host-'+n for n in allowed}
            and all(v['namespace'] == contract['namespace'] for v in leases), 'Fixed shape or original pool differs')
    vm['placement']['allowed_node_names'] = nodes
    supply['host_leases'] = [by_name['neon-dsga-host-'+n] for n in nodes]
    raw = values['candidateJSON'].encode()
    require(digest(raw) == contract['candidateSHA256'] and
            canonical_sha(json.loads(raw, object_pairs_hook=require_document)) == canonical_sha(trial),
            'Fixed selection does not reproduce the accepted candidate')
    return full


def _fixed_retained(public):
    rows = public['releases']
    ids = [identity(r) for r in rows]
    require(set(public) == {'protocol_version', 'releases'} and positive(public['protocol_version']) == 3 and
            len(ids) == len(set(ids)) < 32 and STANDARD <= set(ids), 'Invalid existing qualification pool')
    base = dict(public, releases=[r for r in rows if identity(r) in STANDARD])
    extra = {f'{pg}/{name}': canonical_sha(row) for (pg, name), row in zip(ids, rows, strict=True)
             if (pg, name) not in STANDARD}
    return canonical_sha(base), extra


def check_unique(seen, tags):
    require(all(type(v) is str and v for v in tags.values()) and
            not seen.intersection(tags.items()), 'Do not reuse an original for another profile')
    seen.update(tags.items())


def fixed_cpu(row):
    """A private measurement always describes exactly one immutable CPU quota."""
    from standard_compute_sizing import QUANTUM
    vm = row['creation']['vm']
    boot, pod = vm['compact_boot'], vm['runner_pod_resources']
    b = row['bounds']
    keys(b, 'min_cpu_milli max_cpu_milli min_memory_mib max_memory_mib')
    n = positive(b['min_cpu_milli'])
    memory = positive(b['min_memory_mib'])
    request, limit = positive(pod['memory_request_bytes']), positive(pod['memory_limit_bytes'])
    if 'runner_envelope' in vm:
        envelope = vm['runner_envelope']
        require(type(envelope) is dict and envelope['architecture'] == vm['architecture']
                and envelope['guest_image'] == row['creation']['image']
                and envelope['runner_image'] == vm['runner_image'] and envelope['kernel_image'] == vm['kernel_image']
                and positive(envelope['postgres_version']) == positive(row['creation']['postgres_version'])
                and request == limit == required_runner_memory(envelope, n, memory*MIB),
                'Runner evidence does not cover the selected CPU or Guest')
    else:
        require(valid_runner_memory(request, limit, memory*MIB), 'Legacy Runner budget is insufficient')
    require('compute_sizing' not in row and row['default_flavor'] is False
            and row['creation']['retained_catalog'] is True
            and positive(vm['protocol_version']) == 6 and positive(vm['runtime_contract_version']) == 1
            and n % QUANTUM == 0 and n == positive(b['max_cpu_milli']) == positive(boot['cpu_millicores'])
            and n == positive(pod['cpu_request_milli']) == positive(pod['cpu_limit_milli'])
            and memory == positive(b['max_memory_mib']) and boot['memory_bytes'] == str(memory*MIB),
            'Qualification requires a fixed guest, exact quota and matching Runner')
    return n


def _bandwidth(version, policies):
    # A series of successful fixed orders does not authorize automatic changes.
    # Only a reviewed manifest can pair a complete grid and its lifetime with
    # the Runner digest. No site names, bounds or instance defaults are inferred.
    if version != BANDWIDTH:
        require(policies is None, 'Legacy profiles cannot grant CPU changes')
        return {}
    require(type(policies) is list and 0 < len(policies) <= 32-len(STANDARD),
            'Missing or oversized CPU policy set')
    grants = {}
    for item in policies:
        keys(item, 'postgresVersion id runnerDigest automatic_cpu')
        pg, name = positive(item['postgresVersion']), item['id']
        require(type(name) is str and name and (pg, name) not in grants
                and pinned(item['runnerDigest']), 'Missing or duplicated CPU authority')
        grants[pg, name] = item
    return grants


def measured_rows(version, rows, policies=None):
    """Fold only independently verified, contiguous fixed CPU measurements.

    A single row is never broadened. The earlier format retains its original
    one-measurement-per-ID contract, even when several IDs share a kernel.
    """
    from standard_compute_sizing import QUANTUM
    require(version in (MODE, CHOICES, BANDWIDTH) and rows, 'Missing compute measurements')
    grants = _bandwidth(version, policies)
    grouped = {}
    for row in rows:
        key = identity(row)
        require(key not in STANDARD and (version in (CHOICES, BANDWIDTH) or key not in grouped),
                'Unexpected or duplicate compute identity')
        grouped.setdefault(key, []).append(row)
    out = {}
    for key, group in grouped.items():
        if version == MODE:
            # Legacy profiles cannot carry or validate a measured reduction.
            require('runner_envelope' not in group[0]['creation']['vm'],
                    'Measured Runner needs the per-choice qualification contract')
            out[key] = deepcopy(group[0])
            continue
        by_cpu = {fixed_cpu(r): r for r in group}
        cpus = sorted(by_cpu)
        lo, hi = cpus[0], cpus[-1]
        require(len(group) == len(cpus), 'Repeated fixed CPU qualification')
        offer = deepcopy(by_cpu[hi])
        grant = grants.pop(key, None)
        if grant is None:
            require(len(cpus) == (hi-lo)//QUANTUM+1, 'Missing fixed CPU qualification')
        else:
            from standard_compute_compact import compact_cpu
            from standard_compute_sizing import _cpu_steps
            runner = offer['creation']['vm']['runner_image']
            measured = dict(offer['bounds'], min_cpu_milli=lo)
            steps = _cpu_steps(grant['automatic_cpu'], measured)
            require(image(runner)[1] == 'sha256:'+grant['runnerDigest'] and
                    tuple(cpus) == steps and all(compact_cpu(n) for n in steps),
                    'CPU grid does not match measured Runner births')
        for n, measured in by_cpu.items():
            # Prove equality of every non-CPU field, including memory,
            # kernel, bootstrap budget, image digests and placement policy.
            projected = deepcopy(offer)
            projected['bounds'].update(min_cpu_milli=n, max_cpu_milli=n)
            vm = projected['creation']['vm']
            vm['compact_boot']['cpu_millicores'] = n
            vm['runner_pod_resources'].update(cpu_request_milli=n, cpu_limit_milli=n)
            require(encode(projected) == encode(measured), 'Non-CPU policies differ across the interval')
        if len(group) > 1:
            offer['bounds']['min_cpu_milli'] = lo
            floor = by_cpu[lo]
            offer['compute_sizing'] = dict(default_bounds=deepcopy(floor['bounds']),
                runner_floor=deepcopy(floor['creation']['vm']['runner_pod_resources']))
        if grant is not None:
            offer['compute_sizing']['automatic_cpu'] = deepcopy(grant['automatic_cpu'])
        out[key] = offer
    require(not grants, 'CPU policy has no matching measured profile')
    return out


def offline(command, cwd, env, data=None):
    return subprocess.run(command, input=data, cwd=cwd, env=env, check=True, timeout=600,
                          stdout=subprocess.PIPE).stdout


def _reader_passed(output, case):
    lines = output.decode().splitlines()
    return (lines.count('=== RUN   ' + case) == 1 and
            sum(line.startswith('--- PASS: ' + case + ' (') for line in lines) == 1 and
            not any(line.startswith(('--- SKIP:', '--- FAIL:')) for line in lines)
            and lines[-1:] == ['PASS'])


def verify_control(api, folder, env, sources, all_rows, *, reader=None, fixed=False):
    case = 'TestOriginalFixedComputeRelease' if fixed else 'TestOriginalCompactComputeRelease'
    work = dict(env, NEON_COMPACT_PROOF_DIRECTORY=str(folder))
    for name, content in dict(sources, installed=encode(all_rows)).items():
        with (folder / (name + '.json')).open('xb') as fd:
            fd.write(content)
    if reader is not None:
        # Same overlay, compiled alongside the control module on the build host.
        # A Go test binary returns zero for an empty match. Inspect the event names.
        report = offline([reader, '-test.v', '-test.run=^' + case + '$', '-test.count=1'], folder, work)
        require(_reader_passed(report, case), 'Control reader did not verify the original record')
        return
    overlay = folder / 'overlay.json'
    target = api / 'internal/control/compute_compact_release_overlay_test.go'
    require(not target.exists() and not target.is_symlink(), 'Do not replace a tracked control test')
    overlay.write_bytes(encode(dict(Replace={
        str(target): str(TOOLS / 'compute-profile-proof/compact_test.go.txt')})))
    raw = offline(['go', 'test', '-json', '-mod=readonly', '-overlay', str(overlay), '-count=1',
                   '-run', '^'+case+'$', './internal/control'], api, work)
    events = [json.loads(s) for s in raw.splitlines()]
    require([e['Action'] for e in events if e.get('Test') == case and e['Action'] in ('run', 'pass', 'fail', 'skip')]
            == ['run', 'pass'], 'Control parser did not verify the original record')


def _verified_profiles(lock, raw_lock, template, manifest, approval, api, env, verifier, reader, tmp, *, fixed_public=None, active_raw=None):
    # One verifier for the package and the active site. Reusing measurements
    # requires their original authority, bytes and complete operation identity.
    release = lock['dualFlavorRelease']
    desc, _ = document(manifest, approval)
    fields = 'apiVersion sourceLockSHA256 controlCommit profiles'
    keys(desc, fields + (' cpuPolicies' if desc.get('apiVersion') == BANDWIDTH else ''))
    entries = desc['profiles']
    parent = digest(raw_lock)
    version = desc['apiVersion']
    fixed = fixed_public is not None
    require((version == FIXED_SITE and reader is not None if fixed else version in (MODE, CHOICES, BANDWIDTH))
            and desc['sourceLockSHA256'] == parent and
            desc['controlCommit'] == lock['controlPlaneCommit'] == release['source']['controlPlaneCommit']
            and type(entries) is list and 1 <= len(entries) <= 32-len(STANDARD), 'Wrong base or profile count')
    seen, rows, measured, validations = set(), [], [], []
    installed = None
    for index, item in enumerate(entries):
        keys(item, 'id postgresVersion sources')
        keys(item['sources'], SOURCES.replace('material', 'selection') if fixed else SOURCES)
        proof = {k: original(manifest.parent, v) for k, v in item['sources'].items()}
        export_path, record, _ = proof['export']
        keys(record, 'apiVersion controlCommit profiles')
        require(record['apiVersion'] == 'neon-qualified-compute/v1' and record['controlCommit'] == desc['controlCommit']
                and len(record['profiles']) == 1, 'Wrong original export')
        entry, = record['profiles']
        keys(entry, 'id postgresVersion nonce sources')
        require(entry['id'] == item['id'] and positive(entry['postgresVersion']) == positive(item['postgresVersion'])
                and set(entry['sources']) == ROLES, 'Exported shape differs')
        docs = {k:original(export_path.parent, ref) for k, ref in entry['sources'].items()}
        plan = docs['plan'][1]
        values, payload, accepted = (proof[k][1] for k in ('values', 'payload', 'accepted'))
        contract = values['contract']
        public = proof['public'][1]
        require((reader is None or (contract['image'] == release['workloadImages']['apiWorker']
                    and values['image'] == lock['qualifiedComputePilot']['image'])) and
                pinned(contract['publicCatalog']['sha256']) and
                digest(proof['public'][2]) == contract['publicCatalog']['sha256'] and
                image(contract['image'])[1] == image(release['workloadImages']['apiWorker'])[1] and
                image(values['image'])[1] == image(lock['qualifiedComputePilot']['image'])[1],
                'Wrong public catalog or pilot carrier')
        check_outcome(item, contract, plan, docs['plan'][2], accepted, payload, proof['operation'][1], proof['sql'][1])
        if fixed:
            require(proof['public'][2] == fixed_public, 'Fixed profile used another public catalog')
            full = reconstruct_fixed(public, values, item, proof['selection'][1])
            # Site-only. No fixed row from this path may enter a fresh-install lock.
            portable = None
        else:
            pin = item['sources']['material']['sha256']
            material = released(proof['material'][0], pin, dict(compactReleaseSHA256=pin, sourceLockSHA256=parent))
            if active_raw is not None:
                require(version == BANDWIDTH and proof['public'][2] == active_raw,
                        'CPU measurements do not belong to this installed catalog')
            portable, full = reconstruct(template, public, values, item, material, active_raw=active_raw)
        facts = json.loads(offline([str(verifier)], api, env, encode(dict(
            {k:v[1] for k,v in docs.items() if k != 'plan'}, nonce=entry['nonce']))), object_pairs_hook=require_document)
        check_facts(item, full, plan, facts)
        verify_receipts(contract, accepted, payload, proof['operation'][1], proof['sql'][1],
                        docs['vm'][1], docs['pod'][1], fixed=fixed)
        pg, name = identity(full)
        token = f'{pg}/{name}'
        if version in (CHOICES, BANDWIDTH):
            token += '/' + str(fixed_cpu(portable))
        check_unique(seen, dict(profile=token, plan=plan['operation_uuid'], compute=facts['compute'],
                                project=accepted['project'], operation=accepted['operation'], nonce=entry['nonce'],
                                vm=docs['vm'][1]['metadata']['uid'], pod=docs['pod'][1]['metadata']['uid'],
                                birth=entry['sources']['birth']['sha256'], cpu=entry['sources']['cpu']['sha256']))
        if installed is None:
            installed = deepcopy(public)
        require(canonical_sha(public) == canonical_sha(installed),
                'Profiles refer to different original sites')
        measured.append(full)
        rows.append(dict(row=portable, qualificationSHA256=facts['qualificationSHA256'],
                         sources={k:v['sha256'] for k,v in item['sources'].items()},
                         originals={k:v['sha256'] for k,v in entry['sources'].items()}))
        folder = Path(tmp) / str(index)
        folder.mkdir(mode=0o700)
        validations.append((folder, dict(contract=encode(contract), candidate=values['candidateJSON'].encode(),
            public=proof['public'][2], plan=docs['plan'][2], payload=proof['payload'][2])))
    if fixed:
        # The request identity includes PG and flavor. Never infer an interval.
        actual = {identity(row): row for row in measured}
        require(len(actual) == len(measured) and len(actual) + len(installed['releases']) <= 32,
                'Invalid fixed additions')
        approved = {}
    else:
        policies = desc.get('cpuPolicies')
        approved = measured_rows(version, [e['row'] for e in rows], policies)
        actual = measured_rows(version, measured, policies)
        require(approved.keys() == actual.keys(), 'Site and portable selections differ')
    held_hashes = {}
    for (pg, name), full in actual.items():
        if not fixed:
            standard, = [r for r in public['releases'] if identity(r) == (pg, 'standard')]
            require(encode(site_profile(approved[pg, name], standard)) == encode(full),
                    'Qualified CPU interval changed during site binding')
        installed['releases'].append(full)
        held_hashes[f'{pg}/{name}'] = canonical_sha(full)
    for folder, inputs in validations:
        verify_control(api, folder, env, inputs, installed, reader=reader, fixed=fixed)

    return desc, rows, approved, public, held_hashes, installed


def _proof_program(path, pin):
    """Run only artifacts bound to the release by the caller, never paths from a trial."""
    path = Path(path)
    require(pinned(pin) and path.is_absolute() and path.resolve(strict=True) == path and
            path.is_file() and 0 < path.stat().st_size <= 256 << 20 and
            os.access(path, os.X_OK) and not path.stat().st_mode & 0o022,
            'Invalid profile proof program')
    with path.open('rb') as stream:
        claim = sha256()
        for block in iter(lambda: stream.read(1 << 20), b''):
            claim.update(block)
    require(claim.hexdigest() == pin, 'Unexpected profile proof program')
    return str(path)


def _standard_rows(public):
    return dict(public, releases=[r for r in public['releases'] if identity(r) in STANDARD])


def _live_base(raw, catalog, *, carry=False):
    """Translate image prefixes for the portability check, keeping all measured limits."""
    public = json.loads(raw, object_pairs_hook=require_document)
    require(pinned(catalog) and digest(raw) == catalog, 'Active catalog changed')
    if carry:
        # Preserve existing site-only extensions verbatim. They cannot become parents
        # or authorize an additional deployment through a portable release lock.
        _fixed_retained(public)
    parents = _standard_rows(public) if carry else public
    source = parents['releases']
    require(len(source) == len(STANDARD) and {identity(r) for r in source} == STANDARD,
            'Already extended or incomplete catalog')
    template = deepcopy(parents)
    template['releases'] = [
        relocate(row, image(row['creation']['image'])[0].rsplit('/', 1)[0] + '/', PLACEHOLDER)
        for row in source]
    check_base(template, parents)
    return public, template


def site_candidate(lock_path, manifest, public_raw, *, origin, approval, verifier, reader):
    """Derive a site-only addition from the exact active catalog and approved births.

    The caller owns the active release and the separate review pins. The evidence
    directory only supplies inputs. This function cannot sign or edit a release
    lock, qualify different images, copy a trial's node subset or install a chart.
    Both programs are built offline. Keep credentials and birth records on site.
    """
    keys(origin, 'lockSHA256 catalogSHA256 controlCommit apiWorker pilot proofSHA256 readerSHA256')
    require(pinned(approval) and pinned(origin['controlCommit'], 40) and
            pinned(origin['lockSHA256']) and manifest.absolute() == manifest.resolve(strict=True),
            'Missing review for site admission')
    lock, raw = document(lock_path, origin['lockSHA256'])
    release = lock['dualFlavorRelease']
    require(lock['controlPlaneCommit'] == release['source']['controlPlaneCommit'] == origin['controlCommit']
            and release['workloadImages']['apiWorker'] == origin['apiWorker']
            and lock['qualifiedComputePilot']['image'] == origin['pilot']
            and lock['controlRelease']['qualifiedComputePilot'] == lock['qualifiedComputePilot'],
            'Different active control or qualification carrier')
    original_manifest, _ = document(manifest, approval)
    fixed = original_manifest['apiVersion'] == FIXED_SITE
    carry = original_manifest['apiVersion'] == BANDWIDTH
    if fixed:
        require(pinned(origin['catalogSHA256']) and digest(public_raw) == origin['catalogSHA256'],
                'Active fixed catalog changed')
        public = json.loads(public_raw, object_pairs_hook=require_document)
        template = None
        base_hash, carried = _fixed_retained(public)
    else:
        public, template = _live_base(public_raw, origin['catalogSHA256'], carry=carry)
        base_hash, carried = _fixed_retained(public) if carry else (canonical_sha(public), {})
    proof = _proof_program(verifier, origin['proofSHA256'])
    controller = _proof_program(reader, origin['readerSHA256'])
    env = dict(LANG='C', HOME='/', TZ='UTC', GOMAXPROCS='2')
    with TemporaryDirectory() as tmp:
        observed = _verified_profiles(lock, raw, template, manifest, approval,
                                      Path(tmp), env, proof, controller, tmp,
                                      fixed_public=public_raw if fixed else None,
                                      active_raw=public_raw if carry else None)
    _, _, _, retained, additions, candidate = observed
    require(canonical_sha(retained) == canonical_sha(public)
            and document(lock_path, origin['lockSHA256'])[1] == raw
            and document(manifest, approval)[0] == original_manifest,
            'Reviewed profile does not belong to the current site')
    from standard_compute_profiles import validate_additions
    require(not (carried.keys() & additions.keys()), 'Existing qualified flavor must be preserved')
    validate_additions(dict(retainedBaseSHA256=base_hash, retainedRowsSHA256={**carried, **additions}),
                       public, candidate)
    require(additions and len(candidate['releases']) == len(public['releases']) + len(additions),
            'Incomplete profile addition')
    return candidate


def _contract_json(value):
    """Ignore object member order but preserve array order, types and finite numbers."""
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(',', ':'))


def _renew_compact(public, verified, changes):
    """Keep the public identity and wiring. Consume only fresh private qualifications."""
    from standard_guest_successor import native

    count = len(public['releases'])
    require(type(changes) is list and changes and
            _contract_json(dict(verified, releases=verified['releases'][:count])) == _contract_json(public),
            'The measured catalog must extend the original site')
    fresh = verified['releases'][count:]
    slots = {identity(row): i for i, row in enumerate(public['releases'])}
    trials = {identity(row): row for row in fresh}
    require(len(slots) == count and len(trials) == len(fresh) == len(changes)
            and not slots.keys() & trials.keys(), 'Ambiguous Guest replacement')
    result = deepcopy(public)
    used = set()
    for item in changes:
        keys(item, 'postgresVersion id trial previousSHA256')
        pg = positive(item['postgresVersion'])
        target, source = (pg, item['id']), (pg, item['trial'])
        require(target in slots and target not in STANDARD and target not in used and source in trials,
                'Missing or duplicate Guest qualification')
        used.add(target)
        current = result['releases'][slots[target]]
        qualified = deepcopy(trials.pop(source))
        old, new = current['creation'], qualified['creation']
        require(current['default_flavor'] is False and old['vm'].get('compact_boot')
                and 'runner_envelope' not in old['vm']
                and pinned(item['previousSHA256']) and canonical_sha(current) == item['previousSHA256'],
                'Expected the reviewed Compact profile without an image-bound Runner envelope')
        before, after = native(current), native(qualified)
        require(image(old['image'])[0] == image(new['image'])[0] and old['image'] != new['image']
                and before['pg_major'] == after['pg_major'] == pg
                and all(pinned(v['build_manifest_sha256']) for v in (before, after)),
                'Invalid Guest predecessor or measured image')
        # Compare the full wire projection, including all policy ceilings, sizing,
        # init helpers, kernel, Runner, qualifier, lease pool and credentials.
        new['flavor_id'] = item['id']
        old['image'] = new['image']
        before['build_manifest_sha256'] = after['build_manifest_sha256']
        require(_contract_json(current) == _contract_json(qualified), 'Guest refresh cannot alter the user contract')
    return result


def renew_site_guests(lock_path, manifest, public_raw, *, origin, approval, verifier, reader, changes):
    """Refresh an approved set of existing profiles after ordinary site admission."""
    require(document(manifest, approval)[0]['apiVersion'] == BANDWIDTH,
            'Expected measured Compact CPU policies')
    verified = site_candidate(lock_path, manifest, public_raw, origin=origin, approval=approval,
                              verifier=verifier, reader=reader)
    public = json.loads(public_raw, object_pairs_hook=require_document)
    return _renew_compact(public, verified, changes)


def prepare(root, control, manifest, approval):
    """Bind an independently pinned, private manifest to the unmodified source lock."""
    lock_path = root / 'standard-source-lock.json'
    lock, raw_lock = document(lock_path)
    release = lock['dualFlavorRelease']
    profile = root / 'profiles/standard-site'
    from standard_compute_sizing import fresh_catalog
    template = fresh_catalog(profile, TEMPLATE, {}, None)
    require('qualifiedComputeProfiles' not in lock and pinned(approval) and raw_lock == encode(lock)
            and not (profile / POOL).exists(), 'Unexpected prior profile pool or missing review')
    require(manifest.absolute() == manifest.resolve(strict=True)
            and not manifest.resolve(strict=True).is_relative_to(root.resolve(strict=True)),
            'Private manifest must be external to the release')
    manifest = manifest.resolve(strict=True)
    api = control.resolve(strict=True) / 'api'
    env = dict(os.environ, GOWORK='off', GOFLAGS='', GOTOOLCHAIN='local', GOPROXY='off', GONOPROXY='none')
    with TemporaryDirectory() as tmp:
        verifier = Path(tmp) / 'compute-profile-proof'
        offline(['go', 'build', '-mod=readonly', '-o', str(verifier),
                 str(TOOLS / 'compute-profile-proof/main.go')], api, env)
        desc, rows, approved, public, held_hashes, _ = _verified_profiles(
            lock, raw_lock, template, manifest, approval, api, env, str(verifier), None, tmp)
    version, parent = desc['apiVersion'], digest(raw_lock)
    require(document(lock_path, parent)[1] == raw_lock and document(manifest, approval)[0] == desc,
            'Release or approval changed')
    catalog = release['profileSHA256']['profiles/standard-site/'+TEMPLATE]
    require(pinned(catalog) and digest((profile / TEMPLATE).read_bytes()) == catalog,
            'Base template changed during packaging')
    pool = dict(apiVersion=version, baseSHA256=catalog, profiles=rows)
    if version == BANDWIDTH:
        pool['cpuPolicies'] = desc['cpuPolicies']
    data = encode(pool)
    with (profile / POOL).open('xb') as fd:
        fd.write(data)
    lock['qualifiedComputeProfiles'] = dict(apiVersion=version, parentLockSHA256=parent, poolSHA256=digest(data),
        manifestSHA256=approval, count=len(approved), controlCommit=desc['controlCommit'],
        apiWorkerImage=release['workloadImages']['apiWorker'], effectiveCatalogSHA256=canonical_sha(template),
        retainedBaseSHA256=canonical_sha(public), retainedRowsSHA256=held_hashes)
    lock_path.write_bytes(encode(lock))
    return lock['qualifiedComputeProfiles']


def bind_pool(lock, binding, catalog, pool):
    """Re-compute all identities after reopening, including optional sizing."""
    parent = {k:v for k,v in lock.items() if k != 'qualifiedComputeProfiles'}
    version = binding['apiVersion']
    require(version == pool['apiVersion'] and version in (MODE, CHOICES, BANDWIDTH) and pinned(binding['manifestSHA256'])
            and digest(encode(pool)) == binding['poolSHA256']
            and digest(encode(parent)) == binding['parentLockSHA256']
            and binding['effectiveCatalogSHA256'] == canonical_sha(catalog)
            and positive(binding['count']) == len(binding['retainedRowsSHA256'])
            and type(pool['profiles']) is list and 0 < len(pool['profiles']) <= 32-len(STANDARD),
            'Mismatched or stale Compact package')
    found = set()
    for entry in pool['profiles']:
        row = entry['row']
        pg, name = identity(row)
        token = f'{pg}/{name}'
        keys(entry, 'row qualificationSHA256 sources originals')
        keys(entry['sources'], SOURCES)
        require(set(entry['originals']) == ROLES and all(pinned(h) for h in
                [entry['qualificationSHA256'], *entry['sources'].values(), *entry['originals'].values()])
                and pinned(binding['retainedRowsSHA256'].get(token))
                and not row['default_flavor'] and row['creation']['vm']['compact_boot']
                and 'compute_sizing' not in row, 'Unqualified or repeated Compact row')
        claims = dict(profile=token)
        if version in (CHOICES, BANDWIDTH):
            claims.update(profile=token+'/'+str(fixed_cpu(row)),
                          **{k:entry['originals'][k] for k in ('plan','vm','pod','birth','cpu')},
                          **{k:entry['sources'][k] for k in ('accepted','operation','sql')})
        check_unique(found, claims)
    require(('cpuPolicies' in pool) == (version == BANDWIDTH), 'Unexpected CPU authority')
    approved = measured_rows(version, [e['row'] for e in pool['profiles']], pool.get('cpuPolicies'))
    require(len(approved) == binding['count'], 'Missing published profile')
    return approved


def verify_package(root, approval, binding):
    from standard_compute_profiles import select_profiles, pool_binding
    from standard_compute_sizing import fresh_catalog
    lock, _ = document(root / 'standard-source-lock.json')
    profile = root / 'profiles/standard-site'
    require(pool_binding(lock) == binding and binding['manifestSHA256'] == approval, 'Different profile receipt')
    selections = [dict(postgresVersion=int(k.split('/')[0]), id=k.split('/')[1])
                  for k in binding['retainedRowsSHA256']]
    base = fresh_catalog(profile, TEMPLATE, dict(computeProfiles=selections), None)
    result = select_profiles(profile, base, selections)
    pool, _ = document(profile / POOL, binding['poolSHA256'])
    approved = bind_pool(lock, binding, base, pool)
    expected = [approved[s['postgresVersion'], s['id']] for s in selections]
    require(len(approved) == len(selections)
            and encode(result) == encode(dict(base, releases=base['releases'] + expected)),
            'Reopened catalog differs from the qualified rows')
