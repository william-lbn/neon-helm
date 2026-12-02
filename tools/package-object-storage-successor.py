#!/usr/bin/env python3
"""Derive a release from a verified standard archive and the original storage TLS image receipts."""
import argparse
import gzip
import hashlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import tarfile

from standard_release_profile import document, encode, require


def sha(data):
    return hashlib.sha256(data).hexdigest()


def git(repo,*args):
    return subprocess.check_output(['git','-C',str(repo),*args])


def text(repo,*args):
    return git(repo,*args).decode().strip()


def verified_files(root):
    lines=(root/'SHA256SUMS').read_text().splitlines()
    checked=set()
    for line in lines:
        checksum,name=line.split('  ',1)
        path=pathlib.PurePosixPath(name)
        require(not path.is_absolute() and '..' not in path.parts and name not in checked,'Invalid base file manifest')
        checked.add(name)
        require(sha((root/path).read_bytes())==checksum,'Base file checksum differs')
    require(checked=={p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file() and p!=root/'SHA256SUMS'},'Unlisted base file')


def unpack(archive,dst):
    with tarfile.open(archive,'r:gz') as tf:
        names=set()
        for member in tf.getmembers():
            name=pathlib.PurePosixPath(member.name)
            require((member.isfile() or member.isdir()) and not name.is_absolute() and name.parts[0]=='neon-standard'
                    and '..' not in name.parts and name not in names,'Invalid standard archive member')
            names.add(name)
        tf.extractall(dst,filter='data')
    root=dst/'neon-standard';verified_files(root)
    return root


def export_changes(repo,start,root,managed_profiles=()):
    allowed=('charts/','tools/','docs/standard/')
    paths=git(repo,'diff','--no-renames','--name-status','-z',start,'HEAD','--','charts','tools','docs/standard','profiles/standard-site','locks/pg17-helm-crd-source.json').decode().rstrip('\0').split('\0')
    for status,name in zip(paths[::2],paths[1::2],strict=True):
        if name in managed_profiles:
            require(status in ('A','M') and name.startswith('profiles/standard-site/'),'Invalid maintained profile delta')
            continue
        require(status in ('A','M') and (name.startswith(allowed) or name=='locks/pg17-helm-crd-source.json'),'Successor alters an unrelated or removed material')
        dst=root/name;dst.parent.mkdir(exist_ok=True,parents=True)
        dst.write_bytes(git(repo,'show','HEAD:'+name))
        mode=text(repo,'ls-tree','HEAD',name).split()[0]
        require(mode in ('100644','100755'),'Unexpected source mode')
        dst.chmod(0o755 if mode=='100755' else 0o644)


def chart(repo,tree,destination):
    if destination.exists():shutil.rmtree(destination)
    destination.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(git(repo,'archive','HEAD:'+tree))) as tf:
        require(all(e.isdir() or e.isfile() for e in tf),'Unexpected chart member')
        tf.extractall(destination,filter='data')


