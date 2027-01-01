"""Bind private Functions object delivery to the installed site's services and trust."""

import base64
import hashlib
import ipaddress
import json
import re
import secrets

from standard_branch_relay import DNS_LABEL, issue, service_dns
from standard_realtime import trusted_control


def request_for(config, request):
    if not isinstance(request, dict) or set(request) != {'image', 'dnsService'}:
        raise ValueError('Functions requires a digest-pinned VM image and the site DNS Service')
    dns = request['dnsService']
    if (not isinstance(dns, dict) or set(dns) != {'namespace', 'name'}
            or not all(isinstance(item, str) and DNS_LABEL.fullmatch(item) for item in dns.values())):
        raise ValueError('Specify the DNS Service by name and namespace')
    image = request['image']
    prefix = config['registry'] + '/' + config['imageProject'] + '/control-functions-vm@sha256:'
    if (not isinstance(image, str) or not re.fullmatch(re.escape(prefix) + '[0-9a-f]{64}', image)
            or not re.fullmatch('[a-z0-9][a-z0-9.:/_-]*@sha256:[0-9a-f]{64}', image)):
        raise ValueError('Functions requires the site project control-functions-vm immutable digest')
    return {'image': image, 'dnsService': dict(dns)}


def service_names(control, config):
    ns = config['namespaces']['workload']
    release = config['releases']['control']['release']
    name = (control.get('fullnameOverride') or release + '-control')[:50].removesuffix('-')
    return (service_dns('proxy', ns, config['clusterDomain']),
            service_dns(name + '-functions-artifact', ns, config['clusterDomain']))


def bindings(control, config, policy):
    trusted_control(control, config)
    storage = control['objectStorage']
    settings = control['functions']
    if (config.get('objectStorageTransport') != 'site-tls'
            or config.get('allowLabHTTPObjectStorage') is not False
            or storage.get('enabled') is not True or not storage.get('existingSecret')
            or not storage.get('internalTLS', {}).get('caSecret')):
        raise ValueError('Private Functions require the product object store with site TLS')
    if any(type(control[key].get('replicaCount')) is not int or control[key]['replicaCount'] != 1
           for key in ('api', 'worker')):
        raise ValueError('This Functions runtime requires one API and one separate Worker')
    if (any(settings.get(key, {}).get('enabled') for key in ('edge', 'schedules', 'publicHTTP'))
            or settings.get('publicHTTP', {}).get('origin')):
        raise ValueError('Private triggers cannot enable public networking or schedules')
    proxy, artifact = service_names(control, config)
    identity = json.dumps([config['name'], proxy, artifact, policy], sort_keys=True).encode()
    suffix = hashlib.sha256(identity).hexdigest()[:16]
    return dict(enabled=True, existingConfigSecret='functions-common-' + suffix,
                existingIssuerSecret='functions-issuer-' + suffix,
                proxyCASecret=control['api']['pgCASecret'], proxyCAKey='ca.crt',
                objectEvents=dict(enabled=True, privateOnly=True))


def product_store(control, config, core):
    """Use the site's restricted account even when S3 has no public entrance."""
    minio = core.get('minio', {})
    product = minio.get('productStorage', {})
    name = product.get('existingSecret')
    storage = control['objectStorage']
    trust = storage.get('internalTLS', {})
    origin = minio.get('internalTLS', {})
    server = service_dns('minio', config['namespaces']['workload'], config['clusterDomain'])
    if (product.get('enabled') is not True or not isinstance(name, str) or not name
            or name == minio.get('existingSecret') or not product.get('bucket')
            or not trust.get('caSecret') or trust['caSecret'] != origin.get('caSecret')
            or server != trust.get('minioDNS') or server != origin.get('serverDNS')):
        raise ValueError('Private Functions require the restricted site product store and matching MinIO trust')
    if (storage.get('existingSecret', '') not in ('', name)
            or (storage.get('enabled') is True and storage.get('existingSecret') != name)):
        raise ValueError('Object Storage credential differs from the installed product account')
    return dict(storage, enabled=True, existingSecret=name)


def configure(control, config, request, core):
    policy = request_for(config, request)
    storage = product_store(control, config, core)
    expected = bindings(dict(control, objectStorage=storage), config, policy)
    # Do not change the S3 listener, ingress, origin or credentials of MinIO.
    control['objectStorage'] = storage
    config['functions'] = policy
    control['functions'].update(expected)


