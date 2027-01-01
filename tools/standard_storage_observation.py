"""Read the original object bytes and three independent WAL owners during a transport change."""
import contextlib
import base64
import datetime
import hashlib
import hmac
import http.client
import json
import pathlib
import re
import selectors
import ssl
import subprocess
import time
import urllib.parse

from standard_contract import safe_path


def require(ok,message):
    if not ok:raise ValueError(message)


def lsn(raw):
    require(isinstance(raw,str) and re.fullmatch('[A-Fa-f0-9]{1,8}/[A-Fa-f0-9]{1,8}',raw),'Invalid storage LSN')
    high,low=raw.split('/')
    return (int(high,16)<<32)+int(low,16)


def pageserver_progress(raw):
    # A newly initialized upload queue has no completed upload task. The
    # projected LSN is then serialized as zero, even for an existing remote
    # index. The visible watermark is seeded by that index on attach.
    projected=lsn(raw['remote_consistent_lsn'])
    visible=lsn(raw['remote_consistent_lsn_visible'])
    disk=lsn(raw['disk_consistent_lsn'])
    last=lsn(raw['last_record_lsn'])
    require(not projected or visible<=projected,'Visible position exceeds a nonempty projection')
    remote=projected if projected else visible
    require(last>=disk>=remote,'Inconsistent Pageserver progress')
    return dict(last=last,disk=disk,remote=remote,projected=projected,visible=visible)


def verify_native(current,prior):
    require(set(current)==set(prior),'Original timeline selection changed')
    for key,current_nodes in current.items():
        old=prior[key]
        require(set(current_nodes)==set(old)=={'safekeeper1','safekeeper2','safekeeper3','pageserver-managed'},'Expected three original WAL owners and one Pageserver')
        for index in (1,2,3):
            name='safekeeper'+str(index);a=current_nodes[name];b=old[name]
            require(a['id']==b['id']==index and a['term']>=b['term'] and a['flush']>=a['commit']
                    and all(a[k]>=b[k] for k in ('flush','commit','backup')),'Original WAL identity or durable progress regressed')
        p=current_nodes['pageserver-managed'];q=old['pageserver-managed']
        if 'visible' in p or 'visible' in q:
            require('visible' in p and p['visible']>=q.get('visible',q['remote']),
                    'Original Pageserver confirmed progress regressed')
        require(p['active'] and p['pg']==q['pg'] and p['remote']>=q['remote'] and p['disk']>=q['disk']
                and p['last']>=q['last'] and p['last']>=p['remote'],'Original Pageserver timeline or remote progress regressed')