def bind_agent(root,release,agent_input,originals,registry):
    """Verify the next original Agent carrier, then change its two installation references."""
    path=pathlib.Path(agent_input).resolve()
    entry,_=document(path)
    proof={}
    for role in ('build','harbor','manifest','config','material'):
        row=entry['proofs'][role];proof[role],raw=document(path.parent/row['path'],row['sha256']);originals['owner_r5_'+role]=raw
    old=release['assets']['autoscaler-agent'];built=proof['build'];published=proof['harbor']['autoscaler-agent']
    manifest=proof['manifest'];config=proof['config'];rev=built['source_commit'];carrier=old['reference'].split('@')[1]
    digest='sha256:'+sha(originals['owner_r5_manifest']);cfg='sha256:'+sha(originals['owner_r5_config'])
    material=proof['material']
    require(built['status']=='PASS_REGISTERED_OWNER_IDLE_ROOT_READ_118' and
            material['schema']=='neon-agent-helm-increment/v1' and material['from']==4 and material['to']==5 and
            material['sourceCommit']==rev and material['sourceTree']==built['tree'] and material['sourceParent']==old['sourceCommit'] and
            material['image']==published['image'] and material['originalImage']==built['prior_agent_manifest'] and
            material['elfSHA256']==built['elf']['autoscaler-agent']['sha256'] and
            all(material['files'][file]==sha(originals['owner_r5_'+name]) for name,file in
                [('manifest','oci-manifest.json'),('config','oci-config.json'),('build','build.json'),('harbor','harbor.json')]) and
            material['files']['prior-harbor.json']==built['prior_release_receipt_sha256']==release['evidenceSHA256']['agentSuccessor'] and
            material['files']['prior-build.json']==release['evidenceSHA256']['agentSuccessorBuild'] and
            built['source_parent']==old['sourceCommit']==built['runtime_base'] and built['prior_agent_manifest']==registry+'/neon/autoscaler-agent@'+carrier
            and published['base_manifest']==carrier and published['source_commit']==rev and published['source_receipt_sha256']==sha(originals['owner_r5_build'])
            and published['status']=='PUBLISHED_VERIFIED' and published['image']==registry+'/neon/autoscaler-agent@'+digest
            and published['config']==cfg==manifest['config']['digest'] and config['os']=='linux' and config['architecture']=='amd64'
            and len({d['digest'] for d in [manifest['config'],*manifest['layers']]})==published['verified_descriptors']
            and built['elf']['autoscaler-agent']['sha256']==published['elf']['usr/bin/autoscaler-agent'],
            'Original Owner Agent source, ELF, carrier, registry or descriptors differ')
    if 'expectedCommit' in entry:require(rev==entry['expectedCommit'],'Owner Agent candidate differs')
    require(len(rev)==40 and len(published['elf']['usr/bin/autoscaler-agent'])==64 and manifest['layers'],'Invalid Owner material')
    pin='registry.invalid/neon/autoscaler-agent@'+digest
    asset=dict(old,reference=pin,sourceCommit=rev,sourceParent=old['sourceCommit'],baseManifest=carrier,config=cfg,
               elfSHA256=published['elf']['usr/bin/autoscaler-agent'])
    prof=root/'profiles/standard-site'
    for file in ('values/autoscaler.json','image-provenance.json'):
        dest=prof/file;value,raw=document(dest)
        require(sha(raw)==release['profileSHA256']['profiles/standard-site/'+file],'Original Agent profile changed')
        if file.startswith('values/'):
            require(value['images']['agent']==old['reference'],'Original Owner DaemonSet carrier differs');value['images']['agent']=pin
        else:
            require(value['images']['autoscaler-agent']==old,'Original Agent provenance differs');value['images']['autoscaler-agent']=asset
        dest.write_bytes(encode(value));release['profileSHA256']['profiles/standard-site/'+file]=sha(dest.read_bytes())
    release['assets']['autoscaler-agent']=asset;release['currentOwnerAgentCommit']=rev
    return {'commit':rev,'base':old['sourceCommit'],'reference':pin}


