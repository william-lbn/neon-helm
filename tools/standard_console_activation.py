"""Activate an existing, site-owned HTTPS Console using its original certificate."""
import base64
import copy
import hashlib
import http.client
import json
from http.cookies import SimpleCookie
import ssl
from urllib.parse import urlsplit

import yaml

from standard_console import console_identity
from standard_contract import private_state, safe_path
from standard_control_upgrade import container_for, control_changes, objects, require


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def certificate_binding(state, site, original, values, kubectl):
    directory = private_state(state, readonly=True)
    raw = safe_path(directory / 'receipt.json').read_bytes()
    receipt = json.loads(raw)
    ns, release = original['namespace'], original['release']
    access = receipt['consoleAccess']
    identity = console_identity(access['origin'], values['service'], site)
    require(receipt['status'] == 'certificate-ready' and receipt['site'] == site
            and release == receipt['release'] and all(receipt[k] == original[k] for k in ('clusterUID', 'namespaceUID'))
            and access['secret'] == identity['secret'] and access['origin'] == identity['origin'],
            'Console certificate operation belongs to a different installation')
    service = json.loads(kubectl(['get', 'service', release + '-web', '-o', 'json']))
    meta = service['metadata']
    owner = {'apiVersion': 'v1', 'kind': 'Service', 'name': release + '-web', 'uid': meta['uid']}
    expected = {k: original[k] for k in ('clusterUID', 'namespaceUID', 'namespace', 'release')}
    expected.update(owner=owner, origin=access['origin'], secret=access['secret'])
    require(receipt['binding'] == expected and meta['name'] == owner['name'] and meta['namespace'] == ns
            and not meta.get('deletionTimestamp') and meta['annotations'].get('meta.helm.sh/release-name') == release
            and meta['annotations'].get('meta.helm.sh/release-namespace') == ns, 'Original web Service changed')
    service_spec = service['spec']
    require(service_spec['type'] == values['service']['type'] and len(service_spec['ports']) == 1,
            'Console Service exposure changed')
    if service_spec['type'] == 'NodePort':
        require(service_spec['ports'][0]['nodePort'] == values['service']['nodePort'], 'Original NodePort changed')
    resource = {'kind': 'Secret', 'namespace': ns, 'name': access['secret'], 'uid': access['secretUID']}
    require(receipt['createdResources'] == [resource], 'Unexpected certificate resource identity')
    # Select the public certificate and its ownership on the server. Never request the private key.
    fields = ['.metadata.uid', '.metadata.namespace', '.metadata.name', '.type', '.immutable',
              '.metadata.deletionTimestamp', '.metadata.ownerReferences',
              r'.metadata.annotations.neon\.tech/console-certificate-operation', r'.data.tls\.crt']
    query = 'jsonpath=' + '{"\\n"}'.join('{' + field + '}' for field in fields)
    result = kubectl(['get', 'secret', access['secret'], '-o', query]).decode().split('\n')
    uid, namespace, name, kind, immutable, deleting, owners, operation, encoded = result
    require((uid, namespace, name, kind, immutable, deleting, json.loads(owners), operation) ==
            (resource['uid'], ns, resource['name'], 'kubernetes.io/tls', 'true', '', [owner], receipt['operation']),
            'Live Console certificate Secret or original Service owner changed')
    leaf = base64.b64decode(encoded, validate=True)
    ca = safe_path(directory / 'pki' / 'console-root.crt').read_bytes()
    require(digest(leaf) == receipt['fileDigests']['tls.crt']
            and digest(ca) == access['caSHA256'] == receipt['caSHA256'], 'Prepared Console CA or leaf changed')
    return {'certificateReceiptSHA256': digest(raw), 'certificateOperation': operation, 'consoleAccess': access,
            'service': owner, 'createdResources': [resource], 'leafSHA256': digest(ssl.PEM_cert_to_DER_cert(leaf.decode('ascii')))}, ca


