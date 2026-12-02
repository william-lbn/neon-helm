"""Create operation-owned storage transport material without changing the original credentials."""
import base64
import json
import pathlib
import re
import tempfile

from standard_branch_relay import issue
from standard_storage_observation import require
from standard_storage_transition import bridge_config, digest


def payloads(site,material,old):
    original={k:base64.b64decode(v,validate=True) for k,v in old['data'].items()}
    cfg=json.loads(original['config.json'])
    dns=material['minioDNS']
    require(cfg['endpoint'] in ('http://minio:9000','http://'+dns+':9000') and cfg['lab_http'] is True and
            cfg['access_key'].encode()==original['accessKey'] and cfg['secret_key'].encode()==original['secretKey'] and
            original['accessKey'] and original['secretKey'] and cfg['bucket']==material['productBucket'] and
            cfg['bucket']!=material['walBucket'],'Product credentials or retained MinIO endpoint differ')
    pki=site.state/'pki'
    if not pki.exists():
        with tempfile.TemporaryDirectory(dir=site.state) as tmp:
            pending=pathlib.Path(tmp)
            site.command('openssl','req','-x509','-newkey','ec','-pkeyopt','ec_paramgen_curve:P-256','-nodes','-days','3650',
                         '-subj','/CN=Neon retained object transport','-addext','basicConstraints=critical,CA:TRUE,pathlen:0',
                         '-addext','keyUsage=critical,keyCertSign,cRLSign','-keyout',str(pending/'root.key'),'-out',str(pending/'root.crt'))
            pending.rename(pki)
    ca=pki/'root.crt';key=pki/'root.key'
    require(site.command('openssl','x509','-in',str(ca),'-pubkey','-noout')==site.command('openssl','pkey','-in',str(key),'-pubout'),
            'Retained storage CA key or certificate changed')
    out={material['ca']:('Opaque',{'ca.crt':ca.read_bytes()})}
    for field,name in [('minioLeaf',dns),('productLeaf',material['s3DNS'])]:
        pair=issue(site,pki/field,name,'serverAuth',key,ca,'Neon retained object transport')
        out[material[field]]=('kubernetes.io/tls',{k:v.encode() for k,v in pair.items()})
    for field,native in [('bridgeOriginal',False),('bridgeNative',True)]:
        out[material[field]]=('Opaque',{'nginx.conf':bridge_config(native,dns).encode()})
    for field,port in [('productBridge',9443),('productFinal',9000)]:
        data=dict(original)
        data['config.json']=json.dumps(dict(cfg,endpoint='https://'+dns+':'+str(port),lab_http=False),separators=(',',':')).encode()
        out[material[field]]=('Opaque',data)
    return out


def create_material(site):
    material=site.record['material']
    original=site.kube('get','secret',material['originalProduct'])
    for name,(kind,data) in payloads(site,material,original).items():
        encoded={k:base64.b64encode(v).decode() for k,v in data.items()}
        expected=digest(encoded)
        owner=site.record['planSHA256']
        entry=site.record.setdefault('preparedSecrets',{}).setdefault(name,{'dataSHA256':expected})
        require(entry['dataSHA256']==expected,'Prepared material no longer matches the private operation')
        site.save()
        resource=site.optional_secret(name)
        if resource is None:
            require('uid' not in entry,'A prepared Secret was removed')
            obj={'apiVersion':'v1','kind':'Secret','metadata':{'name':name,'namespace':site.namespace,
                 'annotations':{'neon.tech/storage-operation':owner}},'type':kind,'immutable':True,'data':encoded}
            site.command('kubectl','-n',site.namespace,'create','-f','-',data=json.dumps(obj).encode())
            resource=site.kube('get','secret',name)
        require(resource['metadata'].get('annotations',{}).get('neon.tech/storage-operation')==owner and
                resource.get('immutable') is True and resource['type']==kind and resource['data']==encoded and
                entry.get('uid',resource['metadata']['uid'])==resource['metadata']['uid'],'Prepared Secret is foreign or has changed')
        entry['uid']=resource['metadata']['uid'];site.save()


def bind_material(target,values,lock):
    core=values['core'];pages=values['pageserver'];control=values['control'];store=control['objectStorage']
    require(store['enabled'] and not store['s3'].get('gatewayService') and store['s3']['apiListenerEnabled'] and
            pages['config']['create'] and core['minio']['enabled'] and core['safekeeper']['replicas']==3 and
            not core['minio'].get('internalTLS') and not store.get('internalTLS'),'Original in-process product storage and three WAL owners required')
    require(store['existingSecret']==core['minio']['productStorage']['existingSecret'] and
            pages['objectStoreSecret']==core['minio']['existingSecret'],'Control, Pageserver and MinIO reference different original credentials')
    registry=target['registry'];prefix=target.get('registryProject','neon')
    require(re.fullmatch(r'[a-z0-9.-]+(?::[0-9]{1,5})?',registry) and re.fullmatch('[a-z0-9]+(?:[-._][a-z0-9]+)*',prefix),'Invalid site registry or project')
    def site_ref(pin):
        require(pin.startswith('registry.invalid/neon/'),'Unexpected packaged registry prefix')
        return registry+'/'+prefix+'/'+pin.split('registry.invalid/neon/',1)[1]
    web=site_ref(lock['dualFlavorRelease']['workloadImages']['web'])
    require(control['web']['image']['reference']==web,'Original Web carrier differs from the verified Nginx image')
    dns='minio.'+target['namespace']+'.svc.'+target['clusterDomain']
    cp=(control.get('fullnameOverride') or target['releases']['control']['name']+'-control')[:50].rstrip('-')
    suffix=digest(target)[:12]
    result={field:'objtls-'+stem+'-'+suffix for field,stem in [('ca','ca'),('minioLeaf','minio'),('productLeaf','product'),('bridgeNative','native'),
            ('bridgeOriginal','bridge'),('productBridge','cfgb'),('productFinal','cfgf')]}
    result.update(minioDNS=dns,s3DNS=cp+'-s3.'+target['namespace']+'.svc.'+target['clusterDomain'],webImage=web,controlName=cp,
                  apiImage=site_ref(lock['objectStorageRelease']['newImagePins']['api']),originalProduct=store['existingSecret'],
                  originalRoot=core['minio']['existingSecret'],walBucket=core['minio']['bucket'],productBucket=core['minio']['productStorage']['bucket'])
    require(set((result['originalProduct'],result['originalRoot']))<=set(target['secretUIDs']),'Both original Secret UIDs must be supplied')
    return result


def secure_values(values,which,material,step):
    result=json.loads(json.dumps(values))
    if which=='core':
        result['minio']['internalTLS']={'caSecret':material['ca'],'serverSecret':material['minioLeaf'],'serverDNS':material['minioDNS']}
        result['minio']['productStorage']['existingSecret']=material['productFinal']
    elif which=='pageserver':
        result['objectStoreCASecret']=material['ca']
        result['config']['objectStoreEndpoint']='https://'+material['minioDNS']+':9000'
    else:
        result['objectStorage'].update(existingSecret=material['productBridge' if step=='product' else 'productFinal'],
            internalTLS={'caSecret':material['ca'],'minioDNS':material['minioDNS'],'s3DNS':material['s3DNS'],'s3ServerSecret':material['productLeaf']})
        result['api']['image']['reference']=material['apiImage']
    return result
