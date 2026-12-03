import base64
import copy
import http.cookiejar
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import standard_branch_relay as relay

spec = importlib.util.spec_from_file_location('site_installer', pathlib.Path(__file__).with_name('standard-site.py'))
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)
modspec = importlib.util.spec_from_file_location('retained_branch', pathlib.Path(__file__).with_name('standard-branch-services.py'))
retained = importlib.util.module_from_spec(modspec)
modspec.loader.exec_module(retained)
origin = 'https://console.example.test'
prefix = 'registry.example/neon/'
images = [prefix + name + '@sha256:' + str(i) * 64 for i, name in enumerate(('auth', 'gateway', 'postgrest'), 1)]
fixture = dict(org_id='local', project_id='prj_'+'a'*16, branch_id='br_'+'b'*16,
               timeline_id='c'*32, writer_id='ep_'+'d'*16, origin=origin)


class LocalSite:
    rootCA = installer.Site.rootCA

    def __init__(self, path):
        self.state = pathlib.Path(path)
        self.config = dict(name='test-site', clusterDomain='cluster.local', consolePublicOrigin=origin)
        self.values = {'control': {'managedAuth': {'runtimeImage': images[0]}, 'dataAPI': {'gatewayImage': images[1], 'postgrestImage': images[2]},
                                   'api': {'cookieSecure': True, 'pgTLSMode': 'verify-full', 'pgCASecret': 'original-proxy-ca'}}}
        self.ns = {'workload': 'original-namespace'}
        self.entries = {'control': {'namespace': self.ns['workload'], 'release': 'original'}}
        self.report = {'createdResources': []}
        self.objects = {}
        self.receipt = self.state/'receipt.json'

    def command(self, *args):
        return subprocess.run(args, capture_output=True, check=True).stdout

    def save(self):
        self.receipt.write_text(json.dumps(self.report))

    def secret(self, name, data, ns=None, type='Opaque', immutable=False):
        assert name not in self.objects
        obj = {'metadata': {'name': name, 'uid': 'uid-'+name, 'labels': {'neon.tech/site-bootstrap': self.config['name']}},
               'immutable': immutable, 'type': type, 'data': {k: base64.b64encode(v.encode()).decode() for k, v in data.items()}}
        self.objects[name] = obj
        return obj

    def get(self, kind, name, ns):
        assert kind=='Secret' and ns==self.ns['workload']
        return self.objects.get(name)

    def kube(self, *args):
        raise AssertionError('Unit test requires no Kubernetes calls')


