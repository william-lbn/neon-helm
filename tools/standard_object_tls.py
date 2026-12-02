"""Bind private MinIO bytes, WAL and the product S3 listener to site-owned identities."""
import hashlib

from standard_branch_relay import issue


def object_tls_mode(settings):
    mode=settings.get('objectStorageTransport')
    lab=settings.get('allowLabHTTPObjectStorage')
    if mode is None and lab is True:
        return False
    if mode=='site-tls' and lab is False:
        return True
    raise ValueError('Choose objectStorageTransport=site-tls with allowLabHTTPObjectStorage=false, or explicitly authorize the original HTTP profile')


def bind_values(config, control, core, pages):
    namespace=config['namespaces']['workload']
    domain=config['clusterDomain']
    suffix=hashlib.sha256(config['name'].encode()).hexdigest()[:12]
    ca='object-ca-'+suffix
    internal={'caSecret':ca,'serverSecret':'object-minio-'+suffix,'serverDNS':'minio.'+namespace+'.svc.'+domain}
    release=config['releases']['control']['release']
    name=(control.get('fullnameOverride') or release+'-control')[:50].rstrip('-')
    s3=control['objectStorage']['s3']
    gateway=s3.get('gatewayService')
    if gateway:
        raise ValueError('A separately installed S3 gateway requires its own issued service identity and release')
    product={'caSecret':ca,'minioDNS':internal['serverDNS'],'s3DNS':name+'-s3.'+namespace+'.svc.'+domain,
             's3ServerSecret':'object-product-'+suffix}
    core['minio']['internalTLS']=internal
    control['objectStorage']['internalTLS']=product
    pages['objectStoreCASecret']=ca
    pages['config']['objectStoreEndpoint']='https://'+internal['serverDNS']+':9000'


def prepare_credentials(site):
    core=site.values['core']['minio']['internalTLS']
    product=site.values['control']['objectStorage']['internalTLS']
    pk=site.state/'pki'
    key,ca=site.rootCA('object-bytes-root')
    trust=site.secret(core['caSecret'],{'ca.crt':ca.read_text()},immutable=True)
    report={'caSecret':core['caSecret'],'caUID':trust['metadata']['uid'],'caSHA256':hashlib.sha256(ca.read_bytes()).hexdigest(),'listeners':{}}
    leaves=[(core['serverSecret'],core['serverDNS'])]
    if site.values['control']['objectStorage']['enabled']:
        leaves.append((product['s3ServerSecret'],product['s3DNS']))
    for name,dns in leaves:
        pair=issue(site,pk/name,dns,'serverAuth',key,ca,common_name='Neon object storage')
        actual=site.secret(name,pair,type='kubernetes.io/tls',immutable=True)
        report['listeners'][name]={'uid':actual['metadata']['uid'],'dns':dns,'sha256':hashlib.sha256(pair['tls.crt'].encode()).hexdigest()}
    site.report['objectStorageTrust']=report
    site.save()
