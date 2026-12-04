"""Validate the original site identities and the narrow retained branch activation."""
import base64
import copy
import json
import re
import ssl
import subprocess
import tempfile

import yaml

from standard_branch_relay import configure_branch_services, retained_cluster_domain, service_dns, sha
from standard_console import console_identity
from standard_console_activation import login_binding
from standard_contract import lock_state, private_state, safe_path
from standard_control_upgrade import container_for, control_changes, objects, require


def read(path):
    return json.loads(safe_path(path).read_bytes())


def secret_public(kubectl, name, keys=()):
    fields = ['.metadata.uid', '.metadata.namespace', '.type', '.immutable', '.metadata.deletionTimestamp']
    fields.extend('.data.' + key.replace('.', r'\.') for key in keys)
    query = 'jsonpath=' + '{"\\n"}'.join('{' + field + '}' for field in fields)
    uid, namespace, kind, immutable, deleting, *encoded = kubectl(['get','secret',name,'-o',query]).decode().split('\n')
    require(uid and namespace and not deleting and len(encoded)==len(keys), 'Original Secret identity unavailable')
    return {'uid':uid,'namespace':namespace,'kind':kind,'immutable':immutable=='true'}, {
        key:base64.b64decode(value,validate=True) for key,value in zip(keys,encoded)
    }


def verify_cert(ca, leaf, purpose, hostname):
    flag='-verify_ip' if hostname.startswith('IP:') else '-verify_hostname'
    identity=hostname.split(':',1)[1]
    with tempfile.TemporaryDirectory() as root:
        from pathlib import Path
        ca_file, leaf_file = Path(root)/'root.crt', Path(root)/'leaf.crt'
        ca_file.write_bytes(ca)
        leaf_file.write_bytes(leaf)
        result=subprocess.run(['openssl','verify','-CAfile',str(ca_file),'-purpose',purpose,flag,identity,str(leaf_file)],
                              capture_output=True,timeout=15)
    require(result.returncode==0, 'Original certificate fails its CA, usage or Service identity')
    return sha(ssl.PEM_cert_to_DER_cert(leaf.decode('ascii')))