@contextlib.contextmanager
def forward(namespace,pod,port):
    p=subprocess.Popen(['kubectl','-n',namespace,'port-forward','--address=127.0.0.1','pod/'+pod,':'+str(port)],
                       stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(p.stdout,selectors.EVENT_READ)
            require(sel.select(12),'Private local storage observation tunnel timed out')
            line=p.stdout.readline(512)
        match=re.search(rb'Forwarding from 127\.0\.0\.1:([0-9]+) -> ',line)
        require(match and p.poll() is None,'Could not reach the retained storage pod')
        yield int(match[1])
    finally:
        p.terminate()
        try:p.wait(timeout=3)
        except subprocess.TimeoutExpired:p.kill();p.wait(timeout=3)
        p.stdout.close()


def local_get(port,path,token):
    conn=http.client.HTTPConnection('127.0.0.1',port,timeout=12)
    try:
        conn.request('GET',path,headers={'Authorization':'Bearer '+token} if token else {})
        result=conn.getresponse();require(result.status==200,'Original storage observation unavailable')
        data=result.read(2**20+1);require(len(data)<=2**20,'Storage observation exceeds bound')
        return json.loads(data)
    finally:conn.close()


def check_pod_owner(site,pod,name):
    rs,=[ref for ref in pod['metadata']['ownerReferences'] if ref.get('controller') and ref['kind']=='ReplicaSet']
    replica=site.kube('get','replicaset',rs['name'])
    owner,=[ref for ref in replica['metadata']['ownerReferences'] if ref.get('controller') and ref['kind']=='Deployment']
    dep=site.kube('get','deployment',name)
    require(replica['metadata']['uid']==rs['uid'] and owner['uid']==dep['metadata']['uid'] and owner['name']==name,
            'Observation Pod does not belong to the original storage deployment')


def current_inventory(body,bucket):
    """Prove absence of current keys using only the account's ListBucket permission."""
    from xml.etree import ElementTree as ET
    require(0<len(body)<=65536 and b'<!' not in body and b'\0' not in body,'Invalid product listing')
    try:
        root=ET.fromstring(body.decode('utf-8'))
    except (ET.ParseError,UnicodeError):
        raise ValueError('Invalid product listing') from None
    ns='{http://s3.amazonaws.com/doc/2006-03-01/}'
    require(root.tag==ns+'ListBucketResult','Unexpected product listing type')
    fields={}
    for item in root:
        tag=item.tag.removeprefix(ns)
        require(item.tag==ns+tag and tag in ('Name','Prefix','KeyCount','MaxKeys','IsTruncated','Delimiter','EncodingType',
                'StartAfter','ContinuationToken','NextContinuationToken') and tag not in fields and not len(item),
                'Product listing includes objects, prefixes or unsupported metadata')
        fields[tag]=item.text or ''
    expected={'Name':bucket,'MaxKeys':'1','KeyCount':'0','IsTruncated':'false'}
    require(all(fields.get(k)==v for k,v in expected.items()) and
            not any(v for k,v in fields.items() if k not in expected),'Expected empty, complete, unfiltered current product listing')
    return {'currentKeys':0,'bucketSHA256':hashlib.sha256(bucket.encode()).hexdigest()}


def private_bucket(site,steps):
    """Read the original restricted bucket through each currently required MinIO transport."""
    material=site.record['material'];secret=site.kube('get','secret',material['originalProduct'])
    cfg=json.loads(base64.b64decode(secret['data']['config.json'],validate=True))
    dns=material['minioDNS']
    pods=site.kube('get','pods','-l','app=minio')['items']
    pods=[p for p in pods if not p['metadata'].get('deletionTimestamp') and p.get('status',{}).get('containerStatuses') and
          all(c['ready'] for c in p['status']['containerStatuses'])]
    require(len(pods)==1,'Cannot identify the original ready MinIO pod')
    check_pod_owner(site,pods[0],'minio')
    native='native' in steps
    ports=[(9000,native)]
    if 'bridge' in steps and 'close' not in steps:ports.append((9443,True))
    path='/'+urllib.parse.quote(cfg['bucket'],safe='')
    dormant=material.get('unboundProduct',False)
    require(cfg['bucket']==material['productBucket'] and cfg['bucket']!=material['walBucket'] and
            re.fullmatch(r'[a-z0-9][a-z0-9.-]*[a-z0-9]',cfg['bucket']),'Unexpected product bucket')
    method,query=('GET','list-type=2&max-keys=1') if dormant else ('HEAD','')
    evidence={}
    for upstream,tls in ports:
        with forward(site.namespace,pods[0]['metadata']['name'],upstream) as local:
            conn=http.client.HTTPConnection('127.0.0.1',local,timeout=12)
            try:
                conn.connect()
                if tls:
                    ca=site.kube('get','secret',material['ca'])
                    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT);ctx.load_verify_locations(cadata=base64.b64decode(ca['data']['ca.crt'],validate=True).decode())
                    conn.sock=ctx.wrap_socket(conn.sock,server_hostname=dns)
                now=datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
                host=dns+':'+str(upstream);empty=hashlib.sha256(b'').hexdigest()
                signed='host;x-amz-content-sha256;x-amz-date';headers='host:'+host+'\nx-amz-content-sha256:'+empty+'\nx-amz-date:'+now+'\n'
                canonical=method+'\n'+path+'\n'+query+'\n'+headers+'\n'+signed+'\n'+empty
                scope=now[:8]+'/'+cfg['region']+'/s3/aws4_request'
                to_sign='AWS4-HMAC-SHA256\n'+now+'\n'+scope+'\n'+hashlib.sha256(canonical.encode()).hexdigest()
                key=('AWS4'+cfg['secret_key']).encode()
                for field in (now[:8],cfg['region'],'s3','aws4_request'):key=hmac.digest(key,field.encode(),'sha256')
                signature=hmac.digest(key,to_sign.encode(),'sha256').hex()
                auth='AWS4-HMAC-SHA256 Credential='+cfg['access_key']+'/'+scope+', SignedHeaders='+signed+', Signature='+signature
                conn.request(method,path+('?'+query if query else ''),headers={'Host':host,'X-Amz-Date':now,'X-Amz-Content-Sha256':empty,'Authorization':auth})
                response=conn.getresponse()
                require(response.status==200,'Signed read of the original restricted bucket failed')
                evidence[str(upstream)]={'verifiedTLS':tls,'bucketSHA256':hashlib.sha256(cfg['bucket'].encode()).hexdigest()}
                if dormant:
                    evidence[str(upstream)]['inventory']=current_inventory(response.read(65537),cfg['bucket'])
            finally:conn.close()
    return evidence


