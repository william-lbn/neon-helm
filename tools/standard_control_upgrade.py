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


def site_images(source_lock, registry):
    images = source_lock['c1Release']['workloadImages']
    result = {}
    for role, name in [('api', 'apiWorker'), ('worker', 'apiWorker'), ('web', 'web')]:
        ref = images[name]
        require(re.fullmatch(r'registry\.invalid/[a-z0-9._/-]+@sha256:[a-f0-9]{64}', ref) is not None,
                f'Expected relocatable pinned image for {role}')
        result[role] = registry + '/' + ref.split('/', 1)[1]
    return result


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
