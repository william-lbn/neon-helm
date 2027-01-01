"""Build one bounded storage transition from the original and candidate Helm objects."""
import copy
import hashlib
import json
import re

from standard_storage_observation import require


# Only one Safekeeper deployment changes in each WAL step, including rollback.
STEPS=('bridge','wal1','wal2','wal3','pages','product','native','product-final','pages-final',
       'wal3-final','wal2-final','wal1-final','close')


def role(step):
    if step.startswith('pages'):return 'pageserver'
    if step.startswith('product'):return 'control'
    return 'core'


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def indexed(raw, ns):
    import yaml
    result={}
    for obj in yaml.safe_load_all(raw):
        if obj is None:continue
        meta=obj['metadata']
        if meta.get('annotations',{}).get('helm.sh/hook'):continue
        key=(obj['apiVersion'],obj['kind'],meta.get('namespace',ns),meta['name'])
        require(key not in result,'Duplicate rendered resource');result[key]=obj
    return result


def select(items,kind,name):
    matches=[v for k,v in items.items() if k[1]==kind and k[3]==name]
    require(len(matches)==1,'Original resource is unavailable or ambiguous: '+kind+'/'+name)
    return matches[0]


def replace_string(obj,old,new):
    if isinstance(obj,str):return obj.replace(old,new)
    if isinstance(obj,dict):return {k:replace_string(v,old,new) for k,v in obj.items()}
    if isinstance(obj,list):return [replace_string(v,old,new) for v in obj]
    return obj


def bridge_config(native,minio_dns):
    require(re.fullmatch('[a-z0-9.-]+',minio_dns),'Invalid MinIO Service DNS')
    servers=[]
    for exposed,upstream in ((9443,9000),(9444,9001)):
        tls=('proxy_ssl_verify on; proxy_ssl_server_name on; proxy_ssl_name '+minio_dns+'; '
             'proxy_ssl_trusted_certificate /run/legacy-ca/ca.crt;') if native else ''
        servers.append('server { listen '+str(exposed)+' ssl; ssl_certificate /run/legacy-leaf/tls.crt; '
                       'ssl_certificate_key /run/legacy-leaf/tls.key; location / { '+tls+' proxy_http_version 1.1; '
                       'proxy_set_header Host $http_host; proxy_set_header Upgrade $http_upgrade; '
                       'proxy_set_header Connection $conn; proxy_request_buffering off; proxy_buffering off; '
                       'proxy_next_upstream off; proxy_pass '+('https' if native else 'http')+'://127.0.0.1:'+str(upstream)+'; } }')
    return ('worker_processes 1; pid /tmp/nginx.pid; error_log /dev/null; events {worker_connections 1024;} '
            'http { access_log off; client_max_body_size 0; client_body_temp_path /tmp/body; proxy_temp_path /tmp/proxy; '
            'fastcgi_temp_path /tmp/fastcgi; uwsgi_temp_path /tmp/uwsgi; scgi_temp_path /tmp/scgi; '
            'ssl_protocols TLSv1.2 TLSv1.3; map $http_upgrade $conn { default upgrade; \'\' \'\'; } '
            'proxy_read_timeout 300s; proxy_send_timeout 300s; '+''.join(servers)+' }\n')


def add_bridge(dep,service,material,native):
    pod=dep['spec']['template']['spec']
    require(not any(c['name']=='retained-minio-tls' for c in pod['containers']),'Original MinIO already has a different compatibility listener')
    names={'legacy-leaf':material['minioLeaf'],'legacy-ca':material['ca'],'legacy-conf':material['bridgeNative' if native else 'bridgeOriginal']}
    vol=pod.setdefault('volumes',[])
    require(not {x['name'] for x in vol}&(set(names)|{'legacy-tmp'}),'Original volume name conflicts with transition')
    for name,secret in names.items():
        vol.append({'name':name,'secret':{'secretName':secret,'defaultMode':292}})
    vol.append({'name':'legacy-tmp','emptyDir':{'sizeLimit':'64Mi'}})
    mounts=[{'name':k,'mountPath':'/run/'+k,'readOnly':True} for k in names]
    mounts.append({'name':'legacy-tmp','mountPath':'/tmp'})
    pod['containers'].append({'name':'retained-minio-tls','image':material['webImage'],'imagePullPolicy':'IfNotPresent',
         'command':['nginx','-c','/run/legacy-conf/nginx.conf','-g','daemon off;'],'ports':[{'name':'tls-api','containerPort':9443},{'name':'tls-console','containerPort':9444}],
         'securityContext':{'runAsNonRoot':True,'runAsUser':101,'runAsGroup':101,'allowPrivilegeEscalation':False,'readOnlyRootFilesystem':True,
                            'capabilities':{'drop':['ALL']},'seccompProfile':{'type':'RuntimeDefault'}},
         'resources':{'requests':{'cpu':'25m','memory':'32Mi'},'limits':{'cpu':'500m','memory':'128Mi'}},
         'readinessProbe':{'tcpSocket':{'port':'tls-api'},'periodSeconds':3},'volumeMounts':mounts})
    ports=service['spec']['ports']
    require(service['spec']['type']=='ClusterIP' and not any(p['port'] in (9443,9444) or p['name'] in ('tls-api','tls-console') for p in ports),'Original Service or transition ports changed')
    ports.extend({'name':name,'port':port,'targetPort':name} for name,port in [('tls-api',9443),('tls-console',9444)])


