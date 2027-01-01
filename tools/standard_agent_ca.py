"""Move existing Agent public CA mounts to immutable references on the operator host.

Call plan() with the release values, the live ConfigMap and the live DaemonSet.
Submit only the returned CA objects using create, never apply or overwrite.
Check each readback with verify() immediately before the server-side Helm upgrade.
Never store the plans, ConfigMap contents or Secret responses in operation logs.
"""
import base64
import copy
import hashlib
import json
import re
import ssl


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def projection(namespace, uid, pem):
    for value in (namespace, uid):
        require(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9.-]+', value),
                'invalid tenant identity')
    require(isinstance(pem, str) and pem.isascii(), 'invalid trust data')
    # Require exact PEM boundaries. OpenSSL also accepts trailing non-certificate data.
    blocks = re.findall(r'-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\n]+\n-----END CERTIFICATE-----(?:\n|\Z)', pem)
    require(blocks and ''.join(blocks) == pem, 'public certificates only')
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations(cadata=pem)
        require(ctx.cert_store_stats()['x509_ca'] == len(blocks), 'distinct CA certificates required')
    except ssl.SSLError:
        raise ValueError('unreadable CA certificate') from None
    pin = hashlib.sha256((namespace + '\n' + uid + '\n' + pem).encode('ascii')).hexdigest()
    return {'apiVersion': 'v1', 'kind': 'Secret', 'type': 'Opaque', 'immutable': True,
            'metadata': {'name': 'dsga-ca-' + pin[:54],
                         'annotations': {'neon.tech/public-ca-binding': pin}},
            'data': {'ca.crt': base64.b64encode(pem.encode('ascii')).decode('ascii')}}


def verify(expected, live):
    meta, original = live['metadata'], expected['metadata']
    require(meta.get('uid') and not meta.get('deletionTimestamp') and
            all(meta.get(k) == original[k] for k in ('name', 'namespace')) and
            all(meta.get('annotations', {}).get(k) == v for k, v in original['annotations'].items()) and
            live.get('immutable') is True and not live.get('stringData') and
            all(live.get(k) == expected[k] for k in ('apiVersion', 'kind', 'type', 'data')),
            'CA projection changed or not immutable')
    return meta['uid']


def plan(settings, cm, daemon, release_name, release_namespace):
    result = copy.deepcopy(settings)
    seen = set()
    for obj, name, kind in ((cm, 'autoscaler-agent-config', 'ConfigMap'),
                            (daemon, 'autoscaler-agent', 'DaemonSet')):
        meta = obj['metadata']
        annotations = meta['annotations']
        require(obj['kind'] == kind and meta['name'] == name and meta.get('uid') and
                meta['uid'] not in seen and not meta.get('deletionTimestamp') and
                meta['namespace'] == cm['metadata']['namespace'] and
                meta['labels']['app.kubernetes.io/managed-by'] == 'Helm' and
                annotations['meta.helm.sh/release-name'] == release_name and
                annotations['meta.helm.sh/release-namespace'] == release_namespace,
                'unowned or terminating Agent resource')
        seen.add(meta['uid'])
    template = daemon['spec']['template']
    annotations = template['metadata']['annotations']
    raw = cm['data']['config.json']
    require(annotations['checksum/runtime-config'] in {
        hashlib.sha256(value.encode()).hexdigest() for value in (raw, raw.removesuffix('\n'))},
        'Agent configuration drift')
    dsga = json.loads(raw)['dsga']
    sites = settings.get('tenantSites') or {}
    actual = dsga.get('tenantSites') or {}
    require(sites.keys() == actual.keys() and
            settings.get('legacySiteNamespace', '') == dsga.get('legacySiteNamespace', ''),
            'tenant binding set changed')
    pod = template['spec']
    agent, = [c for c in pod['containers'] if c['name'] == 'autoscaler-agent']
    trust = []
    for namespace, original in sites.items():
        identity = {k: original[k] for k in ('namespaceUID', 'gatewayService',
                                             'runtimeSelectionNamespace', 'prewarmOwnerPublicKey')}
        runtime = actual[namespace]
        require(identity == {k: v for k, v in runtime.items() if k != 'managementCAFile'},
                'runtime tenant identity differs')
        if 'caPEM' not in original:
            require(original.keys() - identity.keys() == {'managementCASecret', 'managementCAKey'},
                    'ambiguous tenant reference')
            continue  # Native sources stay bound to their exact original volume by the chart.
        require(original.keys() - identity.keys() == {'caPEM'}, 'ambiguous public CA source')
        key = namespace + '.crt'
        path = '/etc/autoscaler-agent-config/' + key
        require(runtime['managementCAFile'] == path, 'unrecognized tenant CA path')
        mount, = [m for m in agent['volumeMounts']
                  if m['mountPath'] == path or path.startswith(m['mountPath'].rstrip('/') + '/')]
        volume, = [v for v in pod['volumes'] if v['name'] == mount['name']]
        cfg = volume['configMap']
        require(mount['mountPath'] == '/etc/autoscaler-agent-config' and mount.get('readOnly') is True
                and not mount.get('subPath') and not mount.get('subPathExpr')
                and cfg['name'] == cm['metadata']['name'] and not cfg.get('optional') and not cfg.get('items'),
                'ambiguous original CA mount')
        pem = cm['data'][key]
        require(original['caPEM'].strip() == pem.strip(), 'public CA content drift')
        secret = projection(namespace, original['namespaceUID'], pem)
        secret['metadata']['namespace'] = cm['metadata']['namespace']
        trust.append(secret)
        result['tenantSites'][namespace] = dict(identity, managementCASecret=secret['metadata']['name'],
                                                 managementCAKey='ca.crt')
    if trust:
        # Helm's toJson uses the Go JSON encoder including HTML escaping.
        old = json.dumps(sites, separators=(',', ':'), sort_keys=True, ensure_ascii=False)
        for c in '<>&\u2028\u2029':
            old = old.replace(c, '\\u%04x' % ord(c))
        require(annotations['checksum/tenant-site-trust'] == hashlib.sha256(old.encode()).hexdigest(),
                'original CA binding checksum differs')
    return result, trust