def activation_values(candidate, binding):
    if binding is None:
        return candidate
    values = copy.deepcopy(candidate)
    require(not values['web'].get('tlsSecret') and values['api'].get('cookieSecure') is False
            and not values.get('ingress', {}).get('enabled') and not values.get('objectEntrances'),
            'Expected the original direct HTTP Console without a separate ingress')
    values['api']['cookieSecure'] = True
    values['web']['tlsSecret'] = binding['consoleAccess']['secret']
    values['service']['port'] = 443
    return values


def login_binding(values, ns, installed, kubectl):
    name = values['api']['existingSecret']
    original, = [r for r in installed['createdResources'] if r['kind'] == 'Secret'
                 and r['namespace'] == ns and r['name'] == name]
    live = kubectl(['get', 'secret', name, '-o', 'jsonpath={.metadata.uid}']).decode()
    require(live and live == original['uid'], 'Original Console credential Secret changed')
    return {'secret': name, 'uid':live, 'username':'admin', 'key':'admin-password'}


LISTENER = ('listen 8080 ssl;\n    ssl_protocols TLSv1.2 TLSv1.3;\n'
            '    ssl_certificate /run/neon-web-tls/tls.crt;\n'
            '    ssl_certificate_key /run/neon-web-tls/tls.key;')


def projected_manifest(previous, namespace, binding):
    docs = objects(previous, namespace)
    name = binding['service']['name']
    def resource(api, kind, resource_name=name):
        return docs[(api, kind, namespace, resource_name)]

    config = resource('v1', 'ConfigMap')['data']
    plain = config['nginx.conf']
    require(plain.count('listen 8080;') == 1, 'Unexpected original web listener')
    config['nginx.conf'] = plain.replace('listen 8080;', LISTENER)
    port, = resource('v1', 'Service')['spec']['ports']
    require(port['name'] == port['targetPort'] == 'http', 'Original Service does not expose HTTP')
    port.update(name='https', targetPort='https', port=443)
    web = resource('apps/v1', 'Deployment')
    template = web['spec']['template']
    annotation = template['metadata']['annotations']
    basename = name.removesuffix('-web')
    upstream = plain.replace(basename + '-api:8788', 'neon-control-api:8788').replace(basename + '-ai:8791', 'neon-control-ai:8791')
    # Helm hashes its string before substituting the release's upstream names.
    # YAML literals may have clipped the final newline from that string.
    candidates = {upstream, upstream.rstrip('\n'), upstream.rstrip('\n') + '\n', upstream.rstrip('\n') + '\n\n'}
    raw, = [v for v in candidates if digest(v.encode()) == annotation['checksum/config']]
    annotation['checksum/config'] = digest(raw.replace('listen 8080;', LISTENER).encode())
    spec = template['spec']
    require('fsGroup' not in spec['securityContext'], 'Unexpected original web security context')
    spec['securityContext']['fsGroup'] = 101
    spec['volumes'].append({'name': 'web-tls', 'secret': {'secretName': binding['consoleAccess']['secret'],
        'defaultMode': 288, 'items': [{'key': k, 'path': k} for k in ('tls.crt', 'tls.key')]}})
    container = container_for(web, 'web')
    require(container['ports'] == [{'name': 'http', 'containerPort': 8080}], 'Original HTTP container port differs')
    container['ports'][0]['name'] = 'https'
    container['volumeMounts'].append({'name': 'web-tls', 'mountPath': '/run/neon-web-tls', 'readOnly': True})
    for probe in ('startupProbe', 'readinessProbe', 'livenessProbe'):
        get = container[probe]['httpGet']
        require(get['port'] == 'http' and 'scheme' not in get, 'Original HTTP probe differs')
        get.update(port='https', scheme='HTTPS')
    for role in ('api', 'worker'):
        deploy = resource('apps/v1', 'Deployment', basename + '-' + role)
        setting, = [env for env in container_for(deploy, role)['env'] if env['name'] == 'NEON_COOKIE_SECURE']
        require(setting == {'name':'NEON_COOKIE_SECURE','value':'false'}, 'Original secure-cookie setting differs')
        setting['value'] = 'true'
    return yaml.safe_dump_all(docs.values(), sort_keys=False)