def package(args):
    bundle=pathlib.Path(args.out).resolve()
    bundle.mkdir(parents=True,exist_ok=False)
    base=pathlib.Path(args.base).resolve()
    require(sha(base.read_bytes())==args.base_sha256,'Original package SHA-256 differs')
    materials=pathlib.Path(args.evidence).resolve()
    head=pathlib.Path(args.control).resolve();helm=pathlib.Path(__file__).resolve().parents[1]
    root=unpack(base,bundle)
    lock_path=root/'standard-source-lock.json';lock,old_lock=document(lock_path)
    old_helm=lock['helmCommit'];old_cp=lock['controlPlaneCommit']
    new_cp=text(head,'rev-parse','HEAD');new_helm=text(helm,'rev-parse','HEAD')
    require(text(helm,'merge-base',old_helm,new_helm)==old_helm and text(head,'merge-base',old_cp,new_cp)==old_cp,'Successor has different source ancestry')
    require(not text(head,'status','--porcelain','--untracked-files=no') and not text(helm,'status','--porcelain','--untracked-files=no'),'Commit exact package sources')
    receipt,receipt_raw=document(materials/'result.json')
    built,built_raw=document(materials/'oci/build/result.json')
    published,published_raw=document(materials/'oci/harbor/result.json')
    sdk,sdk_raw=document(materials/'oci/storage-sdk.json')
    ct=text(head,'rev-parse','HEAD:charts/neon-control-plane')
    require(ct==text(helm,'rev-parse','HEAD:charts/neon-control-plane')==receipt['source']['control']['control_chart_tree']==published['chart_tree']
            and new_cp==receipt['source']['control']['commit']==built['commit']==published['commit']==sdk['commit']
            and receipt['status']=='QUALIFIED_COMPONENT_CANDIDATE' and built['status']=='BUILT_VERIFIED'
            and published['status']=='PUBLISHED_VERIFIED' and sha(built_raw)==published['build_sha256']==sdk['buildSHA256']
            and receipt['qualification']['render']['signed_only'] and receipt['qualification']['render']['standalone_gateway']
            and not receipt['kubernetes'] and not published['cluster_deployed'],'Unqualified new source, build or registry receipts')
    release=lock['dualFlavorRelease'];source=release['source']
    require(source['controlPlaneCommit']==old_cp and sdk['qualified_dependency']==source['controlPlaneSDK'],'Base release or effective SDK differs')
    for name,role in [('control-api','api'),('control-worker','api'),('storage-gateway','storageGateway')]:
        require(receipt['qualification']['build'][name]==built['images'][role]['verified_files']['/opt/neon-control/'+name]==sdk['programs'][name]['elfSHA256']
                and sdk['programs'][name]['moduleLinked'] and not sdk['programs'][name]['grantClientImported'],'Effective product ELF or linked SDK differs')
    retained={'web':('web',),'managedAuth':('services/auth',),'dataGateway':('api/internal/branchrelay','api/cmd/control-data-gateway'),
              'postgrest':('containers/services.lock.json','Dockerfile.postgrest','third_party/licenses/PostgREST-16.4-MIT.txt')}
    for role,paths in retained.items():
        require(role in release['workloadImages'] and all(text(head,'rev-parse',old_cp+':'+path)==text(head,'rev-parse',new_cp+':'+path) for path in paths),
                'Retained runtime source changed')
    originals={'storage_tls':receipt_raw,'storage_build':built_raw,'storage_harbor':published_raw,'storage_sdk':sdk_raw}
    pins={};registry=None
    for role,repo in [('api','dsga403-control-api'),('storageGateway','dsga403-storage-gateway')]:
        manifest,raw=document(materials/'oci/harbor'/(role+'-manifest.json'))
        originals['storage_'+role+'_manifest']=raw
        info=published['images'][role];bake=built['images'][role];dg='sha256:'+sha(raw)
        descriptors=[manifest['config'],*manifest['layers']]
        expected='/neon/'+repo+'@'+dg
        require(info['reference'].endswith(expected) and info['digest']==dg and manifest['schemaVersion']==2 and manifest['layers']
                and len({d['digest'] for d in descriptors})==info['blobs_verified'] and all(d['size']>0 for d in descriptors)
                and info['source_commit']==new_cp and info['config']==manifest['config']['digest']==bake['config_id']
                and info['staging_and_harbor_identical'] and bake['user']=='65532:65532','Published descriptor or source differs')
        authority=info['reference'][:-len(expected)]
        if registry is None:registry=authority
        require(registry==authority and '/' not in registry,'Inconsistent formal registry')
        pins[role]='registry.invalid/neon/'+repo+'@'+dg
    export_changes(helm,old_helm,root)
    chart(head,'charts/neon-control-plane',root/'control-plane-chart/neon-control-plane')
    chart(head,'charts/storage-gateway',root/'control-plane-chart/storage-gateway')
    values_file=root/'profiles/standard-site/values/control.json'
    values,raw=document(values_file)
    require(sha(raw)==release['profileSHA256']['profiles/standard-site/values/control.json'] and values['api']['image']['reference']==release['workloadImages']['apiWorker'],'Base control profile differs')
    values['api']['image']['reference']=pins['api'];values_file.write_bytes(encode(values))
    release['profileSHA256']['profiles/standard-site/values/control.json']=sha(values_file.read_bytes())
    standalone=root/'control-plane-chart/storage-gateway/values.yaml'
    original=standalone.read_text()
    require(original.count('  reference: ""')==1,'Unexpected independent Gateway image field')
    # Store deployment input beside the untouched source chart so its exact Git tree remains reproducible.
    (standalone.parent.parent/'storage-gateway-image.json').write_bytes(encode({'image':{'reference':pins['storageGateway']}}))
    owner=bind_agent(root,release,args.agent_input,originals,registry) if args.agent_input else None
    evidence=root/'docs/standard/evidence/object-storage-tls';evidence.mkdir(parents=True,exist_ok=False)
    evidence_hashes={}
    for role,raw in originals.items():
        (evidence/(role+'.json')).write_bytes(raw);evidence_hashes[role]=sha(raw)
    parent_manifest=release['manifestSHA256']
    derived={'baseArchiveSHA256':args.base_sha256,'baseSourceLockSHA256':sha(old_lock),'baseReleaseManifestSHA256':parent_manifest,
             'source':{'helm':new_helm,'control':new_cp,'controlChartTree':ct,'storageGatewayChartTree':text(head,'rev-parse','HEAD:charts/storage-gateway')},
             'retainedImageSources':dict.fromkeys(retained,old_cp),'newImageSources':{'apiWorker':new_cp,'storageGateway':new_cp},'newImagePins':pins,'evidenceSHA256':evidence_hashes}
    if owner:derived['ownerAgent']=owner
    descriptor=encode(derived);(evidence/'release.json').write_bytes(descriptor)
    release.update(manifestSHA256=sha(descriptor));release['evidenceSHA256'].update(evidence_hashes)
    release['workloadImages'].update(apiWorker=pins['api'],storageGateway=pins['storageGateway'])
    source.update(controlPlaneCommit=new_cp,auditedControlChartTree=ct)
    lock.update(helmCommit=new_helm,controlPlaneCommit=new_cp,objectStorageRelease=derived)
    from standard_neonvm_crd import supply as crd_supply
    lock['neonvmCRDs']=crd_supply(root)[2]
    lock_path.write_bytes(encode(lock))
    inventory=root/'SHA256SUMS';files=sorted(p for p in root.rglob('*') if p.is_file() and p!=inventory)
    inventory.write_text(''.join(sha(p.read_bytes())+'  '+p.relative_to(root).as_posix()+'\n' for p in files))
    verified_files(root)
    archive=bundle/'neon-standard.tgz'
    def normalize(info):
        info.uid=info.gid=info.mtime=0;info.uname=info.gname='';return info
    with archive.open('xb') as output,gzip.GzipFile(filename='',mode='wb',fileobj=output,mtime=0) as gz,tarfile.open(fileobj=gz,mode='w') as tf:
        tf.add(root,arcname='neon-standard',filter=normalize)
    final=unpack(archive,bundle/'verify')
    require((final/'standard-source-lock.json').read_bytes()==lock_path.read_bytes(),'Reopened release source differs')
    result=dict(status='VERIFIED_B4_SUCCESSOR',archive=str(archive),sha256=sha(archive.read_bytes()),members=len(files)+1,
                base=args.base_sha256,helm=new_helm,control=new_cp,images=release['workloadImages'],ownerAgent=owner,siteDeployed=False)
    (bundle/'receipt.json').write_bytes(encode(result));print(json.dumps(result))

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('base','base-sha256','control','evidence','out'):parser.add_argument('--'+name,required=True)
    parser.add_argument('--agent-input')
    package(parser.parse_args())
