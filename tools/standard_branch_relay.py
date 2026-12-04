"""Install site relay trust and bind leaf keys to one authorized branch."""
import base64
import hashlib
import http.cookiejar
import json
import os
import pathlib
import re
import tempfile
import time
import urllib.parse
import urllib.request

from standard_console import console_client
from standard_branch_issuer import configure as configure_issuer, install as install_issuer


DNS_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def service_dns(service, namespace, domain):
    if not isinstance(domain, str):
        raise ValueError('Explicit branch relay cluster domain required')
    name = f'{service}.{namespace}.svc.{domain}'
    if len(name) > 253 or not all(DNS_LABEL.fullmatch(label) for label in name.split('.')):
        raise ValueError('Invalid branch relay service DNS')
    return name


def retained_cluster_domain(control, namespace):
    # Older charts did not store clusterDomain. Their fully qualified Proxy
    # host is checked against the original server certificate before use.
    prefix = f'proxy.{namespace}.svc.'
    proxy = control['api'].get('proxyHost')
    if not isinstance(proxy, str) or not proxy.startswith(prefix):
        raise ValueError('Original SQL Proxy Service DNS required')
    domain = proxy.removeprefix(prefix)
    service_dns('proxy', namespace, domain)
    if 'clusterDomain' in control and control['clusterDomain'] != domain:
        raise ValueError('Deployed clusterDomain differs from the original SQL Proxy Service DNS')
    return domain


def configure_branch_services(control, config, settings, image_prefix):
    if 'branchServices' not in settings:
        return
    spec = settings['branchServices']
    if not isinstance(spec, dict) or set(spec) - {'postgrestImage','certificateAutomation'}:
        raise ValueError('branchServices accepts the pinned site PostgREST image')
    if not config.get('consolePublicOrigin', '').startswith('https://') or control['api'].get('cookieSecure') is not True:
        raise ValueError('Branch services require the original trusted HTTPS Console')
    auth, data, api = control['managedAuth'], control['dataAPI'], control['api']
    pinned = data.get('postgrestImage')
    if pinned and spec.get('postgrestImage', pinned) != pinned:
        raise ValueError('PostgREST differs from the packaged version')
    postgrest = pinned or ''
    for image in (auth.get('runtimeImage',''), data.get('gatewayImage',''), postgrest):
        if not re.fullmatch(re.escape(image_prefix)+r'[a-z0-9][a-z0-9._/-]*@sha256:[0-9a-f]{64}',image):
            raise ValueError('All three branch images must have immutable site registry references')
    if api.get('pgTLSMode') != 'verify-full' or not api.get('pgCASecret'):
        raise ValueError('The original Writer requires the site Proxy CA')
    ns=settings['workloadNamespace']
    domain=config['clusterDomain']
    proxy=service_dns('proxy', ns, domain)
    control['clusterDomain']=domain
    api['proxyHost']=proxy
    auth.update(enabled=True,labHTTP=False,publicOrigin=config['consolePublicOrigin'],pgCASecret=api['pgCASecret'],pgCAKey='ca.crt',pgServerName=proxy)
    data.update(enabled=True,labHTTP=False,verifyWriterTLS=True,postgrestImage=postgrest)
    control['branchRelayClientSecret']='branch-relay-client-'+sha(config['name'].encode())[:12]
    config['branchServices']={'authImage':auth['runtimeImage'],'gatewayImage':data['gatewayImage'],'postgrestImage':postgrest}
    if 'certificateAutomation' in spec:
        configure_issuer(control, config, ns, spec['certificateAutomation'])


def issue(site, folder, identity, usage, key, ca, common_name='Neon branch relay'):
    if not folder.exists():
        with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
            work=pathlib.Path(tmp)
            ext=work/'leaf.cnf'
            ext.write_text('basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage='+usage+'\nsubjectAltName=DNS:'+identity+'\n')
            site.command('openssl','req','-new','-newkey','ec','-pkeyopt','ec_paramgen_curve:P-256','-nodes','-subj','/CN='+common_name,'-keyout',str(work/'tls.key'),'-out',str(work/'leaf.csr'))
            site.command('openssl','x509','-req','-in',str(work/'leaf.csr'),'-CA',str(ca),'-CAkey',str(key),'-set_serial','0x'+os.urandom(16).hex(),'-days','365','-extfile',str(ext),'-out',str(work/'tls.crt'))
            work.rename(folder)
    site.command('openssl','verify','-CAfile',str(ca),'-purpose','sslclient' if usage=='clientAuth' else 'sslserver','-verify_hostname',identity,str(folder/'tls.crt'))
    certificate_key=site.command('openssl','x509','-in',str(folder/'tls.crt'),'-noout','-pubkey')
    retained_key=site.command('openssl','pkey','-in',str(folder/'tls.key'),'-pubout')
    if certificate_key!=retained_key:raise ValueError('Retained relay key does not match its certificate')
    return {'tls.key':(folder/'tls.key').read_text(),'tls.crt':(folder/'tls.crt').read_text()}