def branch_binding(directory, target_file, package, config, original, installed, values, kubectl):
    directory=private_state(directory,readonly=True)
    raw=safe_path(target_file).read_bytes()
    target=json.loads(raw)
    with lock_state(directory,readonly=True):
        receipt=read(directory/'receipt.json')
        overlay_raw=safe_path(directory/'branch-values.json').read_bytes()
        overlay=json.loads(overlay_raw)
        namespace,release=original['namespace'],original['release']
        require(all(receipt[key]==original[key] for key in ('clusterUID','namespaceUID','release'))
                and receipt['inputSHA256']==sha(raw) and receipt['site']==config['name']
                and (target['namespace'],target['release'],target['registry'])==(namespace,release,config['registry']),
                'Prepared relay does not belong to the original release')
        migration=read(target['consoleReceipt'])
        migration_revision=migration.get('revision',migration.get('actualRevision'))
        require(all(migration[key]==original[key] for key in ('clusterUID','namespaceUID','release'))
                and migration['site']==config['name'] and migration['consoleAccess']==receipt['consoleAccess']
                and migration.get('status','activated')=='activated' and type(migration_revision) is int
                and migration_revision<=original['revision'],
                'Original Console migration identity changed')
        access=receipt['consoleAccess']
        console=console_identity(access['origin'],values['service'],config['name'])
        require(values['web']['tlsSecret']==access['secret']==console['secret'] and values['api']['cookieSecure'] is True,
                'Original control release must already use the trusted HTTPS Console')
        console_live, console_bytes=secret_public(kubectl,access['secret'],('tls.crt',))
        require(console_live=={'uid':access['secretUID'],'namespace':namespace,'kind':'kubernetes.io/tls','immutable':True},
                'Original Console TLS Secret changed')
        console_ca=safe_path(directory/'pki/console-root.crt').read_bytes()
        require(sha(console_ca)==access['caSHA256'], 'Original Console trust root changed')
        console_leaf=verify_cert(console_ca,console_bytes['tls.crt'],'sslserver',console['san'])
        domain=retained_cluster_domain(values,namespace)
        proxy=service_dns('proxy',namespace,domain)
        require(values['api']['pgTLSMode']=='verify-full', 'Original Writer requires verified Proxy TLS')
        writer_name=values['api']['pgCASecret']
        writer_ca_meta, writer_ca=secret_public(kubectl,writer_name,('ca.crt',))
        writer_tls_meta, writer_tls=secret_public(kubectl,target['proxyTLSSecret'],('tls.crt',))
        require(writer_ca_meta['uid']==target['writerCAUID'] and writer_tls_meta['uid']==target['proxyTLSUID']
                and writer_ca_meta['namespace']==writer_tls_meta['namespace']==namespace
                and sha(writer_ca['ca.crt'])==target['writerCASHA256'],
                'Original SQL Proxy CA or certificate identity changed')
        writer_leaf=verify_cert(writer_ca['ca.crt'],writer_tls['tls.crt'],'sslserver','DNS:'+proxy)
        trust=receipt['branchRelayTrust']
        client=trust['clientSecret']
        basename=(values.get('fullnameOverride') or release+'-control')[:50].removesuffix('-')
        client_dns=service_dns(basename+'-api',namespace,domain)
        require(trust['namespace']==namespace and trust['clientDNS']==client_dns,
                'Prepared client certificate belongs to a different Service identity')
        relay_meta, relay=secret_public(kubectl,client,('tls.crt','ca.crt'))
        require(relay_meta=={'uid':trust['clientUID'],'namespace':namespace,'kind':'kubernetes.io/tls','immutable':True}
                and sha(relay['tls.crt'])==trust['clientLeafSHA256'] and sha(relay['ca.crt'])==trust['serverCASHA256'],
                'Prepared relay client Secret changed')
        client_ca=safe_path(directory/'pki/branch-client-root.crt').read_bytes()
        require(sha(client_ca)==trust['clientCASHA256'], 'Prepared relay client CA changed')
        verify_cert(client_ca,relay['tls.crt'],'sslclient','DNS:'+client_dns)
        prefix=target['imagePrefix']
        require(re.fullmatch(re.escape(config['registry'])+r'/[a-z0-9][a-z0-9._/-]*/',prefix),
                'Original image project required')
        package_values=read(package/'profiles/standard-site/values/control.json')
        specs=(('managedAuth','runtimeImage'),('dataAPI','gatewayImage'),('dataAPI','postgrestImage'))
        proposed=copy.deepcopy(values)
        for side,key in specs:
            packaged=package_values[side][key]
            require(packaged.startswith('registry.invalid/neon/'), 'Verified package omits a pinned branch carrier')
            proposed[side][key]=prefix+packaged.removeprefix('registry.invalid/neon/')
        cfg={'name':config['name'],'clusterDomain':domain,'consolePublicOrigin':access['origin']}
        configure_branch_services(proposed,cfg,{'workloadNamespace':namespace,'branchServices':{}},prefix)
        expected={'clusterDomain':domain,'branchRelayClientSecret':client}
        for section,keys in {'managedAuth':('enabled','labHTTP','runtimeImage','publicOrigin','pgCASecret','pgCAKey','pgServerName'),
                             'dataAPI':('enabled','labHTTP','verifyWriterTLS','gatewayImage','postgrestImage')}.items():
            expected[section]={key:proposed[section][key] for key in keys}
        require(expected==overlay and client==proposed['branchRelayClientSecret'],
                'Prepared relay overlay differs from the actual released values')
        proof={'targetSHA256':sha(raw),'overlaySHA256':sha(overlay_raw),'values':overlay,'clientDNS':client_dns,
               'trust':trust,'consoleAccess':access,'leafSHA256':console_leaf,
               'login':login_binding(values,namespace,installed,kubectl),
               'writer':{'serviceDNS':proxy,'caSecret':writer_name,'caUID':writer_ca_meta['uid'],
                         'caSHA256':target['writerCASHA256'],'tlsSecret':target['proxyTLSSecret'],
                         'tlsUID':writer_tls_meta['uid'],'leafSHA256':writer_leaf}}
        return proof,console_ca


