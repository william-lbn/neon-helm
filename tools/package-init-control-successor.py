#!/usr/bin/env python3
"""Freeze executable NeonVM carriers and the matching control workload releases over a retained standard archive."""
import argparse
from copy import deepcopy
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import tarfile

from standard_guest_successor import identity, key, native, portable_material_hash, project
from standard_neonvm_crd import supply
from standard_release_profile import document, encode, published_reference, require

HERE=Path(__file__).resolve().parent
def module(name,path):
    loader=importlib.util.spec_from_file_location(name,path)
    result=importlib.util.module_from_spec(loader);loader.loader.exec_module(result);return result
previous=module('previous_control',HERE/'package-control-successor.py')
base=previous.base
TEMPLATE='profiles/standard-site/runtime-catalog-template.json'
CV='profiles/standard-site/values/control.json'
PROV='profiles/standard-site/image-provenance.json'
RECIPE='docs/standard/releases/init-control.json'
def sha(f):
    with f.open('rb') as s:return hashlib.file_digest(s,'sha256').hexdigest()
def h(raw):return hashlib.sha256(raw).hexdigest()
def pin(ref,role):return published_reference(ref,ref.split('/',1)[0],role)
def digest(ref):return ref.split('@',1)[1]
def canonical(data):return (json.dumps(data,sort_keys=True,separators=(',',':'),allow_nan=False)+'\n').encode()

