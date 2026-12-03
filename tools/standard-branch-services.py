#!/usr/bin/env python3
"""Prepare and bind branch TLS on a retained release after its Console migration settles."""
import argparse
import base64
import importlib.util
import json
import os
import pathlib
import re
import tempfile

from standard_branch_relay import bind_branch, configure_branch_services, install_branch_trust, retained_cluster_domain, service_dns, sha
from standard_console import console_client
from standard_contract import atomic_json, lock_state, private_state, safe_path

spec = importlib.util.spec_from_file_location('site_installer', pathlib.Path(__file__).with_name('standard-site.py'))
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class RetainedSite:
    command = installer.Site.command
    private = installer.Site.private
    secret = installer.Site.secret
    create = installer.Site.create
    get = installer.Site.get
    kube = installer.Site.kube
    rootCA = installer.Site.rootCA

    def save(self):
        atomic_json(self.receipt, self.report)

    def public_field(self, name, field):
        return self.command('kubectl', '-n', self.ns['workload'], 'get', 'secret', name,
                            '-o', 'go-template={{'+field+'}}').decode()

    def verify_writer(self, target, api):
        ns = self.ns['workload']
        ca_secret = api['pgCASecret']
        if (api['pgTLSMode'] != 'verify-full' or api['proxyHost'] != service_dns('proxy',ns,self.config['clusterDomain'])
                or self.public_field(ca_secret,'.metadata.uid') != target['writerCAUID']
                or self.public_field(target['proxyTLSSecret'],'.metadata.uid') != target['proxyTLSUID']):
            raise ValueError('Original Proxy TLS identity differs from the retained target')
        ca = base64.b64decode(self.public_field(ca_secret,'index .data "ca.crt"'), validate=True)
        cert = base64.b64decode(self.public_field(target['proxyTLSSecret'],'index .data "tls.crt"'), validate=True)
        if sha(ca) != target['writerCASHA256']:
            raise ValueError('Original Proxy CA differs')
        with tempfile.TemporaryDirectory(dir=self.state) as tmp:
            root = pathlib.Path(tmp)/'ca.crt'
            leaf = pathlib.Path(tmp)/'proxy.crt'
            root.write_bytes(ca)
            leaf.write_bytes(cert)
            self.command('openssl','verify','-CAfile',str(root),'-purpose','sslserver','-verify_hostname',api['proxyHost'],str(leaf))

    def __init__(self, target_file, state, expected_revision):
        os.umask(0o077)
        raw = safe_path(target_file).read_bytes()
        target = json.loads(raw)
        self.state = private_state(state, False)
        self.lock = lock_state(self.state, False)
        try:
            self.load_target(target, expected_revision, raw)
        except BaseException:
            self.lock.close()
            raise

    def load_target(self, target, expected_revision, raw):
        self.receipt = self.state/'receipt.json'
        self.report = json.loads(self.receipt.read_bytes()) if self.receipt.exists() else {}
        if self.report and self.report.get('inputSHA256') != sha(raw):
            raise ValueError('Retained target changed')
        migration_file = safe_path(target['consoleReceipt'])
        migration = json.loads(migration_file.read_bytes())
        self.ns = {'workload':target['namespace']}
        ns = self.ns['workload']
        release = target['release']
        migration_revision = migration.get('revision', migration.get('actualRevision'))
        if (not isinstance(migration_revision,int) or expected_revision < migration_revision
                or migration['release'] != release or not re.fullmatch('[a-z0-9]([-a-z0-9]*[a-z0-9])?',migration['site'])):
            raise ValueError('Console migration release or revision differs')
        os.environ['KUBECONFIG'] = str(safe_path(target['kubeconfig']))
        if not pathlib.Path(os.environ['KUBECONFIG']).is_file():
            raise ValueError('Original kubeconfig required')
        if (self.kube('get','namespace','kube-system')['metadata']['uid'] != migration['clusterUID'] or
                self.kube('get','namespace',ns)['metadata']['uid'] != migration['namespaceUID']):
            raise ValueError('Original cluster or namespace identity changed')
        helm = os.environ.get('HELM_BIN','helm')
        status = json.loads(self.command(helm,'status',release,'-n',ns,'-o','json'))
        if (status['name'],status['namespace'],status['version'],status['info']['status']) != (release,ns,expected_revision,'deployed'):
            raise ValueError('Expected deployed release revision required')
        values = json.loads(self.command(helm,'get','values',release,'-n',ns,'--all','-o','json'))
        access = migration['consoleAccess']
        secret = access['secret']
        installed = {'kind':'Secret','namespace':ns,'name':secret,'uid':access['secretUID']}
        if (values['web']['tlsSecret'] != secret or not values['api']['cookieSecure']
                or installed not in migration['createdResources'] or self.public_field(secret,'.metadata.uid') != installed['uid']):
            raise ValueError('Retained public Console Secret differs')
        ca = (migration_file.parent/'pki/console-root.crt').read_bytes()
        if sha(ca) != access['caSHA256']:
            raise ValueError('Migrated Console root differs')
        self.entries = {'control': {'namespace':ns,'release':release}}
        self.values = {'control':values}
        self.config = {'name':migration['site'],'clusterDomain':retained_cluster_domain(values,ns),'consolePublicOrigin':access['origin']}
        self.verify_writer(target, values['api'])
        if not self.report:
            self.report = {'site':migration['site'],'inputSHA256':sha(raw),'clusterUID':migration['clusterUID'],
                           'namespaceUID':migration['namespaceUID'],'release':release,'consoleAccess':access,'createdResources':[installed]}
        if self.report['consoleAccess'] != access or self.report['clusterUID'] != migration['clusterUID'] or self.report['namespaceUID'] != migration['namespaceUID']:
            raise ValueError('Migrated site ownership changed')
        directory = self.state/'pki'
        directory.mkdir(mode=0o700,exist_ok=True)
        public = directory/'console-root.crt'
        if public.exists() and public.read_bytes()!=ca:
            raise ValueError('Retained Console CA differs')
        if not public.exists():public.write_bytes(ca)
        self.save()
        console_client(self.receipt,values,self.entries['control'],self.kube)
        registry = target['imagePrefix']
        if not registry.endswith('/') or not registry.startswith(target['registry']+'/'):
            raise ValueError('Declared site image project required')
        profile_file=safe_path(target['releaseControlValues'])
        profile_bytes=profile_file.read_bytes()
        if sha(profile_bytes)!=target['releaseControlSHA256']:
            raise ValueError('Retained release control profile changed')
        profile=json.loads(profile_bytes)
        def mapped(ref):
            if not ref.startswith('registry.invalid/neon/'):raise ValueError('Retained release image has no packaged reference')
            return registry+ref.removeprefix('registry.invalid/neon/')
        images={'managedAuth':mapped(profile['managedAuth']['runtimeImage']),
                'dataGateway':mapped(profile['dataAPI']['gatewayImage']),
                'postgrest':mapped(profile['dataAPI']['postgrestImage'])}
        self.observed = dict(domain=values.get('clusterDomain','cluster.local'),client=values.get('branchRelayClientSecret'),
                             auth=dict(values['managedAuth']),data=dict(values['dataAPI']))
        values['managedAuth']['runtimeImage']=images['managedAuth']
        values['dataAPI'].update(gatewayImage=images['dataGateway'],postgrestImage=images['postgrest'])
        configure_branch_services(values,self.config,{'workloadNamespace':ns,'branchServices':{}},registry)
        self.api_web={field:mapped(profile[field]['image']['reference']) for field in ('api','web')}
        self.overlay = {'clusterDomain':values['clusterDomain'],'branchRelayClientSecret':values['branchRelayClientSecret'],
                        'managedAuth':{k:values['managedAuth'][k] for k in ('enabled','labHTTP','runtimeImage','publicOrigin','pgCASecret','pgCAKey','pgServerName')},
                        'dataAPI':{k:values['dataAPI'][k] for k in ('enabled','labHTTP','verifyWriterTLS','gatewayImage','postgrestImage')}}

    def bind(self, fixture):
        if (any(self.values['control'][field]['image']['reference']!=reference for field,reference in self.api_web.items())
                or self.observed['domain']!=self.overlay['clusterDomain']
                or self.observed['client']!=self.overlay['branchRelayClientSecret']
                or any(self.observed[side].get(key)!=value for side,flag in [('auth','managedAuth'),('data','dataAPI')]
                       for key,value in self.overlay[flag].items())):
            raise ValueError('Deployed original control release has not applied the prepared branch configuration')
        return bind_branch(self, fixture)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['prepare','bind'])
    parser.add_argument('--target',required=True)
    parser.add_argument('--state',required=True)
    parser.add_argument('--expected-revision',type=int,required=True)
    parser.add_argument('--branch-fixture')
    args=parser.parse_args()
    if bool(args.branch_fixture)!=(args.action=='bind'):
        parser.error('bind requires the original --branch-fixture')
    site=RetainedSite(args.target,args.state,args.expected_revision)
    with site.lock:
        if args.action=='prepare':
            install_branch_trust(site)
            output=site.state/'branch-values.json'
            atomic_json(output,site.overlay)
            print(json.dumps({'values':str(output),'clientSecret':site.overlay['branchRelayClientSecret']}))
        else:
            print(json.dumps(site.bind(json.loads(safe_path(args.branch_fixture).read_bytes()))))


if __name__=='__main__':
    main()