def relay_values(installed,binding):
    if binding is None:
        return installed
    desired=copy.deepcopy(installed)
    require(not desired['managedAuth']['enabled'] and not desired['dataAPI']['enabled'],
            'Retained relay activation requires both site drivers disabled')
    for key,value in binding['values'].items():
        if isinstance(value,dict):
            desired[key].update(value)
        else:
            desired[key]=value
    return desired


def packaged_branch_images(binding):
    if binding is None:
        return set()
    v=binding['values']
    return {v['managedAuth']['runtimeImage'],v['dataAPI']['gatewayImage'],v['dataAPI']['postgrestImage']}


def expected_env(values,binding):
    a,d=values['managedAuth'],values['dataAPI']
    env={'NEON_BRANCH_RELAY_CLIENT_DNS':binding['clientDNS'],
         'NEON_AUTH_ENABLED':'true','NEON_AUTH_LAB_HTTP':'false','NEON_AUTH_RUNTIME_IMAGE':a['runtimeImage'],
         'NEON_AUTH_PUBLIC_ORIGIN':a['publicOrigin'],'NEON_AUTH_PG_CA_SECRET':a['pgCASecret'],
         'NEON_AUTH_PG_CA_KEY':a['pgCAKey'],'NEON_AUTH_PG_SERVER_NAME':a['pgServerName'],
         'NEON_DATA_API_ENABLED':'true','NEON_DATA_API_VERIFY_WRITER_TLS':'true',
         'NEON_DATA_API_WRITER_CA_SECRET':a['pgCASecret'],'NEON_DATA_API_LAB_HTTP':'false',
         'NEON_DATA_API_GATEWAY_IMAGE':d['gatewayImage'],'NEON_DATA_API_POSTGREST_IMAGE':d['postgrestImage']}
    if values['clusterDomain']!='cluster.local':
        env['NEON_CLUSTER_DOMAIN']=values['clusterDomain']
    for side,key in ((a,'NEON_AUTH_RUNTIME_HOSTNAMES'),(d,'NEON_DATA_API_RUNTIME_HOSTNAMES')):
        if side.get('runtimeHostnames'):
            env[key]=','.join(side['runtimeHostnames'])
    if a.get('integrationsSecret'):
        env['NEON_AUTH_INTEGRATIONS_SECRET']=a['integrationsSecret']
    if a.get('mail',{}).get('enabled'):
        env.update(NEON_AUTH_MAIL_ENABLED='true',NEON_AUTH_MAIL_SECRET=a['mail']['existingSecret'])
    return env


def checked_branch_changes(previous,candidate,namespace,release,chart,images,catalog,binding,values):
    docs=objects(candidate,namespace)
    client=binding['values']['branchRelayClientSecret']
    api_name=binding['clientDNS'].split('.',1)[0]
    require(api_name.endswith('-api'), 'Expected original control API Service name')
    names={'api':api_name,'worker':api_name.removesuffix('-api')+'-worker'}
    env=[{'name':key,'value':value} for key,value in expected_env(values,binding).items()]
    for role,name in names.items():
        deployment=docs[('apps/v1','Deployment',namespace,name)]
        container=container_for(deployment,role)
        for entry in env:
            require(container['env'].count(entry)==1, 'Candidate branch runtime environment differs')
            container['env'].remove(entry)
        if role=='api':
            mount={'name':'branch-relay-client','mountPath':'/run/branch-relay-client','readOnly':True}
            volume={'name':'branch-relay-client','secret':{'secretName':client,'defaultMode':288,
                    'items':[{'key':key,'path':key} for key in ('ca.crt','tls.crt','tls.key')]}}
            require(container['volumeMounts'].count(mount)==1
                    and deployment['spec']['template']['spec']['volumes'].count(volume)==1,
                    'Candidate branch relay volume differs')
            container['volumeMounts'].remove(mount)
            deployment['spec']['template']['spec']['volumes'].remove(volume)
    role=docs[('rbac.authorization.k8s.io/v1','Role',namespace,api_name)]
    rules=[rule for rule in role['rules'] if rule.get('apiGroups')==['apps'] and rule.get('resources')==['deployments']]
    require(rules==[{'apiGroups':['apps'],'resources':['deployments'],'verbs':['get','create','update']}],
            'Candidate branch deployment Role is broader than the approved driver')
    rules[0]['verbs']=['get']
    # All remaining values, objects and field order still pass the original strict guard.
    return control_changes(previous,yaml.safe_dump_all(docs.values(),sort_keys=False),namespace,release,
                           chart,chart,images,catalog,catalog)

