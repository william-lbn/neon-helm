"""Keep a separately approved sizing matrix and its installed storage authority together."""
from base64 import b64decode
from copy import deepcopy
from hashlib import sha256
import json
import re

from standard_acceptance_catalog import catalog_for_acceptance
from standard_b3_release import bind_wiring
from standard_compute_promotion import STANDARD, check_base, identity, image, reference_paths, relocate
from standard_compute_sizing import TEMPLATE
from standard_contract import private_state, safe_path
from standard_control_upgrade import (
    _check_sizing_budget, _validate_release_catalog, canonical, project_sizing,
    require, site_images, validate_catalog as validate_change,
)
from standard_release_profile import PLACEHOLDER, document, encode, pinned, require_document


def _digest(data):
    return sha256(data).hexdigest()


def _object(raw):
    obj = json.loads(raw, object_pairs_hook=require_document)
    require(type(obj) is dict, 'Expected one original document')
    canonical(obj)  # also reject non-finite numbers
    return obj


def _ordinary_sized(catalog):
    return any('compute_sizing' in r and r['creation']['flavor_id'] == 'standard' for r in catalog['releases'])


def _base_projection(template, held):
    """Rebuild the issuer's original rows, never strip arbitrary fields from a live row."""
    from standard_compute_promotion import _fixed_retained
    _, extra = _fixed_retained(held)
    require(_ordinary_sized(held), 'Retention needs an issued ordinary sizing policy')
    if extra:
        indices = [i for i, row in enumerate(held['releases']) if identity(row) in STANDARD]
        core = dict(held, releases=[held['releases'][i] for i in indices])
        restored = _base_projection(template, core)
        base = deepcopy(held)
        for i, row in zip(indices, restored['releases'], strict=True):
            base['releases'][i] = row
        # project_sizing subsequently pins this entire predecessor including
        # all site-only flavors and reproduces the exact issued projection.
        return base
    base = deepcopy(template)
    for i, (row, original) in enumerate(zip(template['releases'], held['releases'], strict=True)):
        require(identity(row) == identity(original), 'Original sizing rows reordered')
        project = image(original['creation']['image'])[0].rsplit('/', 1)[0] + '/'
        base['releases'][i] = bind_wiring(relocate(row, PLACEHOLDER, project), original)
    check_base(template, base)
    return base


def _unchanged(held_raw, candidate_raw, projected):
    require(held_raw == candidate_raw and canonical(_object(held_raw)) == canonical(projected),
            'The target release must reproduce the complete unchanged sizing matrix')


def validate_catalog(lock, original_raw, candidate_raw, uid_for, transition=None, *,
                     sizing=None, package=None, site=None, images=None, scope, catalog_file):
    """Only an unchanged control release can retain an existing ordinary matrix."""
    if not _ordinary_sized(_object(original_raw)):
        require(sizing is None or scope == 'catalog-only', 'First activation requires Catalog-only review')
        return validate_change(lock, original_raw, candidate_raw, uid_for, transition,
                               sizing=sizing, package=package, site=site, images=images)
    require(scope == 'control-release' and catalog_file is None and transition is None and original_raw == candidate_raw and
            type(sizing) is dict and _digest(encode(lock)) == sizing.get('sourceLockSHA256') and
            images == site_images(lock, site['registry'], site['toolsImage']),
            'Retaining sizing requires an independently approved target and no Catalog change')
    release = lock['dualFlavorRelease']
    template, _ = document(safe_path(package / TEMPLATE), release['profileSHA256'][TEMPLATE])
    base = _base_projection(template, _object(original_raw))
    # project_sizing reopens both approval files, source lock, descriptor,
    # control commit/tree, image and all qualified cases of the target release.
    qualified = project_sizing(package, base, sizing)
    _unchanged(original_raw, candidate_raw, qualified)
    _check_sizing_budget(qualified, encode(qualified), site['hostPolicy'])
    # Preserve the previous Guest material and storage checks on the verified
    # base. Non-Guest issuers additionally pin the precise previous encoding.
    raw = encode(base)
    if len(base['releases']) > len(STANDARD):
        return _validate_release_catalog(lock, raw, raw, uid_for, None, retained=_digest(raw))
    if 'guestRelease' not in lock:
        forms = {raw, canonical(base), json.dumps(base, separators=(',', ':'), allow_nan=False).encode()}
        matches = [v for v in forms if _digest(v) == release.get('siteCatalogSHA256')]
        require(len(matches) == 1, 'Original site Catalog encoding differs from the approved release')
        raw = matches[0]
    return _validate_release_catalog(lock, raw, raw, uid_for, None)


def _created(receipt, kind, namespace, name):
    matches = [v['uid'] for v in receipt['createdResources'] if
               (v['kind'], v.get('namespace'), v['name']) == (kind, namespace, name)]
    require(len(matches) == 1 and type(matches[0]) is str and matches[0],
            'Missing or ambiguous installation resource identity')
    return matches[0]


