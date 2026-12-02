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


def validate_catalog(lock, original_raw, candidate_raw, uid_for):
    key, release = release_scope(lock)
    selected = json.loads(candidate_raw)
    require(selected.get('protocol_version') == 3, 'Expected runtime Catalog v3')
    if key == 'c1Release':
        return
    require(sha256(candidate_raw).hexdigest() == release.get('siteCatalogSHA256'),
            'Dual release requires the exact site-bound four-flavor Catalog bytes')
    def rows(catalog):
        result = {}
        for row in catalog['releases']:
            c = row['creation']
            identity = c['postgres_version'], c['flavor_id']
            require(identity not in result, 'Duplicate runtime flavor')
            result[identity] = row
        return result
    held, wanted = rows(json.loads(original_raw)), rows(selected)
    require(set(wanted) == {(major, flavor) for major in (17, 18) for flavor in ('standard', 'guest-hugetlb')},
            'Expected four runtime flavors')
    verified = {}
    for (major, flavor), row in wanted.items():
        old = held.get((major, 'standard'))
        require(old and (flavor != 'standard' or old == row), 'Original ordinary flavor differs from the selected site')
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


def candidate_values(installed, images, catalog_secret):
    wanted = copy.deepcopy(installed)
    wanted['api']['image']['reference'] = images['api']
    wanted['web']['image']['reference'] = images['web']
    require(wanted['dsga']['runtimeCatalogSecret'], 'Installed API must already use a bound runtime Catalog')
    wanted['dsga']['runtimeCatalogSecret'] = catalog_secret
    return wanted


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


def control_changes(previous, candidate, namespace, release, old_chart, new_chart, images, old_secret, new_secret):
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
            if role == 'api':
                previous_ref, candidate_ref = catalog_ref(before), catalog_ref(after)
                require(previous_ref == {'name': old_secret, 'key': 'catalog.json'}
                        and candidate_ref == {'name': new_secret, 'key': 'catalog.json'},
                        'API would read an unreviewed Catalog or key')
                candidate_ref['name'] = previous_ref['name']
        require(updated == original, f'Unexpected change to {key[1]} {key[3]}')
    require(set(workloads) == set(images) == {'api', 'worker', 'web'}, 'Missing expected control workloads')
    return {'objects': len(old), 'workloads': workloads, 'chartLabelChanges': label_changes}
