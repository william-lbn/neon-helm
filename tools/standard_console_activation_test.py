import base64
import copy
import http.server
import importlib.util
import json
import os
from pathlib import Path
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import yaml
from standard_console_activation import (activation_values, certificate_binding, checked_changes, digest, login_binding,
                                         session_cookies, verify_session)
from standard_control_upgrade import candidate_values, objects, site_images


spec = importlib.util.spec_from_file_location('control_upgrade', Path(__file__).with_name('standard-control-upgrade.py'))
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)


class LoginHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, status, body, headers=()):
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        for cookie in headers:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        signed = self.server.active and 'neon_v2_session=unit' in self.headers.get('Cookie', '')
        self.answer(200 if signed else 401, {'user':{'username':'admin','id':'unit-original'}} if signed else {})

    def do_POST(self):
        self.server.paths.append(self.path)
        if self.path == '/auth/login':
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if body != {'username':'admin','password':'unit-only'}:
                return self.answer(401, {})
            self.server.active = True
            return self.answer(200, {'user':{'username':'admin','id':'unit-original'}}, COOKIES)
        if self.headers.get('X-CSRF-Token') != 'unit-csrf':
            return self.answer(403, {'code':'csrf_failed'})
        self.server.active = False
        self.answer(200, {'ok':True})


COOKIES = ['neon_v2_session=unit; Path=/; Secure; HttpOnly; SameSite=Strict',
           'neon_v2_csrf=unit-csrf; Path=/; Secure; SameSite=Strict']


class TLS(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=unit',
                        '-keyout','ca.key','-out','ca.crt'], cwd=cls.root, check=True, capture_output=True)
        subprocess.run(['openssl','req','-new','-newkey','rsa:2048','-nodes','-subj','/CN=unit',
                        '-keyout','leaf.key','-out','req'],cwd=cls.root,check=True,capture_output=True)
        (cls.root/'ext').write_text('subjectAltName=IP:127.0.0.1\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n')
        subprocess.run(['openssl','x509','-req','-in','req','-CA','ca.crt','-CAkey','ca.key','-CAcreateserial',
                        '-days','1','-extfile','ext','-out','leaf.crt'],cwd=cls.root,check=True,capture_output=True)
        cls.ca = (cls.root/'ca.crt').read_bytes()
        cls.leaf = (cls.root/'leaf.crt').read_bytes()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cls.root/'leaf.crt', cls.root/'leaf.key')
        cls.server = http.server.ThreadingHTTPServer(('127.0.0.1',0), LoginHandler)
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        cls.server.paths = []
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.binding = {'consoleAccess':{'origin':'https://127.0.0.1:'+str(cls.server.server_port), 'caSHA256':digest(cls.ca)},
                       'leafSHA256':digest(ssl.PEM_cert_to_DER_cert(cls.leaf.decode()))}

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.tmp.cleanup()

    def test_native_wire_evidence_uses_session_and_csrf(self):
        result = verify_session(self.binding, self.ca, {'username':'admin','password':'unit-only'})
        self.assertEqual(result['statusCodes']['closedSession'], 401)
        self.assertFalse(self.server.active)
        self.assertTrue(result['cookies']['sessionHttpOnly'])
        self.assertNotIn('unit-csrf', json.dumps(result))

    def test_wrong_cert_or_hostname_stops_before_sending_login(self):
        previous = list(self.server.paths)
        with self.assertRaisesRegex(ValueError, 'certificate'):
            verify_session(dict(self.binding, leafSHA256='0'*64), self.ca, {})
        other = copy.deepcopy(self.binding)
        other['consoleAccess']['origin'] = other['consoleAccess']['origin'].replace('127.0.0.1','localhost')
        with self.assertRaises(ssl.SSLCertVerificationError):
            verify_session(other, self.ca, {})
        self.assertEqual(previous, self.server.paths)

    def test_cookie_scope_and_flags(self):
        for bad in ('; Domain=other.example', '; SameSite=Lax', '; Path=/admin'):
            with self.assertRaises(ValueError):
                session_cookies([COOKIES[0] + bad, COOKIES[1]])
        with self.assertRaises(ValueError):
            session_cookies([COOKIES[0].replace('; Secure',''), COOKIES[1]])
        with self.assertRaises(ValueError):
            session_cookies([COOKIES[0], COOKIES[1] + '; HttpOnly'])

    def test_prepared_certificate_binds_original_service_ca_and_secret_uid(self):
        from standard_console import console_identity
        import tempfile
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root/'pki').mkdir()
            (root/'pki/console-root.crt').write_bytes(self.ca)
            service = {'type':'NodePort','nodePort':30788}
            ident = console_identity('https://console.example:30788', service, 'sample')
            original = dict(clusterUID='c',namespaceUID='n',release='control',namespace='ns')
            owner = dict(apiVersion='v1',kind='Service',name='control-web',uid='s')
            access = dict(secret=ident['secret'],origin=ident['origin'],secretUID='tls',caSHA256=digest(self.ca))
            made = [dict(kind='Secret',namespace='ns',name=access['secret'],uid='tls')]
            receipt = dict(status='certificate-ready',site='sample',**original,consoleAccess=access,operation='op',
                           binding=dict(original,owner=owner,origin=ident['origin'],secret=ident['secret']),
                           createdResources=made,fileDigests={'tls.crt':digest(self.leaf)},caSHA256=digest(self.ca))
            (root/'receipt.json').write_text(json.dumps(receipt))
            meta = dict(name='control-web',namespace='ns',uid='s',annotations={'meta.helm.sh/release-name':'control','meta.helm.sh/release-namespace':'ns'})
            fields = ['tls','ns',access['secret'],'kubernetes.io/tls','true','',json.dumps([owner]),'op',base64.b64encode(self.leaf).decode()]
            def get(args):
                if args[1]=='service':
                    return json.dumps({'metadata':meta,'spec':{'type':'NodePort','ports':[{'nodePort':30788}]}}).encode()
                self.assertNotIn('tls.key',args[-1])
                return '\n'.join(fields).encode()
            data,ca = certificate_binding(root,'sample',original,{'service':service},get)
            self.assertEqual(ca, self.ca)
            self.assertEqual(data['leafSHA256'],self.binding['leafSHA256'])
            fields[0]='recreated'
            with self.assertRaises(ValueError):
                certificate_binding(root,'sample',original,{'service':service},get)
            fields[0]='tls'
            (root/'pki/console-root.crt').write_bytes(b'other')
            with self.assertRaises(ValueError):
                certificate_binding(root,'sample',original,{'service':service},get)


