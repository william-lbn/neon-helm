import base64
import copy
import http.server
import importlib.util
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import yaml
import standard_branch_activation as branch
from standard_branch_relay import configure_branch_services, install_branch_trust, issue, sha
from standard_branch_relay_test import LocalSite, fixture, prefix, images
from standard_console import console_identity
from standard_contract import lock_state, ready_control_policy
from standard_control_upgrade import installed_images, manifest_digest, objects

path=Path(__file__).with_name('standard-control-upgrade.py')
spec=importlib.util.spec_from_file_location('retained_control',path)
upgrade=importlib.util.module_from_spec(spec)
spec.loader.exec_module(upgrade)


class Activation(unittest.TestCase):
    def test_prepared_binding_rechecks_original_console_admin_proxy_and_relay_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)
            site=LocalSite(path)
            namespace=site.ns['workload']
            release=site.entries['control']['release']
            site.config['clusterDomain']='neon.test.internal'
            control=site.values['control']
            control.update(service={'type':'ClusterIP'},web={})
            control['api']['existingSecret']='admin'
            configure_branch_services(control,site.config,{'branchServices':{},'workloadNamespace':namespace},prefix)
            locked=lock_state(path,False)
            locked.close()
            console=console_identity(fixture['origin'],control['service'],site.config['name'])
            control['web']['tlsSecret']=console['secret']
            console_key,console_ca=site.rootCA('console-root')
            console_leaf=issue(site,path/'pki'/'console-local',console['san'].removeprefix('DNS:'),
                               'serverAuth',console_key,console_ca)['tls.crt']
            console_access=dict(origin=fixture['origin'],secret=console['secret'],secretUID='console-uid',caSHA256=sha(console_ca.read_bytes()))
            writer_key,writer_ca=site.rootCA('writer-root')
            writer_leaf=issue(site,path/'pki'/'proxy-local',control['api']['proxyHost'],'serverAuth',writer_key,writer_ca)['tls.crt']
            original=dict(clusterUID='cluster-uid',namespaceUID='ns-uid',release=release,namespace=namespace,revision=8)
            receipt=dict(site=site.config['name'],consoleAccess=console_access,**original)
            (path/'migration.json').write_text(json.dumps(dict(receipt,status='activated')))
            target={'consoleReceipt':str(path/'migration.json'),'namespace':namespace,'release':release,
                    'registry':'registry.example','imagePrefix':prefix,'writerCAUID':'writer-ca-uid','writerCASHA256':sha(writer_ca.read_bytes()),
                    'proxyTLSSecret':'writer-leaf','proxyTLSUID':'writer-leaf-uid'}
            target_file=path/'target.json'
            target_file.write_text(json.dumps(target))
            site.report.update(receipt,inputSHA256=sha(target_file.read_bytes()))
            install_branch_trust(site)
            trust=site.report['branchRelayTrust']
            fields={'managedAuth':('enabled','labHTTP','runtimeImage','publicOrigin','pgCASecret','pgCAKey','pgServerName'),
                    'dataAPI':('enabled','labHTTP','verifyWriterTLS','gatewayImage','postgrestImage')}
            overlay={section:{key:control[section][key] for key in keys} for section,keys in fields.items()}
            overlay.update(clusterDomain='neon.test.internal',branchRelayClientSecret=control['branchRelayClientSecret'])
            (path/'branch-values.json').write_text(json.dumps(overlay))
            pkg=path/'package'
            values_dir=pkg/'profiles/standard-site/values'
            values_dir.mkdir(parents=True)
            packaged={'managedAuth':{'runtimeImage':images[0]},'dataAPI':{'gatewayImage':images[1],'postgrestImage':images[2]}}
            (values_dir/'control.json').write_text(json.dumps(packaged).replace(prefix,'registry.invalid/neon/'))
            resources={
                console['secret']:('console-uid','kubernetes.io/tls','true',{'tls.crt':console_leaf.encode()}),
                control['api']['pgCASecret']:('writer-ca-uid','Opaque','',{'ca.crt':writer_ca.read_bytes()}),
                'writer-leaf':('writer-leaf-uid','kubernetes.io/tls','',{'tls.crt':writer_leaf.encode()}),
                trust['clientSecret']:(trust['clientUID'],'kubernetes.io/tls','true',
                                       {k:base64.b64decode(v) for k,v in site.objects[trust['clientSecret']]['data'].items()}),
            }
            def kubectl(args):
                name, query=args[2],args[-1]
                if name=='admin':
                    return b'admin-uid'
                uid,kind,immutable,data=resources[name]
                keys=[key.replace(r'\.', '.') for key in re.findall(r'\{\.data\.([^}]+)\}',query)]
                return '\n'.join([uid,namespace,kind,immutable,'']+[base64.b64encode(data[k]).decode() for k in keys]).encode()
            installed={'createdResources':[{'kind':'Secret','name':'admin','namespace':namespace,'uid':'admin-uid'}]}
            held=copy.deepcopy(control)
            for side in ('managedAuth','dataAPI'):
                held[side]['enabled']=False
            proof,ca=branch.branch_binding(path,target_file,pkg,dict(name=site.config['name'],registry='registry.example'),
                                           original,installed,held,kubectl)
            self.assertEqual(proof['login']['uid'],'admin-uid')
            self.assertEqual(proof['clientDNS'],trust['clientDNS'])
            self.assertEqual(proof['writer']['serviceDNS'],control['api']['proxyHost'])
            self.assertEqual(sha(ca),console_access['caSHA256'])
            resources['writer-leaf']=('replaced','kubernetes.io/tls','',{'tls.crt':writer_leaf.encode()})
            with self.assertRaisesRegex(ValueError,'SQL Proxy'):
                branch.branch_binding(path,target_file,pkg,dict(name=site.config['name'],registry='registry.example'),
                                      original,installed,held,kubectl)

    def test_closed_rollback_is_the_original_package_for_the_next_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            site=upgrade.Site.__new__(upgrade.Site)
            site.name,site.package,site.op='site',root,root/'site-r8-r9'
            site.original=dict(revision=8,manifestDigest='original',catalogUID='catalog',
                               clusterUID='cluster',namespaceUID='namespace',release='site')
            site.preview={}
            site.package_info=lambda _:{'source':'candidate'}
            prior=root/'site-r6-r7'
            prior.mkdir()
            file=prior/'receipt.json'
            receipt={'stage':'rollback-verified','targetRevision':7,'rollback':{'revision':8},
                     'original':site.original,'catalogs':{'original':{'uid':'catalog'}},
                     'packages':{'original':{'source':'retained'}}}
            file.write_text(json.dumps(receipt))
            with self.assertRaisesRegex(ValueError,'has not settled'):
                site.packages()
            receipt['stage']='rollback-exit-recorded'
            file.write_text(json.dumps(receipt))
            self.assertEqual(site.packages(),{'original':{'source':'retained'},'candidate':{'source':'candidate'}})

    def test_real_helm_manifest_allows_only_the_branch_delta(self):
        with tempfile.TemporaryDirectory() as tmp:
            repository = Path(__file__).resolve().parents[1]
            profile = repository / 'profiles/standard-site'
            installer = importlib.util.spec_from_file_location('branch_fixture_init', repository / 'tools/standard-init.py')
            init = importlib.util.module_from_spec(installer)
            installer.loader.exec_module(init)
            settings = json.loads((profile / 'site-input.example.json').read_bytes())
            settings.update(name='neon-example', workloadNamespace='neon-example', platformNamespace='neon-example-platform',
                            registry='registry.example', imageProject='neon', clusterDomain='neon.test.internal',
                            consolePublicOrigin='https://console.example.test', allowLabHTTPObjectStorage=True, pitrEnabled=True)
            work = Path(tmp) / 'site'
            config = json.loads(init.generate(settings, work, profile).read_bytes())
            entry = config['releases']['control']
            ns, release = entry['namespace'], entry['release']
            values = json.loads((work / entry['values']).read_bytes())
            values['api']['proxyHost'] = f'proxy.{ns}.svc.{config["clusterDomain"]}'
            values['clusterDomain'] = config['clusterDomain']
            ready_control_policy(values, config)
            expected = copy.deepcopy(values)
            configure_branch_services(expected, config, dict(workloadNamespace=ns, branchServices={}), prefix)
            fields=dict(managedAuth=('enabled','labHTTP','runtimeImage','publicOrigin','pgCASecret','pgCAKey','pgServerName'),
                        dataAPI=('enabled','labHTTP','verifyWriterTLS','gatewayImage','postgrestImage'))
            overlay={section:{key:expected[section][key] for key in keys} for section,keys in fields.items()}
            overlay.update(clusterDomain=branch_config['clusterDomain'],branchRelayClientSecret=expected['branchRelayClientSecret'])
            binding={'values':overlay,'clientDNS':f'neon-control-api.{ns}.svc.neon.test.internal'}
            wanted=branch.relay_values(values,binding)
            self.assertEqual(wanted,expected)
            chart = repository / 'control-plane-chart/neon-control-plane'
            if not chart.is_dir():
                chart = repository / 'charts/neon-control-plane'
            helm = os.environ.get('HELM_BIN', 'helm')

            def render(v):
                return subprocess.check_output([helm, 'template', release, str(chart), '-n', ns, '-f', '-',
                                                '--is-upgrade', '--kube-version', '1.36.0'],
                                               input=json.dumps(v).encode(), timeout=20)
            previous,candidate=render(values),render(wanted)
            meta=yaml.safe_load((chart/'Chart.yaml').read_bytes())
            chart_id=f"{meta['name']}-{meta['version']}"
            images=installed_images(values)
            catalog=values['dsga']['runtimeCatalogSecret']
            validate=lambda raw: branch.checked_branch_changes(previous,raw,ns,release,chart_id,images,catalog,binding,wanted)
            current_objects = objects(previous, ns)
            self.assertIn(('apps/v1', 'Deployment', ns, f'{release}-api'), current_objects)
            self.assertEqual(validate(candidate)['objects'], len(current_objects))
            for kind in ('api','role'):
                docs=list(yaml.safe_load_all(candidate))
                if kind=='api':
                    item=next(x for x in docs if x and x['kind']=='Deployment' and x['metadata']['name']=='neon-control-api')
                    item['spec']['template']['spec']['containers'][0]['env'].append({'name':'UNRELATED','value':'bad'})
                else:
                    item=next(x for x in docs if x and x['kind']=='Role' and x['metadata']['name']=='neon-control-api')
                    next(row for row in item['rules'] if row['resources']==['deployments'])['verbs'].append('delete')
                with self.assertRaises(ValueError):
                    validate(yaml.safe_dump_all(docs))


    def test_order_readback_over_real_tls_rechecks_auth_and_disallows_anonymous_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)
            local=LocalSite(path)
            key,ca=local.rootCA('test-order')
            cert_dir=path/'pki'/'gateway'
            leaf=issue(local,cert_dir,'localhost','serverAuth',key,ca)
            mutators=set()
            observations=[]
            f={**fixture,'subject':'test-user','schema':'public','order_id':'unique-order','sku':'TLS-TEST','quantity':2,
               'console_state':str(path/'console.json'),'app_state':str(path/'app.json')}
            issuer='https://fixture-issuer.invalid'
            scope={k:f[k] for k in ('org_id','project_id','branch_id')}
            scope.update(timeline_sha256=sha(f['timeline_id'].encode()),writer_id=f['writer_id'],order_id=f['order_id'],
                         schema=f['schema'],subject_sha256=sha(f['subject'].encode()))
            h=sha(json.dumps([scope,f['sku'],f['quantity']],separators=(',',':')).encode())
            expected={'id':f['order_id'],'owner_id':f['subject'],'sku':f['sku'],'quantity':f['quantity'],'payload_sha256':h}
            claims={'sub':f['subject'],'branch_id':f['branch_id'],'aud':f['branch_id'],'iss':issuer}
            token='e30.'+base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')+'.fixture'
            project='/api/v1/projects/'+f['project_id']
            bpath=project+'/branches/'+f['branch_id']
            apath='/auth/v1/'+f['branch_id']
            status={'driver_enabled':True,'state':'active','branch_id':f['branch_id'],'endpoint_id':f['writer_id']}
            mapping={
                project:{'id':f['project_id'],'org_id':f['org_id']},
                bpath:{'id':f['branch_id'],'project_id':f['project_id'],'timeline_id':f['timeline_id']},
                project+'/endpoints/'+f['writer_id']:{'id':f['writer_id'],'branch_id':f['branch_id'],'project_id':f['project_id'],'endpoint_type':'read_write'},
                bpath+'/auth':dict(status,issuer=issuer,audience=f['branch_id']),
                bpath+'/data-api':dict(status,spec={'issuer':issuer,'audience':f['branch_id'],'schema':f['schema']}),
                apath+'/get-session':{'user':{'id':f['subject']}},apath+'/token':{'token':token},
            }
            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self,*args): pass
                def do_GET(self):
                    url=self.path.split('?',1)[0]
                    cookie=self.headers.get('Cookie')
                    if self.path.startswith('/data/'):
                        observations.append(self.headers.get('Authorization'))
                        authorized=self.headers.get('Authorization')=='Bearer '+token
                        code, data=(200,[expected]) if authorized or 'anonymous' in mutators else (401,{'code':'auth'})
                    else:
                        allow=cookie==('sid=application' if url.startswith(apath) else 'sid=operator')
                        code,data=(200,mapping[url]) if allow else (401,{'code':'auth'})
                    raw=json.dumps(data).encode()
                    self.send_response(code)
                    self.send_header('Content-Type','application/json')
                    self.send_header('Content-Length',str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
            server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
            ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(cert_dir/'tls.crt',cert_dir/'tls.key')
            server.socket=ctx.wrap_socket(server.socket,server_side=True)
            threading.Thread(target=server.serve_forever,daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            f['origin']=f'https://localhost:{server.server_port}'
            def private(name,value):
                result=path/name
                result.touch(mode=0o600)
                result.write_text(json.dumps(value))
                return result
            for name,value in (('console.json','operator'),('app.json','application')):
                private(name,{'cookies':[{'name':'sid','value':value,'secure':True,'domain':'localhost','path':'/','expires':-1}]})
            fpath=private('fixture.json',f)
            binding={'consoleAccess':{'origin':f['origin'],'caSHA256':sha(ca.read_bytes())},
                     'leafSHA256':sha(ssl.PEM_cert_to_DER_cert(leaf['tls.crt']))}
            digest=sha(fpath.read_bytes())
            self.assertEqual(branch.verify_original_order(binding,ca.read_bytes(),fpath,digest)['orderSHA256'],h)
            self.assertEqual(observations,[None,'Bearer '+token,'Bearer '+token])
            mutators.add('anonymous')
            with self.assertRaisesRegex(ValueError,'without its application identity'):
                branch.verify_original_order(binding,ca.read_bytes(),fpath,digest)
            with self.assertRaisesRegex(ValueError,'reviewed activation contract'):
                branch.verify_original_order(binding,ca.read_bytes(),fpath,'0'*64)

    def test_rollback_only_uses_owned_terminal_revision_and_is_not_resubmitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            site=upgrade.Site.__new__(upgrade.Site)
            site.ns,site.name,site.helm,site.env,site.op='ns','site','helm',{},Path(tmp)
            site.branch={'ready':True}
            previous=b'apiVersion: v1\nkind: ConfigMap\nmetadata: {name: original}\n'
            candidate=b'apiVersion: v1\nkind: ConfigMap\nmetadata: {name: candidate}\n'
            values={'branch':False}
            site.values={'branch':True}
            site.original={'chart':'fixed','manifestDigest':manifest_digest(previous,site.ns),
                           'valuesSHA256':sha(json.dumps(values,sort_keys=True,separators=(',',':')).encode())}
            site.preview={'original':site.original,'targetChart':'fixed','candidateManifestDigest':manifest_digest(candidate,site.ns)}
            site.contract={'protectedResources':[]}
            site.window=lambda: None
            site.verify_original_catalog=lambda state: None
            site.guarded_uids=lambda _: {'held':'uid'}
            site.metadata_read=lambda: ['ready']
            site.workloads=lambda *_: {'api':{'uid':'api-uid'}}
            site.business_read=lambda: {'marker':'held'}
            site.inspect=lambda state: dict(state)
            site.helm_read=lambda *args: (candidate if '7' in args else previous) if args[1]=='manifest' else json.dumps(site.values if '7' in args else values)
            state={'id':'own','stage':'helm-returned','previousRevision':6,'targetRevision':7,'guardedUIDs':{'held':'uid'},
                   'originalMigrations':['ready'],'deploymentUIDs':{'api':'api-uid'},'originalSQL':{'marker':'held'},'originalCatalog':'site'}
            original_state=copy.deepcopy(state)
            original_history={'revision':7,'chart':'fixed','description':'neon-control-upgrade own'}
            restored=({'revision':8,'chart':'fixed','description':'Rollback to 6','status':'deployed'},values,previous)
            with patch.object(upgrade.subprocess,'run') as invoke:
                site.snap=lambda: (dict(original_history,status='pending-upgrade'),site.values,candidate)
                with self.assertRaisesRegex(ValueError,'terminal owned state'):
                    site.rollback_branch(state)
                self.assertEqual(state,original_state)
                invoke.assert_not_called()
                with patch.object(site,'snap',side_effect=[(dict(original_history,status='deployed'),site.values,candidate),restored,restored]):
                    invoke.return_value.returncode=0
                    result=site.rollback_branch(state)
                self.assertEqual(result['stage'],'rollback-verified')
                self.assertEqual(result['rollback']['revision'],8)
                self.assertEqual(invoke.call_args.args[0][0:4],['helm','rollback','site','6'])
                self.assertEqual(site.rollback_branch(state)['stage'],'rollback-verified')
                invoke.assert_called_once()