def install_branch_trust(site):
    control=site.values['control']
    ns=site.entries['control']['namespace']
    name=(control.get('fullnameOverride') or site.entries['control']['release']+'-control')[:50].removesuffix('-')
    client=service_dns(name+'-api', ns, site.config['clusterDomain'])
    def original_ca(name):
        key=site.state/'pki'/(name+'.key')
        cert=key.with_suffix('.crt')
        if not key.exists() and not cert.exists():return site.rootCA(name)
        if (not key.is_file() or not cert.is_file() or
            site.command('openssl','x509','-in',str(cert),'-noout','-pubkey')!=
            site.command('openssl','pkey','-in',str(key),'-pubout')):
            raise ValueError('Incomplete original relay CA')
        return key,cert
    server_key,server_ca=original_ca('branch-server-root')
    client_key,client_ca=original_ca('branch-client-root')
    leaf=issue(site,site.state/'pki/branch-control-client',client,'clientAuth',client_key,client_ca)
    data=dict(leaf,**{'ca.crt':server_ca.read_text()})
    name=control['branchRelayClientSecret']
    intended={'namespace':ns,'clientDNS':client,'clientSecret':name,
        'clientCASHA256':sha(client_ca.read_bytes()),'serverCASHA256':sha(server_ca.read_bytes()),'clientLeafSHA256':sha(leaf['tls.crt'].encode())}
    previous=site.report.get('branchRelayTrust')
    actual=site.get('Secret',name,ns)
    if previous and any(previous.get(k)!=v for k,v in intended.items()):raise ValueError('Original relay trust differs')
    if actual:
        if (not previous or previous.get('clientUID',actual['metadata']['uid'])!=actual['metadata']['uid'] or
            actual['metadata'].get('labels',{}).get('neon.tech/site-bootstrap')!=site.config['name'] or
            not actual.get('immutable') or actual['type']!='kubernetes.io/tls' or
            any(base64.b64decode(actual['data'].get(k,''))!=v.encode() for k,v in data.items())):
            raise ValueError('Relay client Secret differs from retained operation')
    else:
        if previous and previous.get('clientUID'):raise ValueError('Original relay client Secret removed')
        site.report['branchRelayTrust']=intended
        site.save()
        actual=site.secret(name,data,type='kubernetes.io/tls',immutable=True)
    site.report['branchRelayTrust']=dict(intended,clientUID=actual['metadata']['uid'])
    site.save()
    install_issuer(site,server_key,server_ca,client_ca)