def checked_changes(previous, candidate, namespace, release, old_chart, new_chart, images, old_secret, new_secret,
                    binding=None, *, enable_pitr=False):
    if binding:
        require(old_secret == new_secret, 'A Console activation must retain the existing Catalog')
        previous = projected_manifest(previous, namespace, binding)
    return control_changes(previous, candidate, namespace, release, old_chart, new_chart, images, old_secret, new_secret,
                           enable_pitr=enable_pitr)


def session_cookies(headers):
    cookies = {}
    names = {'neon_v2_session', 'neon_v2_csrf'}
    for header in headers:
        parsed = SimpleCookie()
        parsed.load(header)
        require(len(parsed) == 1, 'Malformed login cookie')
        name, cookie = next(iter(parsed.items()))
        require(name in names and name not in cookies and cookie.value and cookie['secure'] and cookie['path'] == '/'
                and not cookie['domain'] and cookie['samesite'].lower() == 'strict'
                and bool(cookie['httponly']) == (name == 'neon_v2_session'), 'Unsafe or unexpected login cookie')
        cookies[name] = cookie.value
    require(set(cookies) == names, 'Console login did not issue both expected cookies')
    return cookies


def verify_session(binding, ca, login):
    origin = binding['consoleAccess']['origin']
    addr = urlsplit(origin)
    require(addr.scheme == 'https' and digest(ca) == binding['consoleAccess']['caSHA256'], 'Console origin or CA differs')
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_verify_locations(cadata=ca.decode('ascii'))
    versions = set()
    def request(method, path, payload=None, headers=None):
        conn = http.client.HTTPSConnection(addr.hostname, addr.port or 443, context=context, timeout=15)
        try:
            conn.connect()
            require(digest(conn.sock.getpeercert(binary_form=True)) == binding['leafSHA256'], 'Unexpected served Console certificate')
            versions.add(conn.sock.version())
            conn.request(method, path, body=json.dumps(payload).encode() if payload is not None else None,
                         headers={'Content-Type':'application/json', 'Origin':origin, **(headers or {})})
            res = conn.getresponse()
            raw = res.read(65537)
            require(len(raw) < 65537, 'Oversized Console response')
            return res.status, res.headers.get_all('Set-Cookie') or [], json.loads(raw)
        finally:
            conn.close()
    status, headers, response = request('POST', '/auth/login', login)
    require(status == 200, f'Existing Console login returned HTTP {status}')
    cookies = session_cookies(headers)
    auth = {'Cookie': '; '.join(k + '=' + v for k, v in cookies.items())}
    csrf = dict(auth, **{'X-CSRF-Token': cookies['neon_v2_csrf']})
    try:
        identity = response['user']
        require(identity['id'] and identity['username'] == login['username'], 'Wrong original Console account')
        status, _, who = request('GET', '/api/v1/session', headers=auth)
        require(status == 200 and who['user'] == identity, 'Authenticated session user differs')
        status, _, rejection = request('POST', '/auth/logout', headers=auth)
        require(status == 403 and rejection.get('code') == 'csrf_failed', 'Expected native CSRF rejection')
    finally:
        status, _, logout = request('POST', '/auth/logout', headers=csrf)
        require(status == 200 and logout.get('ok') is True, 'Authenticated logout did not settle')
    status, _, _ = request('GET', '/api/v1/session', headers=auth)
    require(status == 401, 'Closed Console session is still active')
    return {'userIDSHA256':digest(identity['id'].encode()), 'tlsVersions': sorted(versions), 'leafSHA256': binding['leafSHA256'],
            'statusCodes': {'login':200, 'session':200, 'missingCSRF':403, 'logout':200, 'closedSession':401},
            'cookies': {'secure':True,'hostOnly':True,'sameSite':'Strict','sessionHttpOnly':True,'csrfReadable':True}}