class Recovery(unittest.TestCase):
    def test_contract_follows_actual_effective_package_and_closed_revision(self):
        module = importlib.util.spec_from_file_location('console_contract', Path(__file__).with_name('standard-console-contract.py'))
        contracts = importlib.util.module_from_spec(module)
        module.loader.exec_module(contracts)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'SHA256SUMS').write_bytes(b'inventory')
            (root/'standard-source-lock.json').write_bytes(b'source')
            original = dict(clusterUID='cluster',namespaceUID='ns',namespace='sample',release='control',revision=7,
                            manifestDigest='manifest',catalogUID='uid',catalogSHA256='catalog')
            catalog = dict(name='catalog-v2',uid='uid',sha256='catalog')
            template = json.dumps(dict(businessSQL=[{'passfile':'/original'}],metadata={'pvc':'original'},
                protectedResources=[{'uid':'prior'}],maintenance={'reference':'previous'},foundationReceipts='/old',
                businessSQLClient={'podUID':'original'})).encode()
            cert = b'{"status":"certificate-ready"}'
            preview = dict(apiVersion='neon-control-upgrade-preview/v1',scope='control-release',status='server-previewed',
                           original=original,targetRevision=8,clusterChanged=False,
                           candidateCatalog={'changed':False,'name':catalog['name'],'sha256':catalog['sha256']},
                           consoleActivation={'certificateReceiptSHA256':digest(cert)})
            prev = dict(stage='maintenance-exit-recorded',exit={'reference':'closed'},targetRevision=7,
                        binding={'contractSHA256':digest(template)},catalogs={'candidate':catalog},original=original,
                        packages={'candidate':{'inventorySHA256':'other'},
                                  'effectiveControl':{'inventorySHA256':digest(b'inventory'),'sourceLockSHA256':digest(b'source')}},
                        verified={'revision':7,'manifestDigest':'manifest','migrations':[1]})
            def build():
                return contracts.derive(prev,template,json.dumps(preview).encode(),cert,root,
                    {'reference':'new','startUnix':100,'endUnix':200},[])
            result = build()
            self.assertEqual(result['businessSQLClient']['podUID'],'original')
            self.assertNotIn('foundationReceipts',result)
            for key in ('manifestDigest','catalogUID','clusterUID'):
                preview['original'] = dict(original, **{key:'different'})
                with self.assertRaises(ValueError):
                    build()
            preview['original'] = original
            prev['stage'] = 'helm-submitted'
            with self.assertRaises(ValueError):
                build()

    def test_original_login_secret_uid(self):
        val = {'api':{'existingSecret':'control-password'}}
        installed = {'createdResources':[dict(kind='Secret',namespace='ns',name='control-password',uid='first')]}
        with self.assertRaises(ValueError):
            login_binding(val,'ns',installed,lambda _:b'replaced')
        self.assertEqual(login_binding(val,'ns',installed,lambda _:b'first')['username'],'admin')

    def test_uncertain_auth_is_never_automatically_replayed(self):
        site = app.Site.__new__(app.Site)
        site.console = {'login':{'username':'admin','uid':'orig','secret':'secret'}}
        site.values = {}
        site.verify_candidate = Mock()
        site.console_binding = Mock(return_value=b'ca')
        site.inspect = Mock(return_value={'ok':True})
        site.console_get = Mock(return_value=b'orig\ncHc=')
        site.persist = lambda state, stage, **kw: state.update(kw)
        state = {'stage':'verified-ready-to-exit', 'consoleAttempts':[{'id':'original'}]}
        with patch.object(app,'verify_session',return_value={'valid':True}) as verify:
            with self.assertRaisesRegex(ValueError, 'Inspect'):
                site.verify_console(state)
            verify.assert_not_called()
            site.verify_console(state,'original')
            site.verify_console(state)
            self.assertEqual(verify.call_count,1)
            self.assertEqual(len(state['consoleAttempts']),2)

    def test_migration_receipt_and_original_ca_are_recoverable(self):
        with tempfile.TemporaryDirectory() as temp:
            s = app.Site.__new__(app.Site)
            s.config={'name':'site'}
            s.original={'namespaceUID':'ns', 'clusterUID':'cluster'}
            s.op=Path(temp)
            s.name='release'
            s.console={'certificateOperation':'cert','certificateReceiptSHA256':'a'*64,'createdResources':[],
                       'service':{'uid':'original'},'consoleAccess':{'caSHA256':digest(b'ca')}}
            s.console_binding=Mock(return_value=b'ca')
            s.values={}
            state={'stage':'maintenance-exit-recorded','id':'op','previousRevision':7,'targetRevision':8,
                   'consoleVerified':{'ok':True},'verified':{'manifestDigest':'h'},'packages':{},'exit':{}}
            s.publish_console(state)
            s.publish_console(state)
            directory=Path(temp)/'console'
            self.assertEqual(json.loads((directory/'receipt.json').read_bytes())['revision'],8)
            self.assertEqual((directory/'pki/console-root.crt').read_bytes(),b'ca')
            (directory/'pki/console-root.crt').write_bytes(b'other')
            with self.assertRaises(ValueError):
                s.publish_console(state)


