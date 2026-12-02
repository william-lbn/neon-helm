#!/usr/bin/env python3
"""Prepare or reconcile an existing site's dedicated Console certificate before its Helm update."""
import argparse
import base64
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import secrets
import subprocess

from standard_console import console_identity, install_console_certificate
from standard_contract import atomic_json, lock_state, private_state, safe_path


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read(path):
    return json.loads(safe_path(path).read_bytes())


def digest(raw):
    return sha256(raw).hexdigest()


def command(*args, input=None):
    result = subprocess.run(args, input=input, capture_output=True, timeout=30)
    require(result.returncode == 0, f'{Path(args[0]).name} {args[1]} failed with exit {result.returncode}')
    return result.stdout


def kube(*args, input=None):
    raw = command('kubectl', '--request-timeout=14s', *args, '-o', 'json', input=input)
    return json.loads(raw) if raw else None


class Certificate:
    def __init__(self, state, config, binding, identity):
        self.state, self.config, self.binding, self.identity = state, config, binding, identity
        self.path = state / 'receipt.json'
        self.report = read(self.path) if self.path.is_file() else {
            'status':'prepared', 'operation':secrets.token_hex(16), 'site':config['name'],
            'clusterUID':binding['clusterUID'], 'namespaceUID':binding['namespaceUID'],
            'release':binding['release'], 'binding':binding, 'createdResources':[]}
        require(self.report['binding'] == binding, 'The original installation, Service or requested origin changed')

    command = staticmethod(command)

    def rootCA(self, name):
        # Same leaf and trust-anchor policy as a fresh standard installation.
        file = Path(__file__).with_name('standard-site.py')
        spec = importlib.util.spec_from_file_location('standard_site', file)
        site = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(site)
        return site.Site.rootCA(self, name)

    def save(self):
        atomic_json(self.path, self.report)

    def get(self):
        return kube('-n', self.binding['namespace'], 'get', 'secret', self.identity['secret'], '--ignore-not-found')

    def verify(self, item):
        m = item['metadata']
        require(item.get('immutable') is True and item['type'] == 'kubernetes.io/tls' and
                m['namespace'] == self.binding['namespace'] and m['name'] == self.identity['secret'] and
                not m.get('deletionTimestamp') and m['annotations'].get('neon.tech/console-certificate-operation') == self.report['operation'] and
                m.get('ownerReferences') == [self.binding['owner']] and set(item['data']) == {'tls.crt','tls.key'},
                'Console certificate belongs to another operation or Service')
        for k, v in self.report['fileDigests'].items():
            require(digest(base64.b64decode(item['data'][k],validate=True)) == v, 'Bound certificate material changed')
        require(digest((self.state/'pki/console-root.crt').read_bytes()) == self.report['caSHA256'],
                'Local Console CA changed')
        return item

    def secret(self, name, data, *, type, immutable):
        require(name == self.identity['secret'] and type == 'kubernetes.io/tls' and immutable, 'Unexpected TLS identity')
        require(self.report['status'] == 'prepared' and self.get() is None, 'Inspect the existing certificate operation')
        self.report.update(status='create-submitted', fileDigests={k:digest(v.encode()) for k,v in data.items()},
                           caSHA256=digest((self.state/'pki/console-root.crt').read_bytes()))
        self.save()
        obj = {'apiVersion':'v1','kind':'Secret','metadata':{'name':name,'namespace':self.binding['namespace'],
               'annotations':{'neon.tech/console-certificate-operation':self.report['operation']},
               'ownerReferences':[self.binding['owner']]}, 'type':type,'immutable':True,'stringData':data}
        return self.verify(kube('create', '-f', '-', input=json.dumps(obj).encode()))

    def reconcile(self):
        item = self.get()
        require(item is not None, 'Original Secret creation has no observed result; inspect the original submission')
        uid = self.verify(item)['metadata']['uid']
        require(self.report.get('consoleAccess',{}).get('secretUID',uid) == uid, 'Original TLS Secret UID changed')
        if self.report['status'] == 'certificate-ready':
            return
        self.report.update(status='certificate-ready',consoleAccess={'secret':self.identity['secret'],
                           'origin':self.identity['origin'],'secretUID':uid,'caSHA256':self.report['caSHA256']},
                           createdResources=[{'kind':'Secret','namespace':self.binding['namespace'],
                                             'name':self.identity['secret'],'uid':uid}])
        self.save()

    def prepare(self):
        if self.report['status'] == 'prepared':
            require(self.get() is None, 'Another Console TLS Secret already exists')
            pki = safe_path(self.state / 'pki')
            if pki.exists():
                require(self.path.is_file(), 'Local PKI predates this certificate operation')
                private_state(pki, readonly=True)
                pki.rename(self.state / ('incomplete-pki-' + secrets.token_hex(8)))
            self.save()
            install_console_certificate(self, self.identity)
        self.reconcile()


def main(args):
    os.umask(0o077)
    site = safe_path(args.site_operation)
    config = read(site/'config/site.json')
    original = read(site/'install/receipt.json')
    rel = config['releases']['control']
    ns, name = rel['namespace'], rel['release']
    os.environ['KUBECONFIG'] = str(safe_path(config['kubeconfig']))
    require(original['status']=='installed' and original['site']==config['name'] and
            original['inputSHA256']==digest((site/'config/site.json').read_bytes()), 'Original installation input differs')
    cluster = kube('get','ns','kube-system')['metadata']['uid']
    uid = kube('get','ns',ns)['metadata']['uid']
    require(cluster == original['clusterUID'] and any(r['kind']=='Namespace' and r['name']==ns and r['uid']==uid
            for r in original['createdResources']), 'Wrong cluster or namespace')
    service = kube('-n',ns,'get','service',name+'-web')
    meta = service['metadata']
    require(meta['annotations']['meta.helm.sh/release-name']==name and
            meta['annotations']['meta.helm.sh/release-namespace']==ns and not meta.get('deletionTimestamp'),
            'Web Service is outside the installed control release')
    service_config = {'type':service['spec']['type']}
    port, = service['spec']['ports']
    if service_config['type'] == 'NodePort':
        service_config['nodePort'] = port['nodePort']
    identity = console_identity(args.origin,service_config,config['name'])
    owner = {'apiVersion':'v1','kind':'Service','name':meta['name'],'uid':meta['uid']}
    binding = {'clusterUID':cluster,'namespaceUID':uid,'namespace':ns,'release':name,
               'owner':owner,'origin':identity['origin'],'secret':identity['secret']}
    state = private_state(args.state)
    with lock_state(state):
        job = Certificate(state,config,binding,identity)
        if args.action == 'prepare':
            job.prepare()
        else:
            require(job.report['status'] != 'prepared', 'No certificate creation has been submitted')
            job.reconcile()
        print(json.dumps({'status':job.report['status'],'release':name,**job.report['consoleAccess']}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('prepare','inspect'))
    parser.add_argument('--site-operation',type=Path,required=True)
    parser.add_argument('--state',type=Path,required=True)
    parser.add_argument('--origin',required=True)
    main(parser.parse_args())