def build_step(step,base,secure,namespace,material):
    require(step in STEPS,'Unknown storage maintenance phase')
    original=indexed(base,namespace);new=indexed(secure,namespace)
    if role(step)=='control':
        # Only the selected control release can acquire the published binary and TLS wiring.
        result=copy.deepcopy(original)
        allowed={material['controlName']+'-'+s for s in ('api','worker','web','s3','minio-console-https','s3-https')}
        for key in set(original)|set(new):
            if original.get(key)!=new.get(key):
                require(key in new and key[1] in ('Deployment','ConfigMap','Service') and key[3] in allowed,
                        'Control overlay affects an unrelated resource')
                result[key]=copy.deepcopy(new[key])
        if step=='product':
            name=material['controlName']+'-minio-console-https'
            configs=[v for k,v in result.items() if (k[1],k[3])==('ConfigMap',name)]
            for config in configs:
                require('minio:9001' in config['data']['nginx.conf'],'Original management backend changed')
                config['data']['nginx.conf']=config['data']['nginx.conf'].replace('minio:9001','minio:9444')
                annotations=select(result,'Deployment',name)['spec']['template']['metadata']['annotations']
                annotations['checksum/config']=digest(config['data'])
        return result
    if role(step)=='pageserver':
        result=copy.deepcopy(original)
        dep=select(new,'Deployment','pageserver-managed')
        cm=next(v['configMap']['name'] for v in dep['spec']['template']['spec']['volumes'] if v['name']=='config')
        select(new,'ConfigMap',cm)
        for key,obj in new.items():
            if (key[1],key[3]) in [('ConfigMap',cm),('Deployment','pageserver-managed')]:
                require(key in original,'Original Pageserver control resource is missing')
                result[key]=copy.deepcopy(obj)
        if step=='pages':result={k:replace_string(v,'https://'+material['minioDNS']+':9000','https://'+material['minioDNS']+':9443') for k,v in result.items()}
        rendered=select(result,'ConfigMap',cm)
        pod=select(result,'Deployment','pageserver-managed')['spec']['template']
        pod.setdefault('metadata',{}).setdefault('annotations',{})['neon.tech/object-storage-config']=digest(rendered['data'])
        return result
    result=copy.deepcopy(original)
    pos=STEPS.index(step)
    native=pos>=STEPS.index('native')
    key=lambda name,kind:next(k for k in original if k[1]==kind and k[3]==name)
    if native:result[key('minio','Deployment')]=copy.deepcopy(select(new,'Deployment','minio'))
    if step!='close':add_bridge(select(result,'Deployment','minio'),select(result,'Service','minio'),material,native)
    for n in (1,2,3):
        if pos>=STEPS.index('wal'+str(n)):
            name='safekeeper'+str(n)
            item=copy.deepcopy(select(new,'Deployment',name))
            if pos<STEPS.index('wal'+str(n)+'-final'):
                item=replace_string(item,'https://'+material['minioDNS']+':9000','https://'+material['minioDNS']+':9443')
            result[key(name,'Deployment')]=item
    # The standard retained profile has a separate, independently rolled managed Pageserver.
    require(not any(k[1]=='Deployment' and k[3]=='pageserver' for k in original),'Embedded Pageserver requires a separately bound original owner')
    return result


def plain(items):
    return [items[k] for k in sorted(items)]
