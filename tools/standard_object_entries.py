"""Validate and bind direct S3 and MinIO Console listeners to a site."""
import ipaddress
import re
import socket
from urllib.parse import urlsplit

from standard_console import console_identity
from standard_contract import require_node_port_free


def entries_for_site(entries, site, console, console_origin, sql):
    if not isinstance(entries, dict) or set(entries) - {'s3', 'minioConsole'}:
        raise ValueError('Invalid objectEntrances')
    if not entries:
        return {}
    if not console_origin:
        raise ValueError('Object entrances require an explicit HTTPS console identity')
    console_host = urlsplit(console_origin).hostname
    occupied = {item.get('nodePort') for item in (console, sql) if item.get('type') == 'NodePort'}
    result = {}
    for role, entry in entries.items():
        fields = {'origin', 'nodePort'}
        if role == 'minioConsole':
            fields.update({'sourceCIDRs', 'nodeName'})
        if not isinstance(entry, dict) or set(entry) != fields:
            raise ValueError('Missing or unknown object entrance fields for ' + role)
        port = entry['nodePort']
        if type(port) is not int or not 30000 <= port <= 32767 or port in occupied:
            raise ValueError('A unique explicit NodePort is required for ' + role)
        occupied.add(port)
        identity = console_identity(entry['origin'], {'type': 'NodePort', 'nodePort': port}, site)
        host = urlsplit(identity['origin']).hostname
        if role == 's3' and ':' in host:
            raise ValueError('The original S3 listener supports IPv4 and DNS authorities')
        label = 's3' if role == 's3' else 'minio-console'
        item = dict(entry, origin=identity['origin'], tlsSecret=identity['secret'].replace('console-', label + '-', 1))
        if role == 'minioConsole':
            if host == console_host or not re.fullmatch(r'[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?', entry['nodeName']):
                raise ValueError('MinIO Console requires a distinct host and an explicit ingress node')
            cidrs = entry['sourceCIDRs']
            if not isinstance(cidrs, list) or not cidrs or len(cidrs) > 64:
                raise ValueError('Explicit management source CIDRs are required')
            networks = [ipaddress.ip_network(cidr, strict=True) for cidr in cidrs if isinstance(cidr, str)]
            if len(networks) != len(cidrs) or any(n.prefixlen == 0 for n in networks):
                raise ValueError('An unrestricted management allowlist is invalid')
            item['sourceCIDRs'] = [str(n) for n in networks]
        result[role] = item
    if 'minioConsole' in result and 's3' in result and (
            urlsplit(result['minioConsole']['origin']).hostname == urlsplit(result['s3']['origin']).hostname):
        raise ValueError('MinIO management and S3 must use distinct cookie hosts')
    return result


def configure_control(control, entries, console_origin, product):
    if not entries:
        return
    control['objectEntrances'] = dict(entries, consoleOrigin=console_origin)
    if 's3' in entries:
        if not product['enabled'] or not product['existingSecret']:
            raise ValueError('The original restricted product store is required')
        control['backendCredentials'].update(enabled=True, existingSecret='neon-object-backend-keyring')
        storage = control['objectStorage']
        storage.update(enabled=True, existingSecret=product['existingSecret'])
        storage['s3'].update(enabled=True, origin=entries['s3']['origin'], serviceType='ClusterIP', labHTTP=False)


def preflight_entries(site):
    control, core = site.values['control'], site.values['core']
    entries = entries_for_site(site.config.get('objectEntrances', {}), site.config['name'], control['service'],
                               site.config.get('consolePublicOrigin'), site.config.get('sqlService', {}))
    if not entries and not control.get('objectEntrances') and not core['minio'].get('browserRedirectURL'):
        return
    if (not entries or control.get('objectEntrances') != dict(entries, consoleOrigin=site.config['consolePublicOrigin'])
            or core['minio']['service']['type'] != 'ClusterIP'
            or core['minio'].get('browserRedirectURL', '') != entries.get('minioConsole', {}).get('origin', '')):
        raise ValueError('Frozen object entrance identities and raw MinIO service must match the site')
    if 's3' in entries:
        storage, keys, product = control['objectStorage'], control['backendCredentials'], core['minio']['productStorage']
        if (not product['enabled'] or not storage['enabled'] or storage['existingSecret'] != product['existingSecret']
                or not storage['s3']['enabled'] or storage['s3']['serviceType'] != 'ClusterIP'
                or storage['s3']['labHTTP'] or storage['s3']['origin'] != entries['s3']['origin']
                or not keys['enabled'] or keys['existingSecret'] != 'neon-object-backend-keyring' or keys['labHTTP']):
            raise ValueError('Frozen S3 origin, signing keyring and restricted backend do not match')
    services = site.kube('get', 'services', '-A')['items']
    for role, entry in entries.items():
        require_node_port_free(entry['nodePort'], services, role)
        if role == 'minioConsole':
            node = site.kube('get', 'node', entry['nodeName'])
            if node['metadata']['labels'].get('kubernetes.io/hostname') != entry['nodeName']:
                raise ValueError('Management ingress node must match its hostname label')
            host = urlsplit(entry['origin']).hostname
            addresses = {ipaddress.ip_address(a['address']) for a in node['status']['addresses'] if a['type'] == 'InternalIP'}
            resolved = {ipaddress.ip_address(a[4][0]) for a in socket.getaddrinfo(host, entry['nodePort'], type=socket.SOCK_STREAM)}
            if not resolved or not resolved.issubset(addresses):
                raise ValueError('Management origin must resolve to the declared ingress node InternalIP')