def configure_retained(control, config, request, core, target, settlement, identity):
    """First private consumer of a settled store. Use observed IDs, never a bridge or an admin key."""
    from standard_storage_transition import digest

    ns = config['namespaces']['workload']
    release = config['releases']['control']['release']
    if (settlement.get('phase') != 'settled-tls' or settlement.get('pending') is not None
            or settlement.get('targetSHA256') != digest(target)
            or target.get('objects') != {'mode': 'unbound-private'}
            or target.get('clusterDomain') != config['clusterDomain']
            or target['releases']['control']['name'] != release
            or target['releases']['core']['name'] != config['releases']['core']['release']
            or settlement.get('site') != config['name'] or target.get('site') != config['name']
            or settlement.get('namespace') != ns or target.get('namespace') != ns
            or any(not identity.get(k) or identity[k] != settlement.get(k) or identity[k] != target.get(k)
                   for k in ('clusterUID', 'namespaceUID'))):
        raise ValueError('Private delivery must use the settled native TLS site and its original releases')

    material = settlement['material']
    last = settlement['lastProof']
    minio = core['minio']
    product = minio['productStorage']
    bucket = product['bucket']
    inventory = dict(currentKeys=0, bucketSHA256=hashlib.sha256(bucket.encode()).hexdigest())
    native = last.get('minio', {}).get('9000', {})
    if (material.get('unboundProduct') is not True or not last.get('native')
            or digest(last) != settlement.get('settlementProofSHA256')
            or set(last.get('minio', {})) != {'9000'} or native.get('verifiedTLS') is not True
            or native.get('bucketSHA256') != inventory['bucketSHA256']
            or native.get('inventory') != inventory or last.get('objects') != inventory
            or type(last['objects']['currentKeys']) is not int or type(native['inventory']['currentKeys']) is not int
            or bucket != material['productBucket'] or bucket == minio['bucket']
            or minio['bucket'] != material['walBucket'] or minio['existingSecret'] != material['originalRoot']
            or product.get('existingSecret') != material['productFinal']
            or product.get('existingSecret') in (material['originalProduct'], material['originalRoot'])
            or minio['internalTLS'].get('serverSecret') != material['minioLeaf']):
        raise ValueError('The installed product account or its restricted TLS inventory changed')

    storage = control['objectStorage']
    s3 = storage['s3']
    name = (control.get('fullnameOverride') or release + '-control')[:50].rstrip('-')
    if (storage.get('enabled') is not False or storage.get('existingSecret') != '' or storage.get('internalTLS')
            or control['functions'].get('enabled') or control.get('objectEntrances')
            or s3.get('enabled') is not False or s3.get('gatewayService') or s3.get('origin')
            or s3.get('apiListenerEnabled') is not material['listenerPreference']
            or material['s3DNS'] != service_dns(name + '-s3', ns, config['clusterDomain'])):
        raise ValueError('A private first binding cannot replace consumers or open an S3 entrance')
    names = [material[k] for k in ('productFinal', 'productLeaf', 'minioLeaf', 'ca')]
    if len(set(names)) != len(names) or any(not settlement['preparedSecrets'].get(n, {}).get('uid') for n in names):
        raise ValueError('Incomplete private storage credential inventory')

    trust = dict(caSecret=material['ca'], minioDNS=material['minioDNS'],
                 s3DNS=material['s3DNS'], s3ServerSecret=material['productLeaf'])
    candidate = dict(control, objectStorage=dict(storage, internalTLS=trust), functions=dict(control['functions']))
    site = dict(config, objectStorageTransport='site-tls', allowLabHTTPObjectStorage=False)
    configure(candidate, site, request, core)
    control.update(objectStorage=candidate['objectStorage'], functions=candidate['functions'])
    config.update(functions=site['functions'], objectStorageTransport='site-tls', allowLabHTTPObjectStorage=False)


