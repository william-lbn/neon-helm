"""Site-bound HTTPS console identity, leaf certificate and acceptance client."""
import hashlib
import http.cookiejar
import ipaddress
import json
import pathlib
import re
import ssl
import urllib.parse
import urllib.request


def console_identity(origin, service, site_name):
    if not isinstance(origin, str) or not re.fullmatch(
            r'https://(?:[a-zA-Z0-9.-]+|\[[0-9a-fA-F:.]+\])(?::[0-9]+)?', origin):
        raise ValueError('consolePublicOrigin must be an exact HTTPS origin')
    url = urllib.parse.urlsplit(origin)
    host = url.hostname
    port = url.port if url.port is not None else 443
    if not host or not 1 <= port <= 65535 or url.netloc.endswith(':') or host == 'localhost':
        raise ValueError('Invalid public console host or port')
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split('.')
        if (len(host) > 253 or all(label.isdigit() for label in labels) or not all(
                re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in labels)):
            raise ValueError('Invalid public console DNS name') from None
        authority, san = host, 'DNS:' + host
    else:
        if address.is_unspecified or address.is_loopback or address.is_link_local or address.is_multicast:
            raise ValueError('Public console requires a routable address')
        authority = f'[{address}]' if address.version == 6 else str(address)
        san = 'IP:' + str(address)
    if service['type'] == 'NodePort' and service['nodePort'] != port:
        raise ValueError('Public console origin must match the declared NodePort')
    origin = 'https://' + authority + (f':{port}' if port != 443 else '')
    suffix = hashlib.sha256((site_name + '/' + origin).encode()).hexdigest()[:16]
    return {'origin': origin, 'san': san, 'secret': 'console-tls-' + suffix}


def install_console_certificate(site, identity, purpose='console', receipt_key='consoleAccess'):
    directory = site.state / 'pki'
    ca_key, ca = site.rootCA(purpose + '-root')
    key, csr, leaf, extensions = [directory / (purpose + '.' + ext) for ext in ('key', 'csr', 'crt', 'cnf')]
    extensions.write_text('basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n'
                          'extendedKeyUsage=serverAuth\nsubjectAltName=' + identity['san'] + '\n')
    site.command('openssl', 'req', '-new', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
                 '-nodes', '-subj', '/CN=Neon ' + purpose.title(), '-keyout', str(key), '-out', str(csr))
    site.command('openssl', 'x509', '-req', '-in', str(csr), '-CA', str(ca), '-CAkey', str(ca_key),
                 '-CAcreateserial', '-days', '365', '-extfile', str(extensions), '-out', str(leaf))
    check = '-verify_ip' if identity['san'].startswith('IP:') else '-verify_hostname'
    site.command('openssl', 'verify', '-purpose', 'sslserver', check, identity['san'].split(':', 1)[1],
                 '-CAfile', str(ca), str(leaf))
    resource = site.secret(identity['secret'], {'tls.crt': leaf.read_text(), 'tls.key': key.read_text()},
                           type='kubernetes.io/tls', immutable=True)
    site.report[receipt_key] = {'origin': identity['origin'], 'secret': identity['secret'],
                                    'secretUID': resource['metadata']['uid'],
                                    'caSHA256': hashlib.sha256(ca.read_bytes()).hexdigest()}
    site.save()


class NoLoginRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def console_client(receipt_file, values, entry, kube):
    receipt_file = pathlib.Path(receipt_file)
    receipt = json.loads(receipt_file.read_text())
    tls_secret = values['web'].get('tlsSecret')
    access = receipt.get('consoleAccess')
    jar = http.cookiejar.CookieJar()
    handlers = [urllib.request.ProxyHandler({}), NoLoginRedirect(), urllib.request.HTTPCookieProcessor(jar)]
    if access or tls_secret:
        if (not access or not tls_secret or access['secret'] != tls_secret or not values['api']['cookieSecure']
                or not any(r['kind'] == 'Secret' and r['namespace'] == entry['namespace']
                           and r['name'] == tls_secret and r['uid'] == access['secretUID']
                           for r in receipt['createdResources'])):
            raise RuntimeError('Installed console TLS identity differs from its receipt')
        base = console_identity(access['origin'], values['service'], receipt['site'])['origin']
        ca = (receipt_file.parent / 'pki' / 'console-root.crt').read_bytes()
        if hashlib.sha256(ca).hexdigest() != access['caSHA256']:
            raise RuntimeError('Console public CA changed since install')
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=ca.decode('ascii'))
        handlers.append(urllib.request.HTTPSHandler(context=context))
    else:
        service = kube('-n', entry['namespace'], 'get', 'service', entry['release'] + '-api')['spec']
        address = ipaddress.ip_address(service['clusterIP'])
        host = f'[{address}]' if address.version == 6 else str(address)
        base = f'http://{host}:{service["ports"][0]["port"]}'
    return base, jar, urllib.request.build_opener(*handlers)