class BranchIntegration(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.site = LocalSite(directory.name)
        self.control = self.site.values['control']
        self.settings = {'workloadNamespace': self.site.ns['workload'], 'branchServices': {}}

    def configure(self):
        relay.configure_branch_services(self.control, self.site.config, self.settings, prefix)

    def test_product_drivers_use_original_writer_and_three_pins(self):
        self.configure()
        self.assertEqual(self.control['clusterDomain'], 'cluster.local')
        self.assertEqual(self.control['managedAuth']['pgServerName'], 'proxy.original-namespace.svc.cluster.local')
        self.assertEqual(self.control['api']['pgCASecret'], self.control['managedAuth']['pgCASecret'])
        self.assertEqual(self.control['managedAuth']['publicOrigin'], origin)
        self.assertTrue(self.control['dataAPI']['verifyWriterTLS'])
        self.assertTrue(all(self.control[k]['enabled'] and not self.control[k]['labHTTP'] for k in ('managedAuth','dataAPI')))

    def test_old_site_without_branch_services_is_unchanged(self):
        before = copy.deepcopy(self.control)
        relay.configure_branch_services(self.control, self.site.config, {}, prefix)
        self.assertEqual(before, self.control)
        self.assertNotIn('branchServices', self.site.config)

    def test_wrong_digest_or_untrusted_transport_fails(self):
        for section, field, value in [('api','cookieSecure',False),('api','pgTLSMode','require'),
                                      ('managedAuth','runtimeImage',prefix+'auth:latest'),('dataAPI','postgrestImage','other/'+images[2])]:
            with self.subTest(field=field), patch.dict(self.control[section], {field:value}), self.assertRaises(ValueError):
                self.configure()
        with patch.dict(self.settings, {'branchServices':{'postgrestImage':images[1]}}), self.assertRaises(ValueError):
            self.configure()
        for domain in ('invalid..domain', '-edge.invalid', 'x'*64+'.internal'):
            with self.subTest(domain=domain), patch.dict(self.site.config, {'clusterDomain':domain}), self.assertRaises(ValueError):
                self.configure()

    def test_custom_domain_issues_client_and_branch_server_leafs(self):
        domain = 'neon.test.internal'
        self.site.config['clusterDomain'] = domain
        self.control['fullnameOverride'] = 'tenant-' + 'x'*41 + '---suffix'
        self.configure()
        namespace = self.site.ns['workload']
        self.assertEqual(self.control['clusterDomain'], domain)
        self.assertEqual(self.control['managedAuth']['pgServerName'], f'proxy.{namespace}.svc.{domain}')
        relay.install_branch_trust(self.site)
        trust = self.site.report['branchRelayTrust']
        expected_client = ('tenant-' + 'x'*41 + '--api.' + namespace + '.svc.' + domain)
        self.assertEqual(trust['clientDNS'], expected_client)
        scope = {k: fixture[k] for k in ('org_id','project_id','branch_id','writer_id')}
        scope['timeline_sha256'] = relay.sha(fixture['timeline_id'].encode())
        with patch.object(relay, 'observe_original', return_value=scope):
            original = relay.bind_branch(self.site,fixture)
            self.assertEqual(relay.bind_branch(self.site,fixture), original)
        pki = self.site.state/'pki'
        client = pki/'branch-control-client'/'tls.crt'
        verify = lambda ca, purpose, host, cert: self.site.command(
            'openssl','verify','-CAfile',str(pki/ca),'-purpose',purpose,'-verify_hostname',host,str(cert))
        verify('branch-client-root.crt','sslclient',expected_client,client)
        for name, leaf in original['leaves'].items():
            host = f'{name.removesuffix("-relay-tls")}.{namespace}.svc.{domain}'
            cert = pki/name/'tls.crt'
            self.assertEqual(leaf['dns'],host)
            verify('branch-server-root.crt','sslserver',host,cert)
            with self.assertRaises(subprocess.CalledProcessError):
                verify('branch-server-root.crt','sslserver',host.removesuffix(domain)+'cluster.local',cert)
            with self.assertRaises(subprocess.CalledProcessError):
                verify('branch-client-root.crt','sslserver',host,cert)

    def test_authorized_console_matches_all_original_identities(self):
        jar = http.cookiejar.CookieJar()
        class Response(io.BytesIO):
            status=200
        class Opener:
            def open(this, req, timeout):
                self.assertEqual(req.get_method(), 'GET')
                self.assertTrue(req.full_url.startswith(origin+'/api/v1/projects/'+fixture['project_id']))
                if '/branches/' in req.full_url:
                    obj={'id':fixture['branch_id'],'project_id':fixture['project_id'],'timeline_id':fixture['timeline_id']}
                elif '/endpoints/' in req.full_url:
                    obj={'id':fixture['writer_id'],'project_id':fixture['project_id'],'branch_id':fixture['branch_id'],'endpoint_type':'read_write'}
                else:
                    obj={'id':fixture['project_id'],'org_id':fixture['org_id']}
                return Response(json.dumps(obj).encode())
        f = dict(fixture, console_state=str(self.site.state/'reader.json'))
        pathlib.Path(f['console_state']).write_text(json.dumps({'cookies':[{'name':'original', 'value':'fixture-session',
            'domain':'console.example.test','secure':True,'path':'/','expires':-1}]}))
        with patch.object(relay, 'console_client', return_value=(origin,jar,Opener())):
            self.assertEqual(relay.observe_original(self.site,f)['branch_id'],fixture['branch_id'])
            self.assertEqual([c.name for c in jar],['original'])
            with self.assertRaises(ValueError):
                relay.observe_original(self.site,dict(f,timeline_id='e'*32))

    def test_distinct_key_ownership_repeat_and_partial_create_recovery(self):
        self.configure()
        relay.install_branch_trust(self.site)
        scope=dict(fixture);scope.pop('timeline_id');scope.pop('origin');scope['timeline_sha256']='c'*64
        created=self.site.secret
        with patch.object(relay, 'observe_original', return_value=scope):
            def ambiguous(name, *args, **kwargs):
                created(name, *args, **kwargs)
                raise TimeoutError('response lost after create')
            with patch.object(self.site,'secret',side_effect=ambiguous),self.assertRaises(TimeoutError):
                relay.bind_branch(self.site,fixture)
            first=copy.deepcopy(relay.bind_branch(self.site,fixture))
            self.assertEqual(first,relay.bind_branch(self.site,fixture))
            self.assertEqual(len(first['leaves']),2)
            pki=self.site.state/'pki'
            for name, leaf in first['leaves'].items():
                actual=self.site.objects[name]
                self.assertEqual(set(actual['data']),{'tls.crt','tls.key','client-ca.crt'})
                self.assertNotEqual((pki/'branch-server-root.key').read_bytes(),base64.b64decode(actual['data']['tls.key']))
                for args in [('-purpose','sslclient'),('-verify_hostname','wrong.example.test')]:
                    with self.assertRaises(subprocess.CalledProcessError):
                        self.site.command('openssl','verify','-CAfile',str(pki/'branch-server-root.crt'),*args,str(pki/name/'tls.crt'))
                self.assertEqual(leaf['dns'],name.removesuffix('-relay-tls')+'.original-namespace.svc.cluster.local')
            self.assertEqual(len(set(v['sha256'] for v in first['leaves'].values())),2)
            self.assertNotEqual((pki/'branch-server-root.key').read_bytes(),(pki/'branch-client-root.key').read_bytes())
            name=next(iter(first['leaves']))
            self.site.objects[name]['metadata']['uid']='unrelated'
            with self.assertRaises(ValueError):
                relay.bind_branch(self.site,fixture)

    def test_retained_release_reuses_original_console_and_rechecks_deployed_pins(self):
        path=self.site.state
        (path/'pki').mkdir()
        ca=b'public test material'
        (path/'pki/console-root.crt').write_bytes(ca)
        (path/'kubeconfig').write_text('unit fixture')
        access=dict(origin=origin,secret='console-tls',secretUID='s0',caSHA256=relay.sha(ca))
        migration=dict(site='test-site',release='product',revision=12,clusterUID='c0',namespaceUID='n0',consoleAccess=access,
                       createdResources=[dict(kind='Secret',namespace='original-namespace',name='console-tls',uid='s0')])
        (path/'migration.json').write_text(json.dumps(migration))
        source_prefix='registry.invalid/neon/'
        api_image=prefix+'api@sha256:'+'a'*64
        web_image=prefix+'web@sha256:'+'b'*64
        self.control['web']={'tlsSecret':'console-tls','image':{'reference':web_image}}
        self.control['api']['image']={'reference':api_image}
        self.control['api']['proxyHost']='proxy.original-namespace.svc.neon.test.internal'
        profile=json.dumps(self.control).replace(prefix,source_prefix).encode()
        (path/'profile.json').write_bytes(profile)
        target=dict(consoleReceipt=str(path/'migration.json'),namespace='original-namespace',release='product',kubeconfig=str(path/'kubeconfig'),
                    imagePrefix=prefix,registry='registry.example',releaseControlValues=str(path/'profile.json'),releaseControlSHA256=relay.sha(profile))
        target_file=path/'target.json'
        target_file.write_text(json.dumps(target))
        status={'name':'product','namespace':'original-namespace','version':13,'info':{'status':'deployed'}}
        def command(site, program, *args):
            self.assertEqual(program,os.environ.get('HELM_BIN','helm'))
            return json.dumps(status if args[0]=='status' else self.control).encode()
        def kube(site, verb, resource, name):
            return {'metadata':{'uid':'c0' if name=='kube-system' else 'n0'}}
        def field(site, name, expr):
            self.assertEqual((name,expr),('console-tls','.metadata.uid'))
            return 's0'
        cls=retained.RetainedSite
        with patch.dict(os.environ,{}),patch.object(cls,'command',command),patch.object(cls,'kube',kube),patch.object(cls,'public_field',field),patch.object(cls,'verify_writer') as writer,patch.object(retained,'console_client'):
            with self.assertRaises(ValueError):
                cls(target_file,path/'stale',12)
            bound=cls(target_file,path/'private',13)
            writer.assert_called_once()
            self.assertNotIn('web',bound.overlay)
            self.assertEqual(bound.overlay['clusterDomain'],'neon.test.internal')
            with self.assertRaises(ValueError):
                bound.bind(fixture)
            self.control['branchRelayClientSecret']=bound.overlay['branchRelayClientSecret']
            for k in ('managedAuth','dataAPI'):self.control[k].update(bound.overlay[k])
            bound.lock.close()
            stale=cls(target_file,path/'private',13)
            with self.assertRaises(ValueError):
                stale.bind(fixture)
            stale.lock.close()
            self.control['clusterDomain']=bound.overlay['clusterDomain']
            bound=cls(target_file,path/'private',13)
            with patch.object(retained,'bind_branch',return_value={'verified':True}):
                self.assertTrue(bound.bind(fixture)['verified'])
            bound.lock.close()
            self.control['clusterDomain']='cluster.local'
            with self.assertRaisesRegex(ValueError,'differs from the original SQL Proxy'):
                cls(target_file,path/'private',13)

    def test_existing_writer_requires_original_secret_and_dns_name(self):
        site=self.site
        site.config['clusterDomain']='neon.test.internal'
        key,ca=site.rootCA('original-proxy')
        name='proxy.original-namespace.svc.neon.test.internal'
        certificate=relay.issue(site,site.state/'pki/proxy',name,'serverAuth',key,ca)['tls.crt']
        public={('ca','.metadata.uid'):'ca-uid',('proxy','.metadata.uid'):'proxy-uid',
                ('ca','index .data "ca.crt"'):base64.b64encode(ca.read_bytes()).decode(),
                ('proxy','index .data "tls.crt"'):base64.b64encode(certificate.encode()).decode()}
        site.public_field=lambda n,f: public[n,f]
        target=dict(writerCAUID='ca-uid',proxyTLSSecret='proxy',proxyTLSUID='proxy-uid',writerCASHA256=relay.sha(ca.read_bytes()))
        api=dict(pgTLSMode='verify-full',proxyHost=name,pgCASecret='ca')
        retained.RetainedSite.verify_writer(site,target,api)
        with self.assertRaises(ValueError):
            retained.RetainedSite.verify_writer(site,dict(target,writerCAUID='different'),api)
        wrong=relay.issue(site,site.state/'pki/wrong','wrong.example.test','serverAuth',key,ca)['tls.crt']
        public['proxy','index .data "tls.crt"']=base64.b64encode(wrong.encode()).decode()
        with self.assertRaises(subprocess.CalledProcessError):
            retained.RetainedSite.verify_writer(site,target,api)

if __name__=='__main__':
    unittest.main()
