"""Bind the standard site's Realtime entrance, credential isolation and Writer WAL budget."""

import hashlib
import re

from standard_console import console_identity


LIMITS = ('subscriptionLimit', 'sourceLimit', 'slotWALKeepMiB')
MAX_POSTGRES_INTEGER = 2**31 - 1


def credential_namespace(workload):
    suffix = hashlib.sha256(workload.encode()).hexdigest()[:12]
    return workload[:42].rstrip('-') + '-rtcred-' + suffix


def limits(request):
    if not isinstance(request, dict) or set(request) != set(LIMITS):
        raise ValueError('realtime requires subscriptionLimit, sourceLimit and slotWALKeepMiB')
    if any(type(value) is not int or not 0 < value <= MAX_POSTGRES_INTEGER for value in request.values()):
        raise ValueError('Realtime limits must be positive 32-bit integers')
    return {key: request[key] for key in LIMITS}


def trusted_control(control, config):
    transport = console_identity(config.get('consolePublicOrigin'), control['service'], config['name'])
    api = control['api']
    web = control['web']
    if (web.get('enabled') is False or web.get('tlsSecret') != transport['secret']
            or control['service']['port'] != 443 or api.get('cookieSecure') is not True
            or api.get('pgTLSMode') != 'verify-full' or not api.get('pgCASecret')
            or control['worker'].get('enabled') is not True):
        raise ValueError('Realtime requires the original HTTPS Console, verified Writer TLS and separated Worker')


def validate_catalog(catalog, slot_mib, generate=False):
    releases = catalog.get('releases', [])
    if not releases:
        raise ValueError('Realtime requires a qualified Writer release catalog')
    for release in releases:
        plan = release['creation']
        expected = plan.get('slot_wal_keep_mib')
        guest = plan.get('vm', {}).get('generic_guest')
        if not guest or (expected not in (None, slot_mib) if generate else expected != slot_mib):
            raise ValueError('Each Realtime Writer release must bind the declared finite WAL budget to a generic Guest')
    if generate:
        for release in releases:
            release['creation']['slot_wal_keep_mib'] = slot_mib


def configure(control, config, catalog, request):
    policy = limits(request)
    trusted_control(control, config)
    keys = control['backendCredentials']
    if keys.get('labHTTP'):
        raise ValueError('Realtime requires production Backend credentials')
    namespace = credential_namespace(config['namespaces']['workload'])
    if namespace in config['namespaces'].values():
        raise ValueError('Realtime credential namespace must belong exclusively to this site')
    name = keys.get('existingSecret') or 'neon-backend-keyring'
    if not re.fullmatch(r'[a-z0-9](?:[-a-z0-9]*[a-z0-9])?', name) or len(name) > 63:
        raise ValueError('Realtime requires a valid site Backend keyring name')
    validate_catalog(catalog, policy['slotWALKeepMiB'], generate=True)
    config['namespaces']['realtime'] = namespace
    config['realtime'] = policy
    keys.update(enabled=True, existingSecret=name, labHTTP=False)
    control['realtime'] = dict(enabled=True, credentialNamespace=namespace,
                               subscriptionLimit=policy['subscriptionLimit'], sourceLimit=policy['sourceLimit'])


def validate_site(site, catalog):
    values = site.values.get('control', {}).get('realtime', {})
    if 'realtime' not in site.config:
        if site.config.get('namespaces', {}).get('realtime') or values.get('enabled'):
            raise ValueError('Realtime requires a corresponding standard site input')
        return
    control = site.values['control']
    namespace = site.ns.get('realtime')
    policy = limits(site.config['realtime'])
    trusted_control(control, site.config)
    keys = control['backendCredentials']
    if (namespace != credential_namespace(site.ns['workload'])
            or sum(value == namespace for value in site.ns.values()) != 1
            or values.get('credentialNamespace') != namespace or values.get('enabled') is not True
            or any(values.get(key) != policy[key] for key in ('subscriptionLimit', 'sourceLimit'))
            or keys.get('enabled') is not True or keys.get('labHTTP') or not keys.get('existingSecret')):
        raise ValueError('Frozen Realtime limits, credential namespace or Backend keyring differs from the site')
    validate_catalog(catalog, policy['slotWALKeepMiB'])
    existing = site.get('namespace', namespace)
    if existing and not any(
            row['kind'] == 'Namespace' and row['name'] == namespace and row['uid'] == existing['metadata']['uid']
            for row in site.report['createdResources']):
        raise ValueError('The Realtime credential namespace must be created by this installation')