def validate_site(site):
    config = site.config
    # Read-only diagnostics may inspect the registry without control values.
    control = site.values.get('control', {})
    settings = control.get('functions', {})
    if 'functions' not in config:
        if settings.get('enabled') or settings.get('objectEvents', {}).get('enabled'):
            raise ValueError('Functions requires a corresponding site request')
        return set()
    if not control:
        raise ValueError('Functions requires control values')
    policy = request_for(config, config['functions'])
    product_store(control, config, site.values.get('core', {}))
    expected = bindings(control, config, policy)
    if any(json.dumps(settings.get(k), sort_keys=True) != json.dumps(v, sort_keys=True)
           for k, v in expected.items()):
        raise ValueError('Functions values differ from the original private delivery bindings')
    proxy, _ = service_names(control, config)
    port = control['api']['proxyPort']
    if (control['api']['proxyHost'] != proxy or type(port) is not int or not 1 <= port <= 65535
            or port != site.values['core']['proxy']['service']['port']):
        raise ValueError('Functions and the control API must use the same site SQL service')
    return {policy['image']}


def address(service, namespace, name, required, release=None):
    meta, spec = service['metadata'], service['spec']
    if (meta['namespace'] != namespace or meta['name'] != name or not meta.get('uid')
            or meta.get('deletionTimestamp') or spec.get('type') == 'ExternalName'):
        raise ValueError('Functions service identity unavailable')
    if release:
        annotations = meta.get('annotations', {})
        if (annotations.get('meta.helm.sh/release-name') != release
                or annotations.get('meta.helm.sh/release-namespace') != namespace
                or spec.get('selector') != {'app': 'proxy'}):
            raise ValueError('Functions requires the SQL proxy owned by this installation')
    ports = {(p.get('protocol', 'TCP'), p['port']) for p in spec['ports']
             if not release or p.get('name') == 'postgres'}
    ip = ipaddress.IPv4Address(spec['clusterIP'])
    # Match the Go netip.IsPrivate contract. Python is_private also accepts loopback and reserved ranges.
    if not required <= ports or not any(ip in ipaddress.IPv4Network(block) for block in
                                        ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')):
        raise ValueError('Functions requires a private IPv4 ClusterIP with the expected service ports')
    return str(ip)


def platform_input(control, config, proxy_service, dns_service, version):
    policy = config['functions']
    ns = config['namespaces']['workload']
    port = control['api']['proxyPort']
    proxy, artifact = service_names(control, config)
    sql = address(proxy_service, ns, 'proxy', {('TCP', port)}, config['releases']['core']['release'])
    dns = address(dns_service, **policy['dnsService'], required={('UDP', 53), ('TCP', 53)})
    return dict(version=1, key_version=version, vm_image=policy['image'], node_name='',
                proxy_address=f'{sql}:{port}', proxy_hostname=proxy, dns_address=dns,
                artifact_origin=f'https://{artifact}:8790', artifact_bind=':8790',
                mac_key_file='/run/functions-common/backing-mac', guest_ca_file='/run/functions-common/guest-ca.crt',
                proxy_ca_file='/run/functions-proxy/ca.crt', guest_key_file='/run/functions-issuer/guest-ca.key',
                artifact_certificate_file='/run/functions-issuer/artifact-tls.crt',
                artifact_key_file='/run/functions-issuer/artifact-tls.key')


def install(site):
    if not validate_site(site):
        return
    control, config = site.values['control'], site.config
    settings = control['functions']
    dns = config['functions']['dnsService']
    proxy_service = site.kube('-n', site.ns['workload'], 'get', 'service', 'proxy')
    dns_service = site.kube('-n', dns['namespace'], 'get', 'service', dns['name'])
    runtime = platform_input(control, config, proxy_service, dns_service, secrets.token_hex(16))
    _, host = service_names(control, config)
    key, ca = site.rootCA('functions-root')
    leaf = issue(site, ca.parent / 'functions-artifact', host, 'serverAuth', key, ca, 'Functions artifact')
    # Never include the issuer or leaf private keys in the common volume or site report.
    site.secret(settings['existingIssuerSecret'], {
        'guest-ca.key': key.read_text(), 'artifact-tls.crt': leaf['tls.crt'], 'artifact-tls.key': leaf['tls.key']
    }, immutable=True)
    site.secret(settings['existingConfigSecret'], {
        'config.json': json.dumps(runtime, sort_keys=True), 'guest-ca.crt': ca.read_text(),
        'backing-mac': base64.b64encode(secrets.token_bytes(32)).decode('ascii')
    }, immutable=True)
    site.report['functionsTrust'] = dict(proxyServiceUID=proxy_service['metadata']['uid'],
                                         dnsServiceUID=dns_service['metadata']['uid'],
                                         guestCASHA256=hashlib.sha256(ca.read_bytes()).hexdigest(),
                                         image=runtime['vm_image'])