def observe_original(site, fixture):
    keys={'project_id':'prj_[0-9a-f]{16}','branch_id':'br_[0-9a-f]{16}','writer_id':'ep_[0-9a-f]{16}',
          'timeline_id':'[0-9a-f]{32}','org_id':'[a-zA-Z0-9_-]{1,120}'}
    if not all(isinstance(fixture.get(k),str) and re.fullmatch(v,fixture[k]) for k,v in keys.items()):
        raise ValueError('Original organization, project, branch, timeline and writer required')
    entry=site.entries['control']
    base,jar,opener=console_client(site.receipt,site.values['control'],entry,site.kube)
    if base!=fixture.get('origin') or base!=site.config.get('consolePublicOrigin') or not base.startswith('https://'):
        raise ValueError('Original HTTPS Console origin differs')
    host=urllib.parse.urlsplit(base).hostname
    state=pathlib.Path(fixture['console_state'])
    if not state.is_absolute():
        raise ValueError('Console reader storage state requires an absolute path')
    for c in json.loads(state.read_bytes())['cookies']:
        expires=c.get('expires',-1)
        if not c.get('secure') or c['domain'].lstrip('.')!=host or (expires>0 and expires<=time.time()):
            continue
        jar.set_cookie(http.cookiejar.Cookie(0,c['name'],c['value'],None,False,host,False,False,c['path'],True,True,
                                             int(expires) if expires>0 else None,False,None,None,{}))
    def read(path):
        with opener.open(urllib.request.Request(base+path,headers={'Accept':'application/json'}),timeout=12) as response:
            if response.status!=200:raise RuntimeError('Authorized product read failed')
            data=response.read(1048577)
            if len(data)>1048576:raise ValueError('Product response too large')
            return json.loads(data)
    project='/api/v1/projects/'+fixture['project_id']
    branch=project+'/branches/'+fixture['branch_id']
    p,b,w=read(project),read(branch),read(project+'/endpoints/'+fixture['writer_id'])
    if (p.get('id'),p.get('org_id'),b.get('id'),b.get('project_id'),b.get('timeline_id'),w.get('id'),w.get('branch_id'),w.get('project_id'),w.get('endpoint_type'))!=(
            fixture['project_id'],fixture['org_id'],fixture['branch_id'],fixture['project_id'],fixture['timeline_id'],fixture['writer_id'],fixture['branch_id'],fixture['project_id'],'read_write'):
        raise ValueError('Authorized product identities differ from the retained branch')
    return {'org_id':p['org_id'],'project_id':p['id'],'branch_id':b['id'],'timeline_sha256':sha(b['timeline_id'].encode()),'writer_id':w['id']}


def bind_branch(site, fixture):
    if site.config.get('branchServices',{}).get('certificateAutomation'):
        raise ValueError('Enable the authorized branch services through the product; the Worker owns their certificates')
    trust=site.report['branchRelayTrust']
    pki=site.state/'pki'
    ca=pki/'branch-server-root.crt'
    clients=pki/'branch-client-root.crt'
    if sha(ca.read_bytes())!=trust['serverCASHA256'] or sha(clients.read_bytes())!=trust['clientCASHA256']:
        raise ValueError('Original site relay CA material changed')
    orig=observe_original(site,fixture)
    ns=trust['namespace']
    client=site.get('Secret',trust['clientSecret'],ns)
    if (ns!=site.ns['workload'] or not client or client['metadata']['uid']!=trust['clientUID'] or
        not client.get('immutable') or client.get('type')!='kubernetes.io/tls' or
        sha(base64.b64decode(client['data']['tls.crt']))!=trust['clientLeafSHA256'] or
        base64.b64decode(client['data']['ca.crt'])!=ca.read_bytes()):
        raise ValueError('The original relay client identity is unavailable')
    bindings=site.report.setdefault('branchRelayBindings',{})
    rec=bindings.setdefault(orig['branch_id'],{'scope':orig,'leaves':{}})
    if rec['scope']!=orig:raise ValueError('Original branch binding changed')
    for prefix in ('neon-auth-','neon-da-'):
        service=prefix+orig['branch_id'][3:]
        dns=service_dns(service, ns, site.config['clusterDomain'])
        name=service+'-relay-tls'
        data=issue(site,pki/name,dns,'serverAuth',pki/'branch-server-root.key',ca)
        data['client-ca.crt']=clients.read_text()
        mark=sha(data['tls.crt'].encode())
        prior=rec['leaves'].get(name)
        actual=site.get('Secret',name,ns)
        if prior and prior.get('sha256')!=mark:raise ValueError('Original leaf bytes differ')
        if actual:
            if (not prior or actual['metadata'].get('labels',{}).get('neon.tech/site-bootstrap')!=site.config['name'] or
                not actual.get('immutable') or actual['type']!='kubernetes.io/tls' or
                any(base64.b64decode(actual['data'].get(k,''))!=v.encode() for k,v in data.items()) or
                prior.get('uid',actual['metadata']['uid'])!=actual['metadata']['uid']):
                raise ValueError('Existing branch certificate has a different owner or content')
        else:
            if prior and prior.get('uid'):raise ValueError('Original branch certificate removed')
            rec['leaves'][name]={'sha256':mark,'dns':dns}
            site.save()
            actual=site.secret(name,data,ns=ns,type='kubernetes.io/tls',immutable=True)
        uid=actual['metadata']['uid']
        entry={'kind':'Secret','namespace':ns,'name':name,'uid':uid}
        if entry not in site.report['createdResources']:site.report['createdResources'].append(entry)
        rec['leaves'][name]={'sha256':mark,'dns':dns,'uid':uid}
        site.save()
    return rec