def verify_original_order(binding, ca, fixture_file, expected_fixture_sha):
    from contextlib import closing
    import http.client
    import os
    import time
    from urllib.parse import urlencode, urlsplit

    def private_document(path, expected_sha=None):
        file=safe_path(path)
        info=file.stat()
        require(file.is_file() and info.st_uid==os.getuid() and not info.st_mode & 0o077 and info.st_size<=1048576,
                'Order and session inputs must be retained private documents')
        raw=file.read_bytes()
        require(len(raw)<=1048576 and (expected_sha is None or sha(raw)==expected_sha),
                'Order fixture differs from the reviewed activation contract')
        return json.loads(raw)

    f=private_document(fixture_file,expected_fixture_sha)
    for key, pattern in {'org_id':r'[a-zA-Z0-9_-]{1,120}','project_id':r'prj_[a-f0-9]{16}',
                         'branch_id':r'br_[a-f0-9]{16}','writer_id':r'ep_[a-f0-9]{16}',
                         'timeline_id':r'[a-f0-9]{32}','order_id':r'[A-Za-z0-9_-]{1,120}',
                         'schema':r'[a-z][a-z0-9_]{0,62}','sku':r'[A-Za-z0-9_-]{1,64}'}.items():
        require(isinstance(f.get(key),str) and re.fullmatch(pattern,f[key]), 'Invalid original order fixture identity')
    subject=f['subject']
    require(isinstance(subject,str) and 0<len(subject)<=256 and type(f['quantity']) is int and 0<f['quantity']<=2147483647,
            'Invalid original order subject or quantity')
    origin=binding['consoleAccess']['origin']
    require(origin==f['origin'] and sha(ca)==binding['consoleAccess']['caSHA256'],'Original Console origin or trust differs')
    address=urlsplit(origin)
    require(address.scheme=='https' and address.hostname,'Original trusted HTTPS address required')
    state=safe_path(f['console_state'])
    app=safe_path(f['app_state'])
    require(state!=app,'Original console and application sessions must be distinct')
    operator,application=[private_document(path)['cookies'] for path in (state,app)]
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version=ssl.TLSVersion.TLSv1_2
    context.load_verify_locations(cadata=ca.decode('ascii'))

    def cookies(rows, path):
        match_path=path.split('?',1)[0]
        values=[]
        for item in rows:
            base=item['path']
            if (item['secure'] and item['domain']==address.hostname and base.startswith('/')
                    and (match_path==base or match_path.startswith(base.rstrip('/')+'/'))
                    and (item['expires']<=0 or item['expires']>time.time())):
                require(re.fullmatch(r'[^()<>@,;:\\"/\[\]?={}\s]+',item['name'])
                        and re.fullmatch(r'[\x21-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]+',item['value']),
                        'Invalid original session cookie')
                values.append((len(base),item['name']+'='+item['value']))
        require(values,'Original secure session unavailable for this route')
        return '; '.join(value for _,value in sorted(values,reverse=True))

    def request(path, *, session=None, token=None):
        headers={'Accept':'application/json'}
        if session is not None:
            headers['Cookie']=cookies(session,path)
        if token is not None:
            headers['Authorization']='Bearer '+token
        with closing(http.client.HTTPSConnection(address.hostname,address.port or 443,timeout=15,context=context)) as conn:
            conn.connect()
            require(sha(conn.sock.getpeercert(binary_form=True))==binding['leafSHA256'],
                    'Served Console certificate differs from the original TLS Secret')
            conn.request('GET',path,headers=headers)
            response=conn.getresponse()
            raw=response.read(1048577)
            require(len(raw)<=1048576,'Original business response exceeds its bound')
            return response.status,json.loads(raw)

    def get(path, **kwargs):
        status,value=request(path,**kwargs)
        require(status==200,'Original branch service did not return a successful read')
        return value

    project='/api/v1/projects/'+f['project_id']
    branch=project+'/branches/'+f['branch_id']
    p,b,w,a,d=[get(path,session=operator) for path in
                (project,branch,project+'/endpoints/'+f['writer_id'],branch+'/auth',branch+'/data-api')]
    require((p['id'],p['org_id'],b['id'],b['project_id'],b['timeline_id'],w['id'],w['branch_id'],w['project_id'],w['endpoint_type'])==
            (f['project_id'],f['org_id'],f['branch_id'],f['project_id'],f['timeline_id'],f['writer_id'],f['branch_id'],f['project_id'],'read_write'),
            'Original project, timeline or Writer changed')
    require(all(service['driver_enabled'] is True and service['state']=='active' and
                service['branch_id']==f['branch_id'] and service['endpoint_id']==f['writer_id'] for service in (a,d))
            and a['audience']==d['spec']['audience']==f['branch_id'] and a['issuer']==d['spec']['issuer']
            and d['spec']['schema']==f['schema'],'Original branch services are not active on the reviewed Writer and schema')
    auth_path='/auth/v1/'+f['branch_id']
    session=get(auth_path+'/get-session',session=application)
    require(session['user']['id']==subject,'Applied managed identity differs from the original order subject')
    token=get(auth_path+'/token',session=application)['token']
    require(isinstance(token,str) and re.fullmatch(r'[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+',token),
            'Original branch returned invalid application claims')
    part=token.split('.')[1]
    claims=json.loads(base64.urlsafe_b64decode(part+'='*(-len(part)%4)))
    require((claims['sub'],claims['branch_id'],claims['aud'],claims['iss'])==(subject,f['branch_id'],f['branch_id'],a['issuer']),
            'Original application claims differ')
    scope={key:f[key] for key in ('org_id','project_id','branch_id')}
    scope.update(timeline_sha256=sha(f['timeline_id'].encode()),writer_id=f['writer_id'],order_id=f['order_id'],
                 schema=f['schema'],subject_sha256=sha(subject.encode()))
    # Preserve the same canonical UTF-8 material used by web/e2e/retained-order.ts.
    payload_sha=sha(json.dumps([scope,f['sku'],f['quantity']],ensure_ascii=False,separators=(',',':')).encode())
    expected={'id':f['order_id'],'owner_id':subject,'sku':f['sku'],'quantity':f['quantity'],'payload_sha256':payload_sha}
    query=urlencode({'id':'eq.'+f['order_id'],'select':'id,owner_id,sku,quantity,payload_sha256'})
    path='/data/v1/'+f['branch_id']+'/orders?'+query
    status, unowned = request(path)
    require(status in (401,403) or (status==200 and unowned==[]), 'Original order is visible without its application identity')
    for _ in range(2):
        require(get(path,token=token)==[expected],'Data API did not independently read the original order')
    return {'project':f['project_id'],'branch':f['branch_id'],'writer':f['writer_id'],'orderSHA256':payload_sha,
            'subjectSHA256':scope['subject_sha256'],'leafSHA256':binding['leafSHA256'],
            'observedUnix':time.time(),'proof':'original_order_read_twice_and_unauthorized_denied'}
