"""固定控制面滚动范围，保留已安装 release 的业务与权限配置。"""
import copy
from hashlib import sha256
import json
import re

import yaml


def require(condition, message):
    if not condition:
        raise ValueError(message)


def objects(manifest, namespace):
    result = {}
    for obj in yaml.safe_load_all(manifest):
        if obj is None:
            continue
        kind, meta = obj['kind'], obj['metadata']
        key = (obj['apiVersion'], kind, meta.get('namespace', namespace), meta['name'])
        require(key not in result, 'Release manifest contains duplicate resource identities')
        result[key] = obj
    require(result, 'Release manifest is empty')
    return result


def manifest_digest(manifest, namespace):
    ordered = [item for _, item in sorted(objects(manifest, namespace).items())]
    return sha256(json.dumps(ordered, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def release_scope(source_lock):
    keys = [key for key in ('c1Release', 'dualFlavorRelease') if key in source_lock]
    require(len(keys) == 1 and isinstance(source_lock[keys[0]], dict), 'Expected exactly one supported control release')
    return keys[0], source_lock[keys[0]]


def site_images(source_lock, registry, tools_image=None):
    _, release = release_scope(source_lock)
    images = release.get('workloadImages')
    require(isinstance(images, dict) and {'apiWorker', 'web'} <= images.keys(), 'Control image pins missing')
    project = None
    if tools_image is not None:
        match = re.fullmatch(re.escape(registry) + r'/([a-z0-9._-]+(?:/[a-z0-9._-]+)*)/[^/@]+@sha256:[0-9a-f]{64}', tools_image)
        require(match is not None, 'Installed tools image lacks a pinned registry project')
        project = match.group(1)
    result = {}
    for role, name in [('api', 'apiWorker'), ('worker', 'apiWorker'), ('web', 'web')]:
        ref = images[name]
        require(isinstance(ref, str) and re.fullmatch(r'registry\.invalid/(?:[a-z0-9._-]+/)+[a-z0-9._-]+@sha256:[a-f0-9]{64}', ref) is not None,
                f'Expected relocatable pinned image for {role}')
        path = ref.split('/', 1)[1]
        if project is not None:
            require(path.startswith('neon/'), 'Unexpected package image namespace')
            path = project + '/' + path[len('neon/'):]
        result[role] = registry + '/' + path
    return result


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def foundation_bindings(root, site, release_lock, identity, held_name, helm_read, deployment, live_name=None,
                        *, sizing_hosts=None):
    """Read the certified foundations from the original operation; verify current Helm and control bindings."""
    scopes = {'neonvm': {'controller': 'dsga403-controller', 'runner': 'neonvm-runner'},
              'autoscaler': {'agent': 'autoscaler-agent', 'scheduler': 'dsga403-scheduler'}}
    _, product = release_scope(release_lock)
    hashes, archives, held = {}, {}, None
    project = site['toolsImage'].rsplit('/', 1)[0] + '/'
    for role, assets in scopes.items():
        raw = (root / (role + '.private.json')).read_bytes()
        proof = json.loads(raw)
        cfg = site['releases'][role]
        history = json.loads(helm_read('history', cfg, '-o', 'json'))[-1]
        require(proof['status'] == 'verified' and proof['release'] == cfg['release']
                and proof['clusterUID'] == identity['clusterUID'] and history['status'] == 'deployed'
                and proof['from'] + 1 == proof['to'] == int(history['revision']), 'Foundation revision is unconfirmed')
        require(re.fullmatch('[0-9a-f]{64}', proof['packageSHA256']), 'Foundation package identity is not pinned')
        archives[role]=proof['packageSHA256']
        pins = {}
        for field, asset in assets.items():
            ref = product['assets'][asset]['reference']
            require(ref.startswith('registry.invalid/neon/') and re.fullmatch(r'[^@]+@sha256:[0-9a-f]{64}',ref), 'Invalid foundation pin')
            pins[field] = project + ref.removeprefix('registry.invalid/neon/')
        require(proof['pins'] == pins and set(pins.values()) == {w['image'] for w in proof['after']['workloads'].values()},
                'Foundation has not settled all package image pins')
        docs = objects(helm_read('get manifest', cfg), cfg['namespace'])
        native = sha256(canonical(sorted((list(k),v) for k,v in docs.items()))).hexdigest()
        values = json.loads(helm_read('get values', cfg, '-o', 'json'))
        require(native == proof['targetManifestSHA256'] and values == proof['values'],
                'Foundation manifest or values changed')
        if sizing_hosts is not None and role == 'autoscaler':
            require(canonical(values['dsga']) == canonical(proof['values']['dsga']),
                    'Scheduler Host configuration differs from the verified Foundation')
            sizing_hosts.update(values['dsga'])
        observed = proof['after']['catalog']
        require(observed == proof['before']['catalog'] and (held is None or held == observed),
                'Foundation did not retain the same original catalog')
        hashes[role] = sha256(raw).hexdigest()
        held = observed
    require(held['name'] == held_name and held['uid'] == identity['catalogUID'] and held['bytesSHA256'] == identity['catalogSHA256'],
            'Foundation held another original Secret')
    for role in ('api', 'worker'):
        obj = deployment(role)
        refs = [e for c in obj['spec']['template']['spec']['containers'] for e in c.get('env',[])
                if e['name'] == 'NEON_DSGA_RUNTIME_CATALOG']
        expected = {'name':held_name,'key':'catalog.json'} if role == 'api' else None
        current = dict(expected,name=live_name or held_name) if expected else None
        require(held['bindings'][role] == {'deploymentUID':obj['metadata']['uid'],'secretKeyRef':expected}
                and not obj['metadata'].get('deletionTimestamp')
                and refs == ([{'name':'NEON_DSGA_RUNTIME_CATALOG','valueFrom':{'secretKeyRef':current}}] if current else []),
                'Original API or Worker Catalog consumer changed')
    if len(set(archives.values())) == 1:
        return {'files':hashes,'archiveSHA256':next(iter(archives.values())),'held':held}
    return {'files':hashes,'archivesSHA256':archives,'held':held}


def installed_images(values):
    api = values['api']['image']['reference']
    images = {'api':api,'worker':api,'web':values['web']['image']['reference']}
    require(all(isinstance(v,str) and re.fullmatch(r'[^@\s]+@sha256:[0-9a-f]{64}',v) for v in images.values()),
            'Catalog-only mode requires every installed image pin')
    return images


def role_deployment_name(manifest, ns, release, role):
    names = [k[3] for k, obj in objects(manifest, ns).items() if k[:3] == ('apps/v1','Deployment',ns)
             and obj['spec']['template']['metadata']['labels'].get('app.kubernetes.io/instance') == release
             and obj['spec']['template']['metadata']['labels'].get('app.kubernetes.io/component') == role]
    require(len(names)==1,'Expected one original control Deployment per role')
    return names[0]


def sizing_review(source_sha, approval_sha):
    """Both pins come from the external release review, never from site settings."""
    from standard_release_profile import pinned
    if source_sha is None and approval_sha is None:
        return None
    require(pinned(source_sha) and pinned(approval_sha), 'Both sizing release pins are required')
    return {'sourceLockSHA256': source_sha, 'approvalSHA256': approval_sha}


def _retained_sizing(template, effective, original, *, qualification_catalog=None):
    """Localize the issuer's complete projection using only the original site wiring."""
    from standard_b3_release import bind_wiring
    from standard_compute_profiles import canonical_sha, identity
    from standard_compute_promotion import check_base, image, reference_paths, relocate
    from standard_release_profile import PLACEHOLDER

    if qualification_catalog is not None:
        from standard_compute_promotion import STANDARD, _fixed_retained
        from standard_release_profile import pinned
        require(pinned(qualification_catalog) and canonical_sha(original) == qualification_catalog,
                'Current site differs from the catalog captured for CPU qualification')
        _, extra = _fixed_retained(original)
        if extra:
            # The v2 approval pins the complete pre-trial catalog. Replace only
            # existing ordinary rows in place and retain every other qualified ID.
            indices = [i for i, row in enumerate(original['releases']) if identity(row) in STANDARD]
            core = dict(original, releases=[original['releases'][i] for i in indices])
            projected = _retained_sizing(template, effective, core)
            result = copy.deepcopy(original)
            for i, row in zip(indices, projected['releases'], strict=True):
                result['releases'][i] = row
            require(_fixed_retained(result)[1] == extra, 'A retained flavor changed')
            return result

    # This proves the existing rows against the *unsized* release, including
    # their order, image digests and all non-site fields. No partial upgrades.
    check_base(template, original)
    result = copy.deepcopy(original)
    changed = False
    for i, (old, approved) in enumerate(zip(original['releases'], effective['releases'], strict=True)):
        if canonical_sha(approved) == canonical_sha(template['releases'][i]):
            continue
        require(identity(old) == identity(approved) and identity(old)[1] == 'standard'
                and old['default_flavor'] is approved['default_flavor'] is True
                and 'compute_sizing' not in old and 'compute_sizing' in approved,
                'Sizing can only activate the original ordinary releases')
        prefix = image(old['creation']['image'])[0].rsplit('/', 1)[0] + '/'
        row = bind_wiring(relocate(approved, PLACEHOLDER, prefix), old)
        require([d[k] for d, k in reference_paths(row)] == [d[k] for d, k in reference_paths(old)],
                'Sizing cannot replace a Guest, kernel, Runner or qualifier')
        result['releases'][i] = row
        changed = True
    require(changed, 'No qualified sizing changes')
    check_base(effective, result)
    return result


def project_sizing(package, original, review):
    from standard_contract import safe_path
    from standard_compute_sizing import APPROVAL, COMMITTED, TEMPLATE, activated
    from standard_release_profile import document, encode, pinned

    require(type(review) is dict and review == sizing_review(review.get('sourceLockSHA256'),
                                                           review.get('approvalSHA256')),
            'Invalid independent sizing review')
    package = safe_path(package)
    lock, raw = document(package / 'standard-source-lock.json', review['sourceLockSHA256'])
    key, release = release_scope(lock)
    descriptor = lock.get('controlRelease', {})
    require(key == 'dualFlavorRelease' and raw == encode(lock) and
            pinned(lock.get('helmCommit'), 40) and pinned(lock.get('controlPlaneCommit'), 40) and
            descriptor.get('computeSizing', {}).get('approvalSHA256') == review['approvalSHA256'],
            'Wrong release or missing sizing approval')
    evidence = 'docs/standard/evidence/site-control-' + lock['controlPlaneCommit'][:12]
    require(pinned(release.get('manifestSHA256'))
            and document(package / evidence / 'release.json', release['manifestSHA256'])[1] == encode(descriptor),
            'Sizing control release descriptor differs')
    pin = release['profileSHA256'][TEMPLATE]
    template, _ = document(package / TEMPLATE, pin)
    # Use the same versioned matrix verifier as a fresh installation. A new
    # protocol cannot gain support here before it is qualified by the issuer.
    effective = activated(package, lock, template, pin)
    approval, _ = document(package / APPROVAL, review['approvalSHA256'])
    pin = approval['qualificationCatalogSHA256'] if approval['apiVersion'] == COMMITTED else None
    return _retained_sizing(template, effective, original, qualification_catalog=pin)


def _check_sizing_budget(projected, candidate_raw, policy):
    from importlib import import_module
    from standard_release_profile import encode
    require(candidate_raw == encode(projected), 'Catalog differs from the qualified sizing projection')
    # Reuse the installer checks without running its CLI. A frozen Host policy
    # cannot be inferred from a release's Pod requests or node availability.
    installer = import_module('standard-site')
    reserve = installer.host_uint(policy['profile'].get('system_cpu_millicores'))
    require(reserve < 2**63, 'Invalid original Host CPU reserve')
    installer.verify_catalog_budget(projected, policy)


def _check_sizing(lock, original_raw, candidate_raw, transition, package, review, site, images):
    from standard_release_profile import encode, require_document
    require(transition and package and site and images, 'Sizing requires a separate Catalog-only operation')
    original = json.loads(original_raw, object_pairs_hook=require_document)
    require(transition['bytesSHA256'] == sha256(original_raw).hexdigest()
            and transition['canonicalSHA256'] == sha256(canonical(original)).hexdigest()
            and transition['count'] == len(original['releases']) >= 4,
            'Sizing requires the complete original Foundation catalog')
    require(type(review) is dict and sha256(encode(lock)).hexdigest() == review.get('sourceLockSHA256')
            and images == site_images(lock, site['registry'], site['toolsImage']),
            'Sizing must use the reviewed, installed control images')
    projected = project_sizing(package, original, review)
    _check_sizing_budget(projected, candidate_raw, site['hostPolicy'])
    # project_sizing only accepts retained extra profiles with the exact
    # complete catalog digest signed into the v2 qualification.
    if len(original['releases']) > 4:
        return transition['bytesSHA256']


def validate_catalog(lock, original_raw, candidate_raw, uid_for, transition=None, *,
                     sizing=None, package=None, site=None, images=None):
    if sizing is not None:
        retained = _check_sizing(lock, original_raw, candidate_raw, transition, package, sizing, site, images)
        # The projected rows preserve every site and image binding. Recheck
        # the original site admission, including live storage UIDs, without
        # granting any Guest or Foundation material transition in this step.
        return _validate_release_catalog(lock, original_raw, original_raw, uid_for, None, retained=retained)
    return _validate_release_catalog(lock, original_raw, candidate_raw, uid_for, transition)


def _validate_release_catalog(lock, original_raw, candidate_raw, uid_for, transition, *, retained=None):
    key, release = release_scope(lock)
    selected = json.loads(candidate_raw)
    require(selected.get('protocol_version') == 3, 'Expected runtime Catalog v3')
    if original_raw != candidate_raw:
        # A legacy C1 or Guest transition is not authority to install a sizing
        # matrix. The qualified Compact append path still owns its own rows.
        def matrices(catalog):
            return [r for r in catalog['releases'] if 'compute_sizing' in r and
                    (key == 'c1Release' or r['creation'].get('flavor_id') == 'standard')]
        require(canonical(matrices(selected)) == canonical(matrices(json.loads(original_raw))),
                'Ordinary sizing needs a separate reviewed projection')
    if key == 'c1Release':
        return
    has_extra = any(r['creation']['flavor_id'] not in ('standard','guest-hugetlb') for r in selected['releases'])
    guest_successor = 'guestRelease' in lock and not has_extra
    if guest_successor:
        from standard_guest_successor import validate
        validate(lock,json.loads(original_raw),selected,transition,original_raw)
    elif has_extra and retained is not None and 'qualifiedComputeProfiles' not in lock:
        # In-place site additions are not portable pool grants. Only the
        # pre-existing, independently pinned bytes may enter the wiring checks.
        require(transition is None and original_raw == candidate_raw
                and sha256(original_raw).hexdigest() == retained, 'Retained site catalog changed')
    elif has_extra:
        from standard_compute_profiles import pool_binding,validate_additions
        require('qualifiedComputeProfiles' in lock,
                'Additional compute profiles require a qualified package and an established four-row Catalog')
        validate_additions(pool_binding(lock),json.loads(original_raw),selected)
        if transition:
            previous = json.loads(original_raw)
            require(transition['bytesSHA256'] == sha256(original_raw).hexdigest()
                    and transition['canonicalSHA256'] == sha256(canonical(previous)).hexdigest()
                    and transition['count'] == len(previous['releases']), 'Foundation held another original Catalog')
    else:
        require(sha256(candidate_raw).hexdigest() == release.get('siteCatalogSHA256')
                and all(r['creation']['flavor_id'] in ('standard','guest-hugetlb') for r in json.loads(original_raw)['releases']),
                'Dual release requires the exact site-bound four-flavor Catalog bytes')
    def rows(catalog):
        result = {}
        for row in catalog['releases']:
            c = row['creation']
            identity = c['postgres_version'], c['flavor_id']
            require(identity not in result, 'Duplicate runtime flavor')
            result[identity] = row
        return result
    original = json.loads(original_raw)
    held, wanted = rows(original), rows(selected)
    require(has_extra or set(wanted) == {(major, flavor) for major in (17, 18) for flavor in ('standard', 'guest-hugetlb')},
            'Expected four runtime flavors')
    verified = {}
    material_fields = (('image',), ('vm','kernel_image'), ('vm','runner_image'),
                       ('vm','generic_guest','supply','qualifier_image'), ('vm','generic_guest','policy_templates','templates'))
    if transition and not has_extra and not guest_successor:
        ordinary = dict(selected, releases=[r for r in selected['releases'] if r['creation']['flavor_id']=='standard'])
        require(transition['bytesSHA256'] == sha256(original_raw).hexdigest()
                and transition['canonicalSHA256'] == sha256(canonical(original)).hexdigest()
                and transition['candidateC1SHA256'] == sha256(canonical(ordinary)).hexdigest()
                and transition['count'] == len(held) == 2, 'Foundation transition hashes do not match the actual Catalogs')
    for (major, flavor), row in wanted.items():
        old = held.get((major, flavor if guest_successor else 'standard'))
        require(old, 'Original ordinary flavor is absent')
        if flavor == 'standard' and old != row and not guest_successor:
            require(transition, 'Original ordinary flavor differs from the selected site')
            projected = copy.deepcopy(old)
            for path in material_fields:
                old_value, new_value = projected['creation'], row['creation']
                for field in path[:-1]:
                    old_value,new_value=old_value[field],new_value[field]
                old_value[path[-1]]=copy.deepcopy(new_value[path[-1]])
            require(projected == row, 'Ordinary Catalog change exceeds the approved material fields')
        current, previous = row['creation'], old['creation']
        storage, vm, old_vm = current['storage'], current['vm'], previous['vm']
        require(row['region'] == old['region'] and current['namespace'] == previous['namespace']
                and vm['placement']['allowed_node_names'] == old_vm['placement']['allowed_node_names'],
                'Catalog is bound to a different region, namespace or placement')
        supply, old_supply = [v['generic_guest']['supply'] for v in (vm, old_vm)]
        require(all(supply[k] == old_supply[k] for k in ('agent_namespace', 'platform_namespace', 'host_leases', 'node_read_cluster_role'))
                and all(storage[k] == previous['storage'][k] for k in ('credential_namespace', 'service_name', 'service_uid',
                        'credential_secret_name', 'credential_secret_uid')), 'Catalog Host or storage binding differs')
        for kind, ns, name, expected in (
            ('service', current['namespace'], storage['service_name'], storage['service_uid']),
            ('secret', storage['credential_namespace'], storage['credential_secret_name'], storage['credential_secret_uid']),
        ):
            if (kind, ns, name) not in verified:
                verified[kind, ns, name] = uid_for(kind, ns, name)
            require(expected and verified[kind, ns, name] == expected, 'Original site storage UID changed')


def candidate_values(installed, images, catalog_secret, *, enable_pitr=False):
    wanted = copy.deepcopy(installed)
    wanted['api']['image']['reference'] = images['api']
    wanted['web']['image']['reference'] = images['web']
    require(wanted['dsga']['runtimeCatalogSecret'], 'Installed API must already use a bound runtime Catalog')
    wanted['dsga']['runtimeCatalogSecret'] = catalog_secret
    if enable_pitr:
        require(wanted['api'].get('creationEnabled') is True and wanted['api'].get('pitrEnabled', False) is False,
                'Historical restore activation requires enabled creation and disabled PITR')
        wanted['api']['pitrEnabled'] = True
    return wanted


def pitr_env(container, enabled):
    name = 'NEON_V2_PITR_ENABLED'
    expected = {'name': name, 'value': 'true' if enabled else 'false'}
    entries = [entry for entry in container.get('env', []) if entry['name'] == name]
    require(entries == [expected], 'Historical restore workload setting differs from the reviewed policy')
    return entries[0]


def reset_chart_label(before, after, old_chart, new_chart):
    old_labels = before.get('labels', {})
    new_labels = after.get('labels', {})
    if old_labels.get('helm.sh/chart') == new_labels.get('helm.sh/chart'):
        return False
    require(old_labels.get('helm.sh/chart') == old_chart and new_labels.get('helm.sh/chart') == new_chart,
            'Unexpected chart label transition')
    new_labels['helm.sh/chart'] = old_chart
    return True


def container_for(obj, role):
    matches = [item for item in obj['spec']['template']['spec']['containers'] if item['name'] == role]
    require(len(matches) == 1, f'Missing or duplicate {role} container')
    return matches[0]


def catalog_ref(container):
    refs = [entry for entry in container.get('env', []) if entry['name'] == 'NEON_DSGA_RUNTIME_CATALOG']
    require(len(refs) == 1 and set(refs[0]) == {'name', 'valueFrom'}
            and set(refs[0]['valueFrom']) == {'secretKeyRef'}, 'Expected one API Secret key reference')
    return refs[0]['valueFrom']['secretKeyRef']


def control_changes(previous, candidate, namespace, release, old_chart, new_chart, images, old_secret, new_secret,
                    *, enable_pitr=False):
    old, new = objects(previous, namespace), objects(candidate, namespace)
    require(old.keys() == new.keys(), 'Upgrade would create or remove a release object')
    workloads = {}
    label_changes = []
    for key, original in old.items():
        updated = copy.deepcopy(new[key])
        fields = []
        if reset_chart_label(original['metadata'], updated['metadata'], old_chart, new_chart):
            fields.append('metadata.labels')
        template = original.get('spec', {}).get('template', {})
        target_template = updated.get('spec', {}).get('template', {})
        if reset_chart_label(template.get('metadata', {}), target_template.get('metadata', {}), old_chart, new_chart):
            fields.append('spec.template.metadata.labels')
        if fields:
            label_changes.append({'kind': key[1], 'name': key[3], 'fields': fields})
        labels = template.get('metadata', {}).get('labels', {})
        role = labels.get('app.kubernetes.io/component')
        if (key[:3] == ('apps/v1', 'Deployment', namespace)
                and labels.get('app.kubernetes.io/instance') == release and role in images):
            require(role not in workloads, f'Duplicate {role} Deployment')
            before = container_for(original, role)
            after = container_for(updated, role)
            require(after['image'] == images[role], f'Unexpected candidate image for {role}')
            workloads[role] = {'name': key[3], 'previous': before['image'], 'candidate': after['image']}
            after['image'] = before['image']
            if enable_pitr and role in ('api', 'worker'):
                pitr_env(before, False)
                pitr_env(after, True)['value'] = 'false'
            if role == 'api':
                previous_ref, candidate_ref = catalog_ref(before), catalog_ref(after)
                require(previous_ref == {'name': old_secret, 'key': 'catalog.json'}
                        and candidate_ref == {'name': new_secret, 'key': 'catalog.json'},
                        'API would read an unreviewed Catalog or key')
                candidate_ref['name'] = previous_ref['name']
        require(updated == original, f'Unexpected change to {key[1]} {key[3]}')
    require(set(workloads) == set(images) == {'api', 'worker', 'web'}, 'Missing expected control workloads')
    return {'objects': len(old), 'workloads': workloads, 'chartLabelChanges': label_changes}


def _check_pool_catalog(catalog, bindings, namespace):
    """Each retained flavor must name the full activated pool, exactly once."""
    from standard_compute_promotion import _fixed_retained
    _fixed_retained(catalog)
    rows = catalog['releases']
    require(bindings, 'Expected a bound scheduler pool')
    leases = sorted(b['lease_name'] for b in bindings.values())
    for row in rows:
        creation = row['creation']
        vm = creation['vm']
        refs = vm['generic_guest']['supply']['host_leases']
        names = vm['placement']['allowed_node_names']
        require(creation['namespace'] == namespace and type(names) is list and sorted(names) == sorted(bindings)
                and type(refs) is list and all(set(r) == {'namespace', 'name'} and r['namespace'] == namespace for r in refs)
                and sorted(r['name'] for r in refs) == leases, 'Catalog does not cover the original scheduler pool')


def require_pool_guards(pool, resources):
    """A hand-picked subset cannot stand in for the complete set of protected UIDs."""
    require(pool, 'Missing reviewed Host bindings')
    for name, entry in pool.items():
        b = entry['binding']
        # The existing inventory uses the workload namespace as a lookup key
        # for cluster-scoped Nodes. uid_for omits -n on the actual Node GET.
        require(b['node_name'] == name and resources.get(('node', b['namespace'], name)) == b['node_uid']
                and resources.get(('lease', b['namespace'], b['lease_name'])) == b['lease_uid'],
                'Protect every original Node and Host Lease UID in the sizing review')


def check_pool_progress(prior, latest):
    """Accept renewal and forward accounting. Never accept a replaced or regressed ledger."""
    from importlib import import_module
    installer = import_module('standard-site')
    require(prior and set(prior) == set(latest), 'Reviewed Host membership changed')
    for name, old in prior.items():
        entry = latest[name]
        first, last = (installer.host_uint(x['sequence']) for x in (old, entry))
        previous, current = (installer.host_uint(x['epoch']) for x in (old, entry))
        require(old['binding'] == entry['binding'] and old['origin'] == entry['origin']
                and first <= last and previous <= current
                and (previous < current or old['holderSHA256'] == entry['holderSHA256'])
                and (first < last or old == entry),
                'Reviewed Host identity, sequence or ownership regressed')


def _pool_progress(models, prior):
    """Retain only immutable identities and fences, without tenant allocations."""
    result = {}
    for name, model in models.items():
        actor = model['lease_floor']
        entry = {'binding': model['binding'], 'origin': model['origin'], 'sequence': model['sequence'],
                 'epoch': actor['epoch'], 'holderSHA256': sha256(canonical(actor['holder_id'])).hexdigest(),
                 'ledgerSHA256': sha256(canonical(model)).hexdigest()}
        result[name] = entry
    if prior is not None:
        check_pool_progress(prior, result)
    return result


def sizing_pool(config, install, receipt, dsga, catalog, read, prior=None):
    """Check the original full domain. Only the scheduler decides live placement and capacity."""
    from importlib import import_module
    import time
    from standard_contract import safe_path
    installer = import_module('standard-site')
    ns = config['namespaces']['workload']
    policy = config['hostPolicy']
    scheduler = dsga['scheduler']
    require(dsga['enabled'] is True and scheduler['enabled'] is True and dsga['vmNamespace'] == ns,
            'Original Host scheduler is unavailable')
    access = installer.host_document(safe_path(install / 'hosts.private.json').read_bytes())['runtime-access']
    rows = installer.physical_bindings(scheduler['nodes'], dsga['hostIdentities'], ns, receipt, access)
    _check_pool_catalog(catalog, {name: row['binding'] for name, row in rows.items()}, ns)
    installer.verify_catalog_budget(catalog, policy)
    raw = safe_path(install / 'initial-host-ledgers.private.json').read_bytes()
    require(installer.host_snapshot_hash(raw, scheduler['nodes']) == receipt.get('physicalHostSnapshotSHA256'),
            'Original Host activation is missing or changed')
    initial = installer.host_document(raw)
    installer.verify_activation_hosts(list(rows.values()), initial, policy)
    leases = sorted(row['binding']['lease_name'] for row in rows.values())

    def observe():
        data = read('-n', ns, 'get', 'leases.coordination.k8s.io', *leases)
        return installer.physical_objects(installer.host_document(data), 'Lease', leases)

    before = observe()
    nodes = installer.physical_objects(installer.host_document(read('get', 'nodes', *sorted(rows))), 'Node', rows)
    after = observe()
    seen = installer.physical_snapshot(rows, policy, before, nodes, after, time.time(), initial)
    return _pool_progress(seen, prior)