def native_state(site):
    timelines=site.target['timelines']
    require(timelines and all(isinstance(x,dict) and set(x)=={'tenant','timeline','pg'} and re.fullmatch('[0-9a-f]{32}',x['tenant'])
                     and re.fullmatch('[0-9a-f]{32}',x['timeline']) and x['pg'] in (17,18) for x in timelines),'Original PG17/18 timeline identities required')
    state={x['tenant']+'/'+x['timeline']:{} for x in timelines}
    require(len(state)==len(timelines),'Duplicate selected timeline')
    for name in ('safekeeper1','safekeeper2','safekeeper3','pageserver-managed'):
        config=site.target['owners'][name];service=site.kube('get','service',name)
        require(service['metadata']['uid']==config['serviceUID'],'Storage Service UID changed')
        labels=service['spec']['selector'];require(labels and list(labels.values()).count(name)>=1,'Unexpected storage service selector')
        pods=site.kube('get','pods','-l',','.join(k+'='+v for k,v in sorted(labels.items())))['items']
        pods=[p for p in pods if not p['metadata'].get('deletionTimestamp') and all(x['ready'] for x in p['status'].get('containerStatuses',[])) and p['status'].get('containerStatuses')]
        require(len(pods)==1,'Original storage service has no unique ready pod')
        pod=pods[0];check_pod_owner(site,pod,name)
        ports=[p for p in service['spec']['ports'] if p['name']=='http'];require(len(ports)==1,'Missing original HTTP management port')
        tokfile=config.get('observerTokenFile')
        token=safe_path(tokfile).read_text().strip() if tokfile else ''
        with forward(site.namespace,pod['metadata']['name'],ports[0]['port']) as port:
            sk=name.startswith('safekeeper')
            if sk:
                identity=local_get(port,'/v1/status',token)['id']
                require(identity==int(name[-1]),'Wrong physical Safekeeper ID')
            for row in timelines:
                key=row['tenant']+'/'+row['timeline']
                raw=local_get(port,'/v1/tenant/'+row['tenant']+'/timeline/'+row['timeline'],token)
                require(raw['tenant_id']==row['tenant'] and raw['timeline_id']==row['timeline'],'Storage returned another tenant or timeline')
                if sk:
                    snap={'id':identity,'term':int(raw['acceptor_state']['term']),'flush':lsn(raw['flush_lsn']),'commit':lsn(raw['commit_lsn']),'backup':lsn(raw['backup_lsn'])}
                else:
                    status=raw['state'];status=status.get('slug') if isinstance(status,dict) else status
                    snap={'active':status=='Active','pg':int(raw['pg_version']),**pageserver_progress(raw)}
                    require(snap['pg']==row['pg'],'Original database major version changed')
                state[key][name]=snap
    verify_native(state,state)
    return state