@unittest.skipUnless(os.environ.get('STANDARD_CONSOLE_SOURCE_PACKAGE') and os.environ.get('STANDARD_CONSOLE_TARGET_PACKAGE'),
                     'supply the two audited release packages to test Helm compatibility')
class PackagedHelm(unittest.TestCase):
    def test_original_helm_with_new_workloads_and_console_only(self):
        old, new = [Path(os.environ[k]) for k in ('STANDARD_CONSOLE_SOURCE_PACKAGE','STANDARD_CONSOLE_TARGET_PACKAGE')]
        values = json.loads((old/'profiles/standard-site/values/control.json').read_bytes())
        values['service'].update(type='NodePort',nodePort=30788)
        cert={'service':{'name':'neon-control-web'},'consoleAccess':{'secret':'console-tls-sample'}}
        old_chart, new_chart = [p/'control-plane-chart/neon-control-plane' for p in (old,new)]
        chart = yaml.safe_load((old_chart/'Chart.yaml').read_bytes())
        label = chart['name']+'-'+str(chart['version'])
        secret = values['dsga']['runtimeCatalogSecret']
        images = site_images(json.loads((new/'standard-source-lock.json').read_bytes()),'registry.invalid')
        wanted = activation_values(candidate_values(values,images,secret),cert)
        def render(path, options):
            return subprocess.run([str(new/'bin/helm'),'template','neon-control',str(path),'-n','ns','--is-upgrade','-f','-'],
                                  input=json.dumps(options).encode(),check=True,capture_output=True).stdout
        original, updated = render(old_chart,values), render(new_chart,wanted)
        changes = checked_changes(original,updated,'ns','neon-control',label,label,images,secret,secret,cert)
        self.assertEqual(set(changes['workloads']),{'web','api','worker'})
        self.assertNotEqual(changes['workloads']['api']['previous'],images['api'])
        docs = objects(updated,'ns')
        web = docs['v1','Service','ns','neon-control-web']
        self.assertEqual(web['spec']['ports'][0]['nodePort'],30788)
        web['spec']['ports'][0]['nodePort'] = 30789
        with self.assertRaisesRegex(ValueError, 'Unexpected change'):
            checked_changes(original,yaml.safe_dump_all(docs.values()),'ns','neon-control',label,label,images,secret,secret,cert)
        with self.assertRaises(ValueError):
            checked_changes(original,updated,'ns','neon-control',label,label,images,secret,'other',cert)


if __name__ == '__main__':
    unittest.main()
