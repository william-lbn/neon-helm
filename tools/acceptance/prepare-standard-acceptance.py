#!/usr/bin/env python3
"""从本次真实安装回执建立验收目录，并通过公开API创建新组织。"""
import argparse,base64,hashlib,http.cookiejar,json,os,pathlib,secrets,subprocess,sys,urllib.request
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
from standard_acceptance_catalog import catalog_for_acceptance, original_install_inputs
from standard_console import console_client
p=argparse.ArgumentParser();p.add_argument('--site',required=True);p.add_argument('--deployment',required=True);p.add_argument('--out',required=True)
p.add_argument('--installed-package',type=pathlib.Path,help='Original standard package if stored separately from the installed Charts')
a=p.parse_args();os.umask(0o077)
siteFile=pathlib.Path(a.site).resolve();site=json.loads(siteFile.read_text());receiptFile=pathlib.Path(a.deployment).resolve();receipt=json.loads(receiptFile.read_text());out=pathlib.Path(a.out).resolve()
if receipt['status']!='installed' or receipt['site']!=site['name'] or receipt['inputSHA256']!=hashlib.sha256(siteFile.read_bytes()).hexdigest():raise RuntimeError('Actual standard installation and its exact original input must complete first')
entries=[dict(v,id=k,chart=str((siteFile.parent/v['chart']).resolve())) for k,v in site['releases'].items()]
os.environ['KUBECONFIG']=site['kubeconfig'];entry=site['releases']['control']
def kube(*args):return json.loads(subprocess.check_output(['kubectl',*args,'-o','json'],timeout=40))
installed_package=original_install_inputs(siteFile,site,receipt,a.installed_package)
if receipt.get('clusterUID')!=kube('get','namespace','kube-system')['metadata']['uid']:raise RuntimeError('集群身份与原安装回执不符')
values=json.loads(subprocess.check_output(['helm','get','values',entry['release'],'-n',entry['namespace'],'--all','-o','json'],timeout=40));secret=kube('-n',entry['namespace'],'get','secret',values['api']['existingSecret'])
namespace=kube('get','namespace',entry['namespace'])
for kind,name,actual in [('Namespace',entry['namespace'],namespace),('Secret',values['api']['existingSecret'],secret)]:
 original=next(r for r in receipt['createdResources'] if r['kind']==kind and r['name']==name and (kind=='Namespace' or r['namespace']==entry['namespace']))
 if actual['metadata']['uid']!=original['uid']:raise RuntimeError('Acceptance receipt refers to a different installation incarnation')
admin=base64.b64decode(secret['data']['admin-password']).decode().strip()
catalog=kube('-n',entry['namespace'],'get','secret',values['dsga']['runtimeCatalogSecret'])
catalog_proof=catalog_for_acceptance(receiptFile,receipt,entry,catalog,namespace['metadata']['uid'])
base,jar,client=console_client(receiptFile,values,entry,kube)
with client.open(urllib.request.Request(base+'/auth/login',data=json.dumps({'username':'admin','password':admin}).encode(),headers={'Content-Type':'application/json'}),timeout=40) as r:
 if r.status!=200:raise RuntimeError('Public login failed')
out.mkdir(mode=0o700)
(out/'site.json').write_text(json.dumps({'releases':entries,'deploymentReceipt':str(receiptFile),'siteConfig':str(siteFile),'installedPackage':str(installed_package),'catalogProof':catalog_proof},indent=2)+'\n')
name='Standard Helm acceptance '+secrets.token_hex(6);intent={'name':name};(out/'organization-intent.json').write_text(json.dumps(intent)+'\n');headers={'Content-Type':'application/json','X-CSRF-Token':next(c.value for c in jar if c.name=='neon_v2_csrf')}
with client.open(urllib.request.Request(base+'/api/v1/organizations',data=json.dumps(intent).encode(),headers=headers),timeout=40) as r:
 if r.status!=201:raise RuntimeError('Public organization creation unconfirmed')
 organization=json.load(r)
(out/'organization.json').write_text(json.dumps(organization,indent=2)+'\n');print(json.dumps({'status':'acceptance-prepared','organization':organization['id'],'out':str(out),'deploymentReceipt':str(receiptFile)}))