def object_readbacks(target):
    access=target['objects'];origin=urllib.parse.urlsplit(access['origin'])
    require(origin.scheme=='https' and origin.hostname and not origin.username and not origin.password and not origin.path and not origin.query and not origin.fragment,'Original HTTPS product origin required')
    ca=safe_path(access['caFile']).read_bytes()
    require(hashlib.sha256(ca).hexdigest()==access['caSHA256'],'Original public Console CA changed')
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT);ctx.load_verify_locations(cadata=ca.decode())
    rows=access['originals']
    inventory=access.get('inventories',[])
    require(rows or inventory,'Supply a retained object or an authenticated empty product inventory')
    found={};listed={};covered={}
    for fixture in inventory:
        route=fixture['path']
        require(re.fullmatch('/api/v1/projects/prj_[0-9a-f]{16}/branches/br_[0-9a-f]{16}/storage/buckets(?:/[^/?#]+/objects)?',route),'Invalid original product inventory path')
        browser=json.loads(safe_path(access['readerState']).read_bytes())
        cookies=[c['name']+'='+c['value'] for c in browser['cookies'] if c.get('secure') and c['domain'].lstrip('.')==origin.hostname and
                 route.startswith(c['path']) and (c.get('expires',-1)<=0 or c['expires']>time.time())]
        require(cookies and not any('\r' in x or '\n' in x for x in cookies),'Valid original secure Console reader session required')
        conn=http.client.HTTPSConnection(origin.hostname,origin.port or 443,context=ctx,timeout=30)
        try:
            branch=route.split('/')[6];is_objects=route.endswith('/objects')
            identities=[];after='';visited=set()
            while True:
                query=('?'+urllib.parse.urlencode({'after':after})) if after else ''
                conn.request('GET',route+query,headers={'Cookie':'; '.join(cookies),'Accept':'application/json'})
                res=conn.getresponse();require(res.status==200,'Original authorized object inventory unavailable')
                raw=res.read((1<<20)+1);require(len(raw)<=1<<20,'Original inventory response exceeds bound');value=json.loads(raw)
                require(value['branch_id']==branch and isinstance(value['items'],list),'Original inventory belongs to a different branch')
                identities.extend(item['key' if is_objects else 'name'] for item in value['items'])
                after=value.get('next_after','')
                if not after:break
                require(is_objects and isinstance(after,str) and after not in visited,'Repeated object inventory page');visited.add(after)
            identities.sort()
            require(identities==sorted(fixture['expected']),'Original product inventory changed')
            if is_objects:
                covered[(branch,route.split('/')[-2])]=set(identities)
            else:
                require(branch not in listed,'Duplicate original bucket inventory')
                listed[branch]=set(identities)
            found[hashlib.sha256(route.encode()).hexdigest()]={'items':len(identities),'sha256':hashlib.sha256(json.dumps(identities).encode()).hexdigest()}
        finally:conn.close()
    if inventory:
        require(listed and set(covered)=={(branch,urllib.parse.quote(bucket,safe='')) for branch,buckets in listed.items() for bucket in buckets},
                'Every original bucket requires an authenticated object listing')
        required={('/storage/v1/'+branch+'/'+bucket,key) for (branch,bucket),keys in covered.items() for key in keys}
        require(required=={(row['path'],row['key']) for row in rows},'Supply each original signed object byte fixture')
    for row in rows:
        url=urllib.parse.urlsplit(safe_path(row['urlFile']).read_text().strip())
        require((url.scheme,url.netloc)==(origin.scheme,origin.netloc) and not url.fragment and
                re.fullmatch('/storage/v1/br_[0-9a-f]{16}/[^/?#]+',url.path) and len(row['key'])>0
                and urllib.parse.parse_qs(url.query).get('key')==[row['key']] and url.path==row['path'],'Signed URL targets a different object')
        identity=hashlib.sha256((url.path+'\0'+row['key']).encode()).hexdigest()
        require(identity not in found and re.fullmatch('[a-f0-9]{64}',row['sha256']) and type(row['bytes']) is int and row['bytes']>=0,'Invalid original object receipt')
        conn=http.client.HTTPSConnection(origin.hostname,origin.port or 443,context=ctx,timeout=60)
        try:
            conn.request('GET',url.path+'?'+url.query,headers={'Accept-Encoding':'identity'})
            res=conn.getresponse();require(res.status==200,'Original signed object GET failed')
            digest=hashlib.sha256();length=0
            while True:
                chunk=res.read(256*1024)
                if not chunk:break
                length+=len(chunk);require(length<=row['bytes'],'Stored object length changed');digest.update(chunk)
            require(length==row['bytes'] and digest.hexdigest()==row['sha256'],'Original object contents changed')
            found[identity]={'bytes':length,'sha256':digest.hexdigest()}
        finally:conn.close()
    return found