def _access_role(site):
    # Keep the same truncation and collision guard as standard-site.py.
    raw = site['namespaces']['platform'] + '-' + site['releases']['runtime-access']['release']
    prefix = raw if len(raw) <= 48 else raw[:35].rstrip('-') + '-' + _digest(raw.encode())[:12]
    return prefix + '-nodes'


def _regions(template):
    ordinary = [r for r in template['releases'] if identity(r)[1] == 'standard']
    regions = {identity(r)[0]: r['region'] for r in ordinary}
    require(len(ordinary) == len(regions) and regions and all(regions.values()) and
            all(r['region'] == regions.get(identity(r)[0]) for r in template['releases']),
            'Missing or ambiguous original region')
    return regions


def _distinct_secrets(client, reader, server):
    for key in ('credential_secret_name', 'credential_secret_uid'):
        values = [entry[key] for entry in (client, reader, server)]
        require(all(type(v) is str and v for v in values) and len(set(values)) == len(values),
                'Storage client, observer and server must have distinct identities')


def _installation(install, receipt, site):
    """Check installation files against inputSet and the private post-bind records."""
    install = private_state(install, readonly=True)
    root = install.parent / 'config'
    files = receipt['inputSet']['files']
    require(_digest(canonical(files)[:-1]) == receipt['inputSet']['sha256'] and
            files['site'] == receipt['inputSHA256'] and receipt['site'] == site['name'] and
            receipt['status'] == 'installed' and install.name == 'install' and
            canonical(document(safe_path(install / 'receipt.json'))[0]) == canonical(receipt),
            'Original installation evidence changed')

    def locked(relative, key):
        path = safe_path(root / relative)
        require(path.is_relative_to(root) and pinned(files[key]), 'Unpinned site input')
        return document(path, files[key])[0]

    require(canonical(locked('site.json', 'site')) == canonical(site), 'Site configuration changed')
    core = locked(site['releases']['core']['values'], 'values/core')
    adapter = locked(site['releases']['adapter']['values'], 'values/adapter')
    template = locked(site['catalogTemplate'], 'catalog')
    bound = document(safe_path(install / 'catalog-bound.private.json'))[0]
    observer = document(safe_path(install / 'adapter-bound-values.private.json'))[0]['storageManagement']['profile']
    access = document(safe_path(install / 'hosts.private.json'))[0]['runtime-access']
    ns = site['namespaces']['workload']
    require(access['nodeReadClusterRole'] == _access_role(site)
            and all(site['releases'][name]['namespace'] == ns for name in ('control', 'core', 'adapter')),
            'Runtime access or release namespace changed')
    management = core['storageController']['management']
    profile = adapter['storageManagement']['profile']
    credential = template['releases'][0]['creation']['storage']
    client = credential['credential_secret_name']
    reader = profile['credential_secret_name']
    require(adapter['storageManagement']['enabled'] is True and management['enabled'] is True
            and management['authenticationEnabled'] is True and
            canonical(observer) == canonical(dict(profile, service_uid=observer['service_uid'],
                                                   credential_secret_uid=observer['credential_secret_uid']))
            and observer['service_name'] == management['serviceName'] and observer['service_uid']
            and observer['port'] == management['port'] and observer['credential_secret_name'] == reader != client
            and observer['credential_secret_uid'] == _created(receipt, 'Secret', ns, reader),
            'Storage observer differs from its installation')
    storage = dict(service_name=management['serviceName'], service_uid=observer['service_uid'],
                   credential_namespace=ns, credential_secret_name=client,
                   credential_secret_uid=_created(receipt, 'Secret', ns, client), port=management['port'],
                   protocol_version=credential['protocol_version'])
    server = dict(credential_secret_name=management['authSecret'],
                  credential_secret_uid=_created(receipt, 'Secret', ns, management['authSecret']))
    _distinct_secrets(storage, observer, server)
    return bound, access, storage, observer, server, _regions(template)


def _check_rows(rows, site, regions, role, storage):
    namespaces = site['namespaces']
    project = site['toolsImage'].rsplit('/', 1)[0]
    require(project.startswith(site['registry'] + '/') and role and rows, 'Invalid original site authority')
    for row in rows:
        creation = row['creation']
        supply = creation['vm']['generic_guest']['supply']
        require(creation['namespace'] == namespaces['workload'] and
                row['region'] == regions[creation['postgres_version']] and
                supply['platform_namespace'] == namespaces['platform'] and
                supply['agent_namespace'] == namespaces['agent'] and supply['node_read_cluster_role'] == role and
                canonical(creation['storage']) == canonical(storage) and
                all(image(holder[key])[0].rsplit('/', 1)[0] == project for holder, key in reference_paths(row)),
                'Catalog is outside the installed region, authority, image project or storage identity')


