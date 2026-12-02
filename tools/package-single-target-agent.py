#!/usr/bin/env python3
"""Bind the executable single-target Owner Agent to the same measured policy as the control plane."""
import argparse
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import tarfile

from standard_release_profile import document, encode, published_reference, require

HERE=Path(__file__).resolve().parent
loader=importlib.util.spec_from_file_location('controller_release',HERE/'package-controller-successor.py')
previous=importlib.util.module_from_spec(loader);loader.loader.exec_module(previous)
base=previous.base;sha=previous.sha
VALUES='profiles/standard-site/values/autoscaler.json'
PROV='profiles/standard-site/image-provenance.json'
RECIPE='docs/standard/releases/single-target-agent.json'

def pack(args):
    require(sha(args.base)==args.base_sha256,'predecessor archive differs')
    args.out.mkdir(parents=True,exist_ok=False)
    root=base.unpack(args.base,args.out)
    lockfile=root/'standard-source-lock.json';lock,rawlock=document(lockfile);l=lock['dualFlavorRelease']
    parent,source=lock['helmCommit'],base.text(HERE.parent,'rev-parse','HEAD')
    require(base.text(HERE.parent,'merge-base',parent,source)==parent,'unrelated release source')
    if not args.prepare:
        require(not base.text(HERE.parent,'diff','HEAD','--name-only'),'dirty Helm release source')
        base.export_changes(HERE.parent,parent,root,managed_profiles=(VALUES,PROV))
    d=args.build;report,braw=document(d/'result.json');harbor,hraw=document(args.harbor/'result.json')
    require(set(harbor)=={'autoscaler-agent'},'single-role Harbor release required')
    h=harbor['autoscaler-agent'];old=l['assets']['autoscaler-agent'];role='autoscaler-agent';relative='usr/bin/autoscaler-agent'
    cfg=h['config'];rev=report['source_commit'];pin=published_reference(h['image'],h['image'].split('/',1)[0],role)
    repo=d/'autoscaling';sdk=lock['controlPlaneSDKCommit']
    require(report['status']=='VERIFIED_RETAINED_AGENT_SINGLE_TARGET' and report['policy_source']==sdk
            and h['status']=='PUBLISHED_VERIFIED' and h['source_commit']==base.text(repo,'rev-parse','HEAD')==rev
            and base.text(repo,'rev-parse','HEAD^{tree}')==report['tree'] and base.text(repo,'rev-parse','HEAD^')==report['source_parent']==report['runtime_base']==old['sourceCommit']
            and old['reference'].endswith('@'+h['base_manifest']) and report['prior_agent_manifest'].endswith('@'+h['base_manifest'])
            and sha(d/'result.json')==h['source_receipt_sha256'] and sha(d/'autoscaling.bundle')==report['source_bundle_sha256']
            and h['elf']=={relative:sha(d/'bin/autoscaler-agent')} and h['elf'][relative]==report['elf'][role]['sha256'],'Agent binary, source or previous carrier differs')
    for name,blob in report['policy_blobs'].items():
        require(name.startswith('pkg/dsga/policy/') and base.text(repo,'rev-parse','HEAD:'+name)==blob
                and base.text(args.sdk,'rev-parse',sdk+':'+name)==blob,'control SDK and Owner code differ')
    for f,row in report['tests'].items():
        require(Path(f).name==f and sha(d/f)==row['sha256'] and bool(row['tests']),'single-target or retained Owner regression evidence differs')
    old_reference=h['base_manifest'][7:];old_config=old['config'][7:]
    def original(want):
        for f in (root/'docs/standard/evidence').rglob('*.json'):
            if sha(f)==want:return json.loads(f.read_bytes())
        raise ValueError('mandatory original OCI metadata absent: '+want)
    prev_manifest=original(old_reference);prev_config=original(old_config)
    oci=args.harbor/role;address=pin.rsplit('@',1)[1]
    manifest,mraw=previous.oci_manifest(oci,address)
    with tarfile.open(oci/'release.oci.tar','r:') as archive:
        craw=archive.extractfile('blobs/sha256/'+cfg[7:]).read()
        descriptor=manifest['layers'][-1];member=archive.getmember('blobs/sha256/'+descriptor['digest'][7:])
        require(member.size==descriptor['size'],'Agent layer size differs')
        stream=archive.extractfile(member)
        require('sha256:'+hashlib.file_digest(stream,'sha256').hexdigest()==descriptor['digest'],'Agent tar layer differs')
        stream=archive.extractfile(member)
        with tarfile.open(fileobj=stream,mode='r|*') as layer:
            entries=set()
            for item in layer:
                name=item.name.removeprefix('./').removesuffix('/')
                require(name not in entries and item.uid==item.gid==0 and item.mode==0o755,
                        'Agent layer entry repeated or metadata differs')
                entries.add(name)
                if name in ('usr','usr/bin'):
                    require(item.isdir(),'Agent parent path must be a directory')
                else:
                    require(name==relative and item.isfile() and
                            hashlib.file_digest(layer.extractfile(item),'sha256').hexdigest()==h['elf'][relative],
                            'unexpected Agent OCI file or executable content')
            require(relative in entries,'Agent ELF missing from original layer')
    current=json.loads(craw)
    require('sha256:'+hashlib.sha256(craw).hexdigest()==cfg==manifest['config']['digest'] and prev_config['rootfs']['diff_ids']==current['rootfs']['diff_ids'][:-1]
            and prev_manifest['layers']==manifest['layers'][:-1] and len({d['digest'] for d in (manifest['config'],*manifest['layers'])})==h['verified_descriptors']
            and {k:v for k,v in current['config'].items() if k!='Labels'}=={k:v for k,v in prev_config['config'].items() if k!='Labels'},
            'Owner carrier lineage or original command changed')
    new={**old,'reference':pin,'sourceCommit':rev,'sourceParent':old['sourceCommit'],'baseManifest':h['base_manifest'],'config':cfg,'elfSHA256':h['elf'][relative]}
    val=document(root/VALUES,l['profileSHA256'][VALUES])[0];prov=document(root/PROV,l['profileSHA256'][PROV])[0]
    require(val['images']['agent']==old['reference'] and prov['images'][role]==old,'predecessor Agent profile differs')
    val['images']['agent']=pin;prov['images'][role]=new
    for k,v in ((VALUES,val),(PROV,prov)):
        encoded=encode(v)
        if args.prepare:(HERE.parent/k).write_bytes(encoded)
        else:require((HERE.parent/k).read_bytes()==encoded,'maintained defaults differ')
        (root/k).write_bytes(encoded);l['profileSHA256'][k]=sha(root/k)
    recipe={'apiVersion':'neon-single-target-agent-source/v1','parentArchiveSHA256':args.base_sha256,'parentHelm':parent,
            'branchControlSource':lock['controlPlaneCommit'],'sdk':sdk,'source':rev,'reference':pin,'buildSHA256':sha(d/'result.json'),'harborSHA256':sha(args.harbor/'result.json')}
    if args.prepare:
        (HERE.parent/RECIPE).write_bytes(encode(recipe));return
    require(document(root/RECIPE)[0]==recipe,'source recipe differs')
    directory=root/'docs/standard/evidence'/('agent-single-target-'+rev[:12]);directory.mkdir()
    for name,data in {'harbor.json':hraw,'build.json':braw,'manifest.json':mraw,'config.json':craw}.items():(directory/name).write_bytes(data)
    sums={f.name:sha(f) for f in directory.iterdir()}
    desc={**recipe,'helmCommit':source,'priorControlManifestSHA256':l['manifestSHA256'],'parentSourceLockSHA256':hashlib.sha256(rawlock).hexdigest(),
          'sourceParent':report['source_parent'],'tree':report['tree'],'policyBlobs':report['policy_blobs'],'asset':new,'evidenceSHA256':sums}
    (directory/'release.json').write_bytes(encode(desc));l['manifestSHA256']=sha(directory/'release.json')
    l['evidenceSHA256'].update({str(directory.relative_to(root))+'/'+f:v for f,v in sums.items()})
    l['assets'][role]=new;l['currentOwnerAgentCommit']=rev;lock.update(helmCommit=source,qualifiedOwnerAgent=desc);lockfile.write_bytes(encode(lock))
    inventory=root/'SHA256SUMS';files=sorted(f for f in root.rglob('*') if f.is_file() and f!=inventory)
    inventory.write_text(''.join(sha(f)+'  '+f.relative_to(root).as_posix()+'\n' for f in files));base.verified_files(root)
    def norm(i):
        i.uid=i.gid=i.mtime=0;i.uname=i.gname='';return i
    archive=args.out/'neon-standard.tgz'
    with archive.open('xb') as f,gzip.GzipFile(filename='',mode='wb',fileobj=f,mtime=0) as z,tarfile.open(fileobj=z,mode='w') as t:t.add(root,arcname='neon-standard',filter=norm)
    reopened=base.unpack(archive,args.out/'verify');require(sha(reopened/'standard-source-lock.json')==sha(lockfile),'reopened archive differs')
    result={'status':'VERIFIED_STANDARD_SINGLE_TARGET_AGENT','archive':str(archive),'sha256':sha(archive),'base':args.base_sha256,'helm':source,
            'sourceLockSHA256':sha(lockfile),'inventorySHA256':sha(inventory),'members':len(files)+1,'agent':new,'sdk':sdk,'control':lock['controlPlaneCommit'],
            'qualifiedCatalogSHA256':l['siteCatalogSHA256'],'retainedController':l['assets']['dsga403-controller']}
    (args.out/'result.json').write_bytes(encode(result));print(json.dumps(result))
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for f in ('base','build','harbor','sdk','out'):p.add_argument('--'+f,required=True,type=Path)
    p.add_argument('--base-sha256',required=True);p.add_argument('--prepare',action='store_true');pack(p.parse_args())