def pack(args):
    require(sha(args.base)==args.base_sha256,'predecessor archive differs')
    args.out.mkdir(parents=True,exist_ok=False)
    root=args.root=base.unpack(args.base,args.out)
    lockfile=root/'standard-source-lock.json';lock,old_lock=document(lockfile)
    release=lock['dualFlavorRelease'];old_guest=lock['guestRelease'];old_desc=release['manifestSHA256']
    helm=HERE.parent;prior=lock['helmCommit'];head=base.text(helm,'rev-parse','HEAD')
    require((head==prior if args.prepare else base.text(helm,'merge-base',head,prior)==prior),'unrelated Helm source')
    if not args.prepare:
        require(not base.text(helm,'diff','HEAD','--name-only'),'dirty maintained release source')
        base.export_changes(helm,prior,root,managed_profiles=(TEMPLATE,CV,PROV))
    evidence=previous.Evidence(root/'docs/standard/evidence'/('init-'+sha(args.carriers/'result.json')[:12]))
    ev=evidence.read
    final=ev('carriers/summary.json',args.carriers/'result.json')
    require(final['status']=='VERIFIED_SIX_NATIVE_INIT_CARRIERS' and len(final['carriers'])==6,'six verified carriers required')
    carriers={}
    for row in final['carriers']:
        group,pg,kind=row['flavor'],row['postgres'],row['kind']
        require(group in ('ordinary','b3') and ((kind=='kernel' and pg is None) or (kind=='disk' and pg in (17,18))),'unexpected carrier')
        name=group+'-'+('kernel' if pg is None else f'pg{pg}')
        ident=(group,pg);require(ident not in carriers,'duplicate carrier');carriers[ident]=row
        path=args.carriers/name;prefix='carriers/'+name+'/'
        require(ev(prefix+'result.json',path/'result.json')==row,'carrier result differs')
        observed=ev(prefix+'init.json',path/'native-init.json')
        original=ev(prefix+'original-manifest.json',path/'original-manifest.json',digest(row['originalImage'])[7:])
        manifest=ev(prefix+'manifest.json',path/'oci/blobs/sha256'/digest(row['image'])[7:],digest(row['image'])[7:])
        config=ev(prefix+'config.json',path/'formal-config.json',row['config'][7:])
        require(manifest['layers'][1:]==original['layers']==row['retainedLayers'] and manifest['layers'][0]['digest']==row['userspaceLayer']
                and manifest['config']['digest']==row['config'] and row['verifiedDescriptors']==len({v['digest'] for v in [manifest['config'],*manifest['layers']]})
                and row['status']=='PUBLISHED_VERIFIED_NATIVE_INIT' and observed==row['runtime'] and observed['exit']==0 and observed['uid']==36 and observed['gid']==34
                and observed['readback']==row['sourceAssetSHA256'] and config['config']['Labels']['io.neon.init-carrier.source']==row['source']
                and base.text(args.carriers/'autoscaling','rev-parse','HEAD')==row['source']
                and base.text(args.carriers/'autoscaling','rev-parse','HEAD^{tree}')==row['sourceTree'],'carrier source, readback or OCI lineage differs')
    orig_template,_=document(root/TEMPLATE,release['profileSHA256'][TEMPLATE]);template=deepcopy(orig_template)
    prov,_=document(root/PROV,release['profileSHA256'][PROV])
    rows={};kernels={}
    for row in template['releases']:
        pg,flavor=identity(row);name=key(row);group='ordinary' if flavor=='standard' else 'b3'
        disk,kernel=carriers[group,pg],carriers[group,None];previous_row=old_guest['rows'][name]
        disk_name=f'vm-compute-node-v{pg}';kn='vm-kernel-normal'
        birth=native(row);old_material=portable_material_hash(row)
        image=row['creation']['image'];vm=row['creation']['vm'];old_kernel=vm['kernel_image']
        require(old_material==previous_row['materialSHA256'] and digest(image)==digest(disk['originalImage'])==previous_row['manifest']
                and digest(old_kernel)==digest(kernel['originalImage']) and previous_row['kernelSHA256']==kernel['sourceAssetSHA256']
                and previous_row['asset']['diskSHA256']==disk['sourceAssetSHA256'] and birth['build_manifest_sha256']==previous_row['nativeSHA256'],
                'original disk, native policy, kernel or catalog differs')
        row['creation']['image']=pin(disk['image'],disk_name);vm['kernel_image']=pin(kernel['image'],kn)
        asset={**previous_row['asset'],'reference':row['creation']['image'],'config':disk['config'],'carrierSource':disk['source'],'baseManifest':digest(image)}
        kernels[group]={'reference':vm['kernel_image'],'config':kernel['config'],'vmlinuzSHA256':kernel['sourceAssetSHA256'],
                        'carrierSource':kernel['source'],'baseManifest':digest(old_kernel)}
        carrier_material=portable_material_hash(row)
        supply_values=vm['generic_guest']['supply']
        bounds=row['bounds']
        require(supply_values.get('qualified_birth_version',0)==0
                and (bounds['min_cpu_milli'],bounds['max_cpu_milli'],bounds['min_memory_mib'],bounds['max_memory_mib'])==(2000,2000,7168,8192)
                and sorted(int(x['vm_memory_bytes']) for x in supply_values['targets'])==[7<<30,8<<30],
                'qualified creation needs the two measured source targets and admitted CPU')
        supply_values['qualified_birth_version']=1
        rows[name]={**previous_row,'originalManifest':digest(image),'manifest':digest(disk['image']),
                    'originalKernelManifest':digest(old_kernel),'kernelManifest':digest(kernel['image']),'originalNativeSHA256':previous_row['nativeSHA256'],
                    'originalMaterialSHA256':old_material,'carrierMaterialSHA256':carrier_material,
                    'qualifiedBirthVersion':1,'materialSHA256':portable_material_hash(row),'asset':asset}
        if group=='b3':
            require(prov['images'][disk_name]==release['assets'][disk_name] and digest(prov['images'][disk_name]['reference'])==digest(image),'prior B3 disk differs')
            release['assets'][disk_name]=prov['images'][disk_name]=asset
    require(len(rows)==4 and set(kernels)=={'ordinary','b3'} and sha(args.site_catalog)==release['siteCatalogSHA256'],'original material count or site differs')
    require(prov['images']['vm-kernel-normal']==release['assets']['vm-kernel-normal'] and digest(prov['images']['vm-kernel-normal']['reference'])==kernels['b3']['baseManifest'],'prior B3 kernel differs')
    release['assets']['vm-kernel-normal']=prov['images']['vm-kernel-normal']=kernels['b3']
    prov.update(guestFlavors={k:v['asset'] for k,v in rows.items()},guestKernels=kernels)
    binding={**old_guest,'parentArchiveSHA256':args.base_sha256,'parentSourceLockSHA256':h(old_lock),'parentReleaseManifestSHA256':old_desc,
             'originalSiteCatalogSHA256':release['siteCatalogSHA256'],'originalTemplateSHA256':release['profileSHA256'][TEMPLATE],'rows':rows}
    require(project(orig_template,binding)==template,'portable three-way Guest projection differs')
    site_before=document(args.site_catalog)[0]
    site_carriers=project(site_before,binding,carriers_only=True)
    site_new=canonical(project(site_before,binding));(args.out/'site-catalog.json').write_bytes(site_new)
    require(canonical(project(site_carriers,binding))==site_new,'intermediate catalog lost its actual carrier bindings')
    (args.out/'site-catalog-carriers.json').write_bytes(canonical(site_carriers))
    built=ev('control/build.json',args.images/'build/result.json')
    public=ev('control/harbor.json',args.images/'harbor/result.json')
    src=built['source'];c=src['commit'];tree=src['tree'];ct=src['control_chart_tree']
    require(built['status']=='BUILT_VERIFIED' and public['status']=='PUBLISHED_VERIFIED' and built['commit']==public['commit']==c
            and public['build_sha256']==evidence.sums['control/build.json'] and public['tree']==tree and public['chart_tree']==ct
            and base.text(args.control,'rev-parse','HEAD')==c and base.text(args.control,'rev-parse','HEAD^')==lock['controlPlaneCommit']
            and base.text(args.control,'rev-parse','HEAD^{tree}')==tree and base.text(args.control,'rev-parse','HEAD:api')==src['api_tree']
            and base.text(args.control,'rev-parse','HEAD:web')==src['web_tree'] and base.text(helm,'rev-parse','HEAD:charts/neon-control-plane')==ct
            and ct==release['source']['auditedControlChartTree'],'unaligned control sources or OCI result')
    for f in ('api/go.mod','api/go.sum'):
        require(base.text(args.control,'rev-parse','HEAD:'+f)==base.text(args.control,'rev-parse','HEAD^:'+f),'SDK changed')
    values,_=document(root/CV,release['profileSHA256'][CV])
    for role,k in (('api','apiWorker'),('web','web')):
        ref=previous.image(evidence,role,args.images,public['images'][role],built['images'][role],c)
        require(values[role]['image']['reference']==release['workloadImages'][k],'installed control workload differs')
        values[role]['image']['reference']=release['workloadImages'][k]=ref
    args.pilot=args.images/'pilot'
    pilot_src=document(args.pilot/'pilot-control-build.json')[0]['source_commit']
    cmd=previous.pilot(evidence,args,{'pilot':pilot_src},c,public['images']['api']['digest'])
    release['source'].update(controlPlaneCommit=c,controlPlaneTree=tree,workloadCommits={'apiWorker':c,'web':c})
    binding.update(control={'commit':c,'tree':tree,'chartTree':ct,'workloadCommits':release['source']['workloadCommits']},
                   templateSHA256=h(encode(template)),siteCatalogSHA256=h(site_new),evidenceSHA256=evidence.sums)
    for name,data in [(TEMPLATE,template),(CV,values),(PROV,prov)]:
        content=encode(data);(root/name).write_bytes(content);release['profileSHA256'][name]=h(content)
        if args.prepare:(helm/name).write_bytes(content)
        else:require((helm/name).read_bytes()==content,'maintained profile differs '+name)
    recipe={'apiVersion':'neon-init-control-release-source/v1','parentHelm':prior,'parentArchiveSHA256':args.base_sha256,
            'control':c,'pilot':pilot_src,'carrierSource':carriers['ordinary',None]['source'],'materialSHA256':evidence.sums['carriers/summary.json'],
            'apiWebHarborSHA256':evidence.sums['control/harbor.json'],'pilotHarborSHA256':cmd['harborReceiptSHA256'],
            'catalogTemplateSHA256':binding['templateSHA256'],'controller':release['assets']['dsga403-controller']['reference']}
    if args.prepare:
        (helm/RECIPE).write_bytes(encode(recipe));return
    require(document(root/RECIPE)[0]==recipe and supply(root)[2]==lock['neonvmCRDs'],'source recipe or installed CRDs differ')
    prefix=evidence.directory.relative_to(root).as_posix()
    desc={'apiVersion':'neon-init-control-release/v1','parentArchiveSHA256':args.base_sha256,'parentSourceLockSHA256':h(old_lock),
          'parentReleaseManifestSHA256':old_desc,'sourceRecipeSHA256':h(encode(recipe)),'helmCommit':head,'control':release['source'],
          'workloadImages':release['workloadImages'],'neonvmCRDs':lock['neonvmCRDs'],'qualifiedComputePilot':cmd,'guestKernels':kernels,
          'retainedGuestRows':sorted(rows),'retainedGuestCommit':old_guest['computeCommit'],'evidenceSHA256':evidence.sums}
    (evidence.directory/'guest-release.json').write_bytes(encode(binding))
    (evidence.directory/'release.json').write_bytes(encode(desc));release['manifestSHA256']=h(encode(desc))
    release['siteCatalogSHA256']=binding['siteCatalogSHA256'];release['evidenceSHA256'].update({prefix+'/'+k:v for k,v in evidence.sums.items()})
    lock.update(helmCommit=head,controlPlaneCommit=c,controlRelease=desc,qualifiedComputePilot=cmd,guestRelease=binding)
    lockfile.write_bytes(encode(lock))
    inventory=root/'SHA256SUMS';members=sorted(f for f in root.rglob('*') if f.is_file() and f!=inventory)
    inventory.write_text(''.join(sha(f)+'  '+f.relative_to(root).as_posix()+'\n' for f in members));base.verified_files(root)
    def norm(i):
        i.uid=i.gid=i.mtime=0;i.uname=i.gname='';return i
    archive=args.out/'neon-standard.tgz'
    with archive.open('xb') as f,gzip.GzipFile(filename='',mode='wb',fileobj=f,mtime=0) as z,tarfile.open(fileobj=z,mode='w') as t:t.add(root,arcname='neon-standard',filter=norm)
    reopened=base.unpack(archive,args.out/'verify')
    require(sha(reopened/'standard-source-lock.json')==sha(lockfile),'reopened archive differs')
    report={'status':'VERIFIED_BRANCH_CONTROL_AND_NATIVE_CARRIERS','archive':str(archive),'sha256':sha(archive),'base':args.base_sha256,'helm':head,
            'sourceLockSHA256':sha(lockfile),'inventorySHA256':sha(inventory),'members':len(members)+1,'carrierSource':recipe['carrierSource'],'control':c,
            'pilot':cmd['image'],'workloads':release['workloadImages'],'siteCatalogSHA256':h(site_new),'guests':prov['guestFlavors'],'kernels':kernels}
    (args.out/'result.json').write_bytes(encode(report));print(json.dumps(report))

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for arg in ('base','control','images','carriers','site-catalog','out'):p.add_argument('--'+arg,required=True,type=Path)
    p.add_argument('--base-sha256',required=True);p.add_argument('--prepare',action='store_true');pack(p.parse_args())