def _live_service(obj, ns, release, storage):
    m, spec = obj['metadata'], obj['spec']
    a = m['annotations']
    require(obj['kind'] == 'Service' and not m.get('deletionTimestamp') and
            (m['namespace'], m['name'], m['uid']) == (ns, storage['service_name'], storage['service_uid']) and
            (a['meta.helm.sh/release-name'], a['meta.helm.sh/release-namespace']) == (release, ns) and
            m['labels']['app.kubernetes.io/managed-by'] == 'Helm' and
            spec['type'] == 'ClusterIP' and spec['selector'] == {'app': 'storage-controller'} and
            len(spec['ports']) == 1 and spec['ports'][0]['protocol'] == 'TCP' and
            spec['ports'][0]['name'] == spec['ports'][0]['targetPort'] == 'https' and
            spec['ports'][0]['port'] == storage['port'], 'Original storage Service changed')


def _credential(read, ns, name, uid, site_name):
    # Only project identity fields into the upgrade process, never data or annotations.
    require(re.fullmatch(r'[a-z0-9][a-z0-9.-]*', name), 'Invalid credential name')
    fields = r'jsonpath={.metadata.uid}{"|"}{.metadata.deletionTimestamp}{"|"}{.metadata.labels.neon\.tech/site-bootstrap}'
    require(read('-n', ns, 'get', 'secret', name, '-o', fields) == (uid + '||' + site_name).encode(),
            'Installed storage credential is missing, replaced or terminating')


def check_site_wiring(install, receipt, site, original, catalog, read):
    bound, access, storage, observer, server, regions = _installation(install, receipt, site)
    ns = site['namespaces']['workload']
    require(original['clusterUID'] == receipt['clusterUID'] and original['namespace'] == ns and
            original['namespaceUID'] == _created(receipt, 'Namespace', None, ns) and
            original['release'] == site['releases']['control']['release'], 'Wrong original namespace or cluster')
    _check_rows(bound['releases'], site, regions, access['nodeReadClusterRole'], storage)
    _check_rows(catalog['releases'], site, regions, access['nodeReadClusterRole'], storage)
    service = _object(read('-n', ns, 'get', 'service', storage['service_name'], '-o', 'json'))
    _live_service(service, ns, site['releases']['core']['release'], storage)
    for entry in (storage, observer, server):
        _credential(read, ns, entry['credential_secret_name'], entry['credential_secret_uid'], site['name'])
    # One digest in the existing approval, no new mutable source of authority.
    return _digest(canonical([receipt, bound, access['nodeReadClusterRole'], storage, observer, server]))


def confirm_held(install, receipt, site, original, name, raw, secret, helm_read):
    """The unchanged Secret must come from installation or a settled control upgrade."""
    meta = secret['metadata']
    require(meta['name'] == name and meta['uid'] == original['catalogUID'] and
            secret['type'] == 'Opaque' and set(secret['data']) == {'catalog.json'} and
            meta['labels']['neon.tech/site-bootstrap'] == site['name'] and
            meta['resourceVersion'] == original['catalogResourceVersion'] and
            b64decode(secret['data']['catalog.json'], validate=True) == raw and
            _digest(raw) == original['catalogSHA256'], 'Retained Catalog changed')
    proof = catalog_for_acceptance(install / 'receipt.json', receipt, site['releases']['control'],
                                   secret, original['namespaceUID'], helm_read)
    if proof['source'] == 'install':
        held = document(safe_path(install / 'catalog-bound.private.json'))[0]
        require(canonical(_object(raw)) == canonical(held), 'Original installation Catalog differs')
    else:
        require(proof['source'] == 'standard-control-upgrade' and proof['revision'] == original['revision'],
                'Unknown Catalog source')


def retained_hosts(install, site, helm):
    """Preserving the Secret does not create a new Foundation transition."""
    config = site['releases']['autoscaler']
    release = config['release']
    ns = config['namespace']

    def current():
        latest = json.loads(helm('history', release, '-n', ns, '-o', 'json'))[-1]
        require(latest['status'] == 'deployed', 'Original scheduler is in transition')
        return latest

    before = current()
    dsga = _object(helm('get', 'values', release, '-n', ns, '-o', 'json'))['dsga']
    activated = document(safe_path(install / 'host-activation-values.private.json'))[0]['dsga']

    def domain(value):
        scheduler = value['scheduler']
        return [value['enabled'], value['vmNamespace'], value['hostIdentities'], scheduler['enabled'], scheduler['nodes']]

    require(before == current() and canonical(domain(dsga)) == canonical(domain(activated)),
            'Original scheduler Host bindings differ')
    return dsga
