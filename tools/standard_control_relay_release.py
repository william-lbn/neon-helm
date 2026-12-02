"""Bind branch relay and control images to the same published control-plane source."""
from hashlib import sha256
import json

from standard_release_profile import digest, pinned, published_reference, require


IMAGES = {'api': ('apiWorker', 'dsga403-control-api'), 'web': ('web','dsga403-control-web'),
          'auth': ('managedAuth','dsga403-managed-auth'), 'gateway': ('dataGateway','dsga403-data-gateway')}
ELF = {'control-api':'api','control-worker':'api','control-function-edge':'api','functions-trust':'api',
       'control-data-gateway':'gateway'}


def relay_images(git, cp, source, proofs, originals, registry):
    build, harbor, sdk = [proofs[r] for r in ('control_build','control_harbor','control_sdk')]
    built = build['source']
    head = git(cp,'rev-parse','HEAD').decode().strip()
    tree = git(cp,'rev-parse','HEAD^{tree}').decode().strip()
    require(build['status']=='BUILT_VERIFIED' and harbor['status']=='PUBLISHED_VERIFIED'
            and source['controlPlaneCommit']==built['commit']==build['commit']==harbor['commit']==head
            and built['tree']==harbor['tree']==tree and built['control_chart_tree']==harbor['chart_tree']==source['auditedControlChartTree']
            and all(built[key]==git(cp,'rev-parse','HEAD:'+path).decode().strip()
                    for key,path in (('api_tree','api'),('web_tree','web'),('auth_tree','services/auth')))
            and set(build['images'])==set(harbor['images'])==set(IMAGES)
            and harbor['build_sha256']==sha256(originals['control_build']).hexdigest(),
            'Control or branch relay build is detached from its verified source and Harbor readback')
    require(sdk['status']=='VERIFIED_CONTROL_SDK_AND_ELF' and sdk['commit']==head and sdk['tree']==tree
            and sdk['buildSHA256']==harbor['build_sha256'] and set(sdk['programs'])==set(ELF),
            'Missing effective dependency evidence for the actual packaged binaries')
    for name, role in ELF.items():
        proof = sdk['programs'][name]
        require(pinned(proof['elfSHA256']) and proof['elfSHA256']==build['images'][role]['verified_files']['/opt/neon-control/'+name]
                and proof['grantClientImported'] is False and type(proof['moduleLinked']) is bool,
                'Package executable differs from the qualified SDK audit')
    require(sdk['programs']['control-api']['moduleLinked'] and sdk['programs']['control-worker']['moduleLinked'],
            'API and Worker do not contain the declared Guest SDK module')
    dep=sdk['qualified_dependency']
    require(dep['git_commit']==proofs['materialBinding']['as_commit'] and dep['version'].endswith('-'+dep['git_commit'][:12])
            and dep['sum'].startswith('h1:') and dep['module']=='github.com/neondatabase/autoscaling',
            'Native module and runtime material sources disagree')
    public={}
    for role,(key,repo) in IMAGES.items():
        manifest=proofs[role+'_manifest']; raw=originals[role+'_manifest']
        baked=build['images'][role]; receipt=harbor['images'][role]
        manifest_digest='sha256:'+sha256(raw).hexdigest()
        require(manifest['schemaVersion']==2 and manifest['mediaType'] in (
            'application/vnd.oci.image.manifest.v1+json','application/vnd.docker.distribution.manifest.v2+json')
            and manifest['layers'] and baked['repo']=='neon/'+repo and receipt['source_commit']==head
            and receipt['staging_and_harbor_identical'] is True and receipt['digest']==manifest_digest
            and receipt['config']==manifest['config']['digest']==baked['config_id']
            and receipt['reference']==f'{registry}/neon/{repo}@{manifest_digest}', 'Published control image or manifest differs')
        descriptors=[manifest['config'],*manifest['layers']]
        require(all(digest(d['digest']) and type(d['size']) is int and d['size']>0 for d in descriptors)
                and receipt['blobs_verified']==len({d['digest'] for d in descriptors}),'Incomplete Harbor blob proof')
        public[key]=published_reference(receipt['reference'],registry,repo)
    external=proofs['postgrest'];manifest=proofs['postgrest_manifest']
    service=json.loads(git(cp,'show','HEAD:containers/services.lock.json'))['postgrest']
    md='sha256:'+sha256(originals['postgrest_manifest']).hexdigest()
    descriptors=[manifest['config'],*manifest['layers']]
    require(external['status']=='PUBLISHED_VERIFIED' and external['source_commit']==head
            and external['source']==service and external['runtime_version']=='PostgREST '+service['version']
            and pinned(service['linux_amd64_sha256']) and pinned(external['elf_sha256']) and pinned(external['license_sha256'])
            and external['uid']=='65532:65532' and external['digest']==md and external['config']==manifest['config']['digest']
            and manifest['schemaVersion']==2 and manifest['layers'] and all(digest(d['digest']) and d['size']>0 for d in descriptors)
            and external['blob_count']==len({d['digest'] for d in descriptors}) and external['reference']==f'{registry}/neon/dsga403-postgrest@{md}',
            'Published PostgREST runtime differs from the original checked service source or registry')
    public['postgrest']=published_reference(external['reference'],registry,'dsga403-postgrest')
    return public, {k:dep[k] for k in ('module','version','sum','git_commit')}
