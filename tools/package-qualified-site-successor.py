"""Seal a qualified Control and B8 site release over the current standard archive."""

import argparse
import gzip
import json
from hashlib import file_digest, sha256
import importlib.util
from pathlib import Path
import re
import tarfile

from standard_contract import control_chart_sources, verify_packaged_control_charts, standard_archive_members, verify_standard_archive

from standard_release_profile import document, encode, published_reference, require


HERE = Path(__file__).resolve().parent
CONTROL_CHART = 'charts/neon-control-plane'
VALUES = 'profiles/standard-site/values/control.json'
GATEWAY_VALUES = 'profiles/standard-site/values/gateway.json'
AUTOSCALER_VALUES = 'profiles/standard-site/values/autoscaler.json'
PROVENANCE = 'profiles/standard-site/image-provenance.json'
RECIPE = 'docs/standard/releases/qualified-site-control.json'
MIGRATIONS = 'api/internal/control/migrations'
AUTH_ROLES = {
    'auth': ('managedAuth', 'dsga403-managed-auth', 'managedAuth', 'runtimeImage'),
    'gateway': ('dataGateway', 'dsga403-data-gateway', 'dataAPI', 'gatewayImage'),
}


def digest(path):
    with path.open('rb') as source:
        return file_digest(source, 'sha256').hexdigest()


def load_packaging():
    spec = importlib.util.spec_from_file_location('site_base_packaging', HERE / 'package-control-successor.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify_branch_roles(evidence, runtime, control, cp_source, base):
    built = evidence.read('branch/build.json', runtime / 'build/result.json')
    harbor = evidence.read('branch/harbor.json', runtime / 'harbor/result.json')
    source = harbor['commit']
    require(built['status'] == 'BUILT_VERIFIED' and harbor['status'] == 'PUBLISHED_VERIFIED' and not harbor['cluster_deployed']
            and source == built['commit'] and built['tree'] == harbor['tree'] == base.text(control, 'rev-parse', source + '^{tree}')
            and base.text(control, 'merge-base', source, cp_source) == source
            and harbor['buildSHA256'] == evidence.sums['branch/build.json']
            and set(built['images']) == set(harbor['images']) == set(AUTH_ROLES)
            and built['roleSource'] == harbor['roleSource'], 'Branch runtime receipt or source differs')
    pins = {}
    for role, (_, repo, _, _) in AUTH_ROLES.items():
        publication = harbor['images'][role]
        manifest = evidence.read(f'branch/{role}-manifest.json', runtime / f'harbor/{role}-manifest.json')
        descriptor = {item['digest']: item['size'] for item in (manifest['config'], *manifest['layers'])}
        require(manifest['schemaVersion'] == 2 and manifest['layers']
                and publication['manifestDigest'] == 'sha256:' + evidence.sums[f'branch/{role}-manifest.json']
                and publication['reference'].endswith('@' + publication['manifestDigest'])
                and publication['ociConfig'] == manifest['config']['digest'] == built['images'][role]['config_id']
                and publication['user'] == built['images'][role]['user'] == '65532:65532'
                and publication['stagingAndHarborManifestsIdentical'] and descriptor == publication['descriptorsContentVerified'],
                f'{role} manifest or content verification differs')
        for path, expected in harbor['roleSource'][role].items():
            require(all(base.text(control, 'rev-parse', rev + ':' + path) == expected for rev in (source, cp_source)),
                    f'Packaged {role} source changed at {path}')
        ref = publication['reference']
        pins[role] = published_reference(ref, ref.split('/', 1)[0], repo)
    return pins, source


UNCHANGED_PROOF = 'metadata/unchanged-migrations.json'
# Go migration_registry.go permits only these two historical 058 files with
# their forward join. Preserve all three bytes from the r30 source lock.
HISTORICAL_058 = {
    '058_catalog_current_observations.sql': 'ef77ef8aa674bba9f5a75750d944ba3bb297d988b8aa9a689c1ad99dccdaf282',
    '058_dsga_creation_identity.sql': '509d80f75f97a333bdc6a901489e2a5502f6468052107fdc53a583bad132b2f6',
    '900000059_dsga_creation_and_catalog_058_join.sql': 'e2519b5961524f42f44a0999048588ecb10e4a02e9d70831ae0b10c354bfd549',
}


def migration_object_id(kind, data):
    # SHA-1 here reproduces the Git object name. The release records SHA-256.
    from hashlib import sha1
    header = f'{kind} {len(data)}\0'.encode('ascii')
    return sha1(header + data, usedforsecurity=False).hexdigest()


def migration_registry(hashes):
    versions = {}
    for name in hashes:
        version = int(name.split('_', 1)[0])
        require(0 < version <= 2147483647, 'Invalid Control migration version')
        versions.setdefault(version, []).append(name)
    for version, names in versions.items():
        if len(names) > 1:
            require(version == 58 and len(names) == 2
                    and all(hashes.get(n) == h for n, h in HISTORICAL_058.items()),
                    'Unreviewed duplicate Control migration version')
    return sorted(versions)


def seal_unchanged_migrations(git, control, original, commit, evidence):
    """An empty diff alone cannot authorize a release with no forward DDL."""
    sides = []
    for ref in (original, commit):
        require(re.fullmatch(r'[0-9a-f]{40}', ref) and int(ref, 16)
                and git.text(control, 'rev-parse', '--verify', ref + '^{commit}') == ref,
                'Expected pinned Control commits')
        spec = ref + ':' + MIGRATIONS
        tree = git.text(control, 'rev-parse', '--verify', spec)
        require(re.fullmatch(r'[0-9a-f]{40}', tree) and int(tree, 16)
                and git.text(control, 'cat-file', '-t', tree) == 'tree',
                'Missing Control migration tree')
        sides.append((tree, git.git(control, 'ls-tree', '-z', spec)))
    require(sides[0] == sides[1], 'Control migration trees differ despite empty diff')
    tree, records = sides[0]
    require(records and records.endswith(b'\0'), 'Missing Control migration SQL inventory')

    # Both sides gave the same immutable tree and byte-identical listing. Read
    # each SQL blob once by object ID and reconstruct the complete tree ID.
    files, hashes, raw_tree = [], {}, bytearray()
    previous = ''
    for record in records[:-1].split(b'\0'):
        entry = re.fullmatch(rb'100644 blob ([0-9a-f]{40})\t(([0-9]+)_[a-z0-9_]+\.sql)', record)
        require(entry, 'Unexpected Control migration entry')
        blob, name = entry[1].decode('ascii'), entry[2].decode('ascii')
        require(name > previous, 'Repeated or unordered Control migration path')
        previous = name
        data = git.git(control, 'cat-file', 'blob', blob)
        require(data.strip() and migration_object_id('blob', data) == blob,
                'Missing or changed Control migration blob')
        raw_tree.extend(b'100644 ' + entry[2] + b'\0' + bytes.fromhex(blob))
        hashes[name] = sha256(data).hexdigest()
        files.append({'path': MIGRATIONS + '/' + name, 'version': int(entry[3]),
                      'blob': blob, 'sha256': hashes[name]})
    require(migration_object_id('tree', bytes(raw_tree)) == tree, 'Control migration tree readback differs')
    body = encode({'apiVersion': 'neon-standard-unchanged-migrations/v1',
                   'parentCommit': original, 'controlPlaneCommit': commit,
                   'path': MIGRATIONS, 'parentTree': sides[0][0], 'controlTree': sides[1][0],
                   'versions': migration_registry(hashes), 'files': files})
    target = evidence.directory / UNCHANGED_PROOF
    require(UNCHANGED_PROOF not in evidence.sums and not target.parent.is_symlink(),
            'Unexpected Control migration evidence destination')
    target.parent.mkdir(exist_ok=True)
    with target.open('xb') as stream:
        stream.write(body)
    require(target.read_bytes() == body, 'Control migration evidence readback differs')
    evidence.sums[UNCHANGED_PROOF] = sha256(body).hexdigest()


def verify_migration_seal(root, recipe, descriptor):
    """Recheck the prepared proof after docs export and once more inside the final package."""
    commit = descriptor['controlPlaneCommit']
    prefix = Path('docs/standard/evidence') / ('site-control-' + commit[:12])
    lock, _ = document(root / 'standard-source-lock.json')
    release = lock['dualFlavorRelease']
    require(lock['controlPlaneCommit'] == commit and encode(lock['controlRelease']) == encode(descriptor)
            and document(root / RECIPE)[1] == recipe
            and document(root / prefix / 'release.json', release['manifestSHA256'])[1] == encode(descriptor),
            'Control migration recipe, release or source lock changed')
    files = descriptor['migrationFiles']
    require([item['version'] for item in files] == descriptor['forwardMigrations'],
            'Control migration version binding differs')
    if files:
        expected = {'metadata/' + Path(item['path']).name: item['sha256'] for item in files}
        require(len(expected) == len(files) and 'unchangedMigrationsSHA256' not in descriptor,
                'Ambiguous forward migration evidence')
    else:
        expected = {UNCHANGED_PROOF: descriptor['unchangedMigrationsSHA256']}
    recorded = {k: v for k, v in descriptor['evidenceSHA256'].items() if k.startswith('metadata/')}
    require(recorded == expected, 'Control migration evidence index differs')
    for key, checksum in expected.items():
        path = root / prefix / key
        require(release['evidenceSHA256'].get((prefix / key).as_posix()) == checksum
                and path.is_file() and not path.is_symlink() and digest(path) == checksum,
                'Control migration evidence bytes differ')


def migration_delta(git, control, original, commit, evidence):
    delta = git.text(control, 'diff', '--name-status', original, commit, '--', MIGRATIONS)
    if not delta:
        seal_unchanged_migrations(git, control, original, commit, evidence)
        return []
    files = []
    for item in delta.splitlines():
        status, path = item.split('\t', 1)
        name = Path(path).name
        match = re.fullmatch(r'([0-9]+)_[a-z0-9_]+\.sql', name)
        require(status == 'A' and match and path == MIGRATIONS + '/' + name, 'Only added Control migrations can be sealed')
        data = git.git(control, 'show', commit + ':' + path)
        require(data, f'Empty Control migration {name}')
        target = 'metadata/' + name
        (evidence.directory / target).parent.mkdir(exist_ok=True)
        (evidence.directory / target).write_bytes(data)
        hashed = sha256(data).hexdigest()
        evidence.sums[target] = hashed
        files.append({'version': int(match[1]), 'path': path, 'sha256': hashed})
    require(files and [row['version'] for row in files] == sorted({row['version'] for row in files}), 'Missing or repeated Control migration versions')
    return files


# Only the approved archive and its exact independent publication receipt may
# supply this historical layer. A future release needs its own audited input.
SCHEDULER = 'dsga403-scheduler'
SCHEDULER_BASE = '15e5fbfef6bb4d5bf74b582f7866c21bd0a28fad38d043ab7dcc16d3a21da743'
SCHEDULER_LOCK = '305064c901b1fc0767f76b3590b6cb60368fc001c59eb2c59b35807f6d052e4d'
SCHEDULER_SUMS = '5ee446bec7f2e6252f87a59a973bbe8a83d6fb9843cbc36649c0558616dbf1bc'
SCHEDULER_OLD_HELM = '06e79f5a8ab47c6fdece6f7c6ea0b5b69e8f63db'
SCHEDULER_OLD_CONTROL = 'a60f59e68d04bc944ef2a4016d338f74ffe40c66'
SCHEDULER_SOURCE = {'helmCommit': '40b2ce568e6a8c4ea92aeec53a8bc4c9e2aee26c',
 'helmParent': 'd9366a001d2a47d1ec4a64f0d89786df62f1022c',
 'helmTree': '104e546cafec977772f69e38b73035c2019a9e61',
 'imageProof': 'docs/standard/evidence/scheduler-pod-protection-40b2ce56/scheduler.harbor.json',
 'imageProofSHA256': '0d8fae5b74f1378ee5dcd7c08a9aae5edcdbbc8f4c499fab733c38f0019e394b',
 'scheduler': {'baseManifest': 'sha256:bbc836f24ea25e312d55c3c128972eebae3a3d7be615475cf0e280aa0382fd5d',
               'baseSourceCommit': '3ba7f6ea7ec6d114330c8804a31cccebac115a9a',
               'config': 'sha256:dcc08bfb0bec05f9007fc9d5334e32826f900de78858a36cabd4846738341a7b',
               'elfSHA256': '80e20ea5df349ac7a90b5db64f720210686f92d9810bcb18af06f5830939ab50',
               'reference': 'registry.invalid/neon/dsga403-scheduler@sha256:723b5f2c8f22b9bd21d80f60d6e7c439d9d7909fbc7f4348cff6b4753bf7321d',
               'sourceCommit': '33fb101b515387c49ea512c91af8d9231b851081',
               'sourceParent': '084116d6e0c61d75b7a357027dc60ee235fde68d',
               'sourceTree': 'c98095ae174b3a5797b9cf8d28b72b47cf4db37d'}}
SCHEDULER_PRIOR = {'baseManifest': 'sha256:1ed1b8175e1f585c81b44caaba4862d8e4a64096dff0f6b826fcf5d05c089e8c',
 'baseSourceCommit': '43f9ec1185bc1ff85673082c57ef4ec2ad703aa1',
 'config': 'sha256:44c9246748defca7d550e17fed825ab5446d6ec32933c6b98f84c5cc182dad66',
 'elfSHA256': 'cf0aa5d4c1096b2a61f141f79e1b525e886decb5f82ffd743f1679db0177433f',
 'reference': 'registry.invalid/neon/dsga403-scheduler@sha256:bbc836f24ea25e312d55c3c128972eebae3a3d7be615475cf0e280aa0382fd5d',
 'sourceCommit': '3ba7f6ea7ec6d114330c8804a31cccebac115a9a',
 'sourceParent': 'db7fa6465579e97e989b40081eb70013eeb3bcad',
 'sourceTree': '9eda50ac2bc44023c5fde4ab7516b21283a5d055'}
SCHEDULER_LEGACY = {'baseManifest': 'sha256:4eddae804dc5227a37d552318f4d9129fcdd6bffedf495dfb390de564c475e91',
 'config': 'sha256:4d25db907ba03a45927d7c63e5c00618103ac51128637eefdd00c21a8238612c',
 'elfSHA256': '6ab4a2899d9ed2dd2593fddf8abce1dd5151031e2858875fd1f7c4a67bbbc6e8',
 'reference': 'registry.invalid/neon/dsga403-scheduler@sha256:3b468e6939442c278de1c946d60e56557877058792ce329ca1765e4c36ea02da',
 'sourceCommit': '1e7c7b06049ad6d7ae05c8e8d956b727676212d6',
 'sourceParent': '38c0139d0f5cc8e1822a81095e6e3de12c4120b8'}
SCHEDULER_DOMAINS = ('kube-system', 'neonvm-system')


def scheduler_update(lock, autoscaler, provenance, image):
    """Bind an independently verified protection layer to the actual parent, never to its stale asset."""
    from copy import deepcopy
    prior = lock['sharedPlatformRelease']['images']['scheduler']
    release = lock['dualFlavorRelease']
    require('schedulerPodProtectionRelease' not in lock
            and lock['helmCommit'] == SCHEDULER_OLD_HELM and lock['controlPlaneCommit'] == SCHEDULER_OLD_CONTROL
            and prior == SCHEDULER_PRIOR == provenance['images'][SCHEDULER]
            and prior['reference'] == autoscaler['images']['scheduler']
            and release['assets'][SCHEDULER] == SCHEDULER_LEGACY
            and autoscaler['dsga']['scheduler']['podProtectionNamespaces']
            == ['kube-system', 'neon-control-runtime', 'neonvm-system'], 'Unexpected Scheduler base')
    asset = SCHEDULER_SOURCE['scheduler']
    ref = published_reference(image['image'], image['image'].split('/', 1)[0], SCHEDULER)
    require(image['role'] == 'scheduler' and image['status'] == 'PUBLISHED_AND_INDEPENDENT_BLOB_READBACK'
            and image['source'] == asset['sourceCommit'] and image['tree'] == asset['sourceTree']
            and image['base'] == asset['baseManifest'] == prior['reference'].rsplit('@', 1)[1]
            and prior['sourceCommit'] == asset['baseSourceCommit'] and image['config'] == asset['config']
            and image['elfSHA256'] == 'sha256:' + asset['elfSHA256']
            and asset['reference'] == ref == 'registry.invalid/neon/' + SCHEDULER + '@' + image['manifest']
            and type(image['clusterWrites']) is int and image['clusterWrites'] == 0
            and type(image['verifiedDescriptors']) is int and image['verifiedDescriptors'] == 22
            and type(image['verifiedBytes']) is int and image['verifiedBytes'] == 614378759,
            'Scheduler image, source tree, parent or readback differs')

    # The owner, API and gateway are merged later. Only hash *final* profile bytes.
    updated, values, images = deepcopy(lock), deepcopy(autoscaler), deepcopy(provenance)
    updated['schedulerPodProtectionRelease'] = dict(deepcopy(SCHEDULER_SOURCE),
                                                    parentArchiveSHA256=SCHEDULER_BASE,
                                                    packagedHelmBase=lock['helmCommit'])
    updated['dualFlavorRelease']['assets'][SCHEDULER] = deepcopy(asset)
    values['images']['scheduler'] = ref
    values['dsga']['scheduler']['podProtectionNamespaces'] = list(SCHEDULER_DOMAINS)
    images['images'][SCHEDULER] = deepcopy(asset)
    return updated, values, images


def install_scheduler_evidence(args, base, root, lock, autoscaler, provenance):
    """Preserve the source archive and stage only the reviewed proof under the new private output."""
    require(digest(root / 'standard-source-lock.json') == SCHEDULER_LOCK
            and digest(root / 'SHA256SUMS') == SCHEDULER_SUMS, 'Scheduler parent lock or inventory differs')
    source = SCHEDULER_SOURCE['helmCommit']
    require(base.text(HERE.parent, 'merge-base', 'HEAD', source) == source
            and base.text(HERE.parent, 'rev-parse', source + '^{tree}') == SCHEDULER_SOURCE['helmTree']
            and base.text(HERE.parent, 'show', '-s', '--format=%P', source) == SCHEDULER_SOURCE['helmParent'],
            'Scheduler protection sources absent from the maintained Helm history')
    receipt, raw = document(args.foundations / 'scheduler.harbor.json', SCHEDULER_SOURCE['imageProofSHA256'])
    updated, values, images = scheduler_update(lock, autoscaler, provenance, receipt)
    target = root / SCHEDULER_SOURCE['imageProof']
    require(target.resolve() == root.resolve() / SCHEDULER_SOURCE['imageProof'] and not target.exists(),
            'Scheduler proof must be a new file in the package')
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open('xb') as stream:
        stream.write(raw)
    require(document(target, SCHEDULER_SOURCE['imageProofSHA256'])[1] == raw, 'Scheduler proof readback differs')
    # Keep the existing release reference held by pack() live.
    lock['schedulerPodProtectionRelease'] = updated['schedulerPodProtectionRelease']
    lock['dualFlavorRelease']['assets'][SCHEDULER] = updated['dualFlavorRelease']['assets'][SCHEDULER]
    return values, images


# The retained Scheduler is an OCI parent, not proof of the current Go build.
# Even with unchanged plugins the Linux build imports modified host packages.
SCHEDULER_TREE = '9ca69368b9d491c29622a33e81aa026c1c1b850c'
CURRENT_PROOF = 'foundations/scheduler-current.harbor.json'


def current_scheduler(image, registry, commit, tree, parents, original, *, build=None):
    """Accept only a fresh publication for the exact integrated autoscaling source."""
    def valid_digest(value):
        return isinstance(value, str) and re.fullmatch(r'sha256:[0-9a-f]{64}', value) and int(value[7:], 16)

    def object_id(value):
        return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{40}', value) and int(value, 16)

    prior = original['scheduler']
    parent_digest = prior['reference'].rsplit('@', 1)[1]
    require(original == dict(SCHEDULER_SOURCE, parentArchiveSHA256=SCHEDULER_BASE,
                             packagedHelmBase=SCHEDULER_OLD_HELM), 'Scheduler carrier changed')
    if tree == SCHEDULER_TREE:
        require(build is None and commit not in {c for c, _, _ in AUTOSCALING_LINE[1:]},
                'Mixed Scheduler baseline and successor')
    else:
        verify_agent_increment((commit, tree, parents), build)
        require(image['elfSHA256'] == 'sha256:' + build['linuxSchedulerELFSHA256']
                and image['elfSHA256'] != 'sha256:' + prior['elfSHA256'], 'Scheduler Linux binary differs')
    require(tree == image['tree'] and object_id(commit) and commit == image['source']
            and commit != prior['sourceCommit'] and parents and all(object_id(x) for x in parents)
            and len(set(parents)) == len(parents) and commit not in parents, 'Scheduler source differs')
    require(image['role'] == 'scheduler' and image['status'] == 'PUBLISHED_AND_INDEPENDENT_BLOB_READBACK'
            and image['base'] == parent_digest and image['targetELF'] == 'usr/bin/kube-scheduler'
            and all(valid_digest(image[k]) for k in ('elfSHA256', 'config', 'manifest'))
            and image['manifest'] not in (parent_digest, prior['baseManifest'])
            and type(image['clusterWrites']) is int and image['clusterWrites'] == 0
            and all(type(image[k]) is int and image[k] > 0 for k in ('verifiedDescriptors', 'verifiedBytes')),
            'Scheduler publication or independent object verification differs')
    reference = published_reference(image['image'], registry, SCHEDULER)
    require(reference == 'registry.invalid/neon/' + SCHEDULER + '@' + image['manifest'],
            'Scheduler manifest differs from published image')
    return dict(reference=reference, sourceCommit=commit, sourceParent=parents[0], sourceParents=parents,
                sourceTree=tree, baseSourceCommit=prior['sourceCommit'], baseManifest=parent_digest,
                elfSHA256=image['elfSHA256'][7:], config=image['config'])


def scheduler_source(base, directory):
    require(directory is not None, 'Missing integrated autoscaling source')
    repo = directory.resolve(strict=True)
    require(base.text(repo, 'rev-parse', '--show-toplevel') == str(repo)
            and not base.text(repo, 'status', '--porcelain', '--untracked-files=no'),
            'Expected a clean integrated autoscaling repository')
    commit = base.text(repo, 'rev-parse', 'HEAD')
    tree = base.text(repo, 'rev-parse', commit + '^{tree}')
    parents = base.text(repo, 'show', '-s', '--format=%P', commit).split()
    for ancestor in ('dc681346bad32d50cfffb606d93b990dadb7dd53', 'c83be6c068f9886d12ef1ae5c6f67c6c178089b1', '33fb101b515387c49ea512c91af8d9231b851081'):
        require(base.text(repo, 'merge-base', commit, ancestor) == ancestor, 'Missing autoscaling input history')
    if tree == SCHEDULER_TREE:
        require(parents == AGENT_REFS['autoscaling']['orderedParents']
                and commit not in {c for c, _, _ in AUTOSCALING_LINE[1:]}, 'Mixed autoscaling baseline')
    else:
        require(current_autoscaling(commit, tree, parents), 'Unreviewed autoscaling revision')
        verify_autoscaling_line(base, repo)
    return commit, tree, parents


def bind_current_scheduler(args, base, lock, evidence, autoscaler, provenance, registry):
    original = lock['schedulerPodProtectionRelease']
    publication = evidence.read(CURRENT_PROOF, args.foundations / 'scheduler-current.harbor.json')
    identity = scheduler_source(base, args.autoscaling)
    build = None
    if identity[1] != SCHEDULER_TREE:
        build, _ = document(evidence.directory / AGENT_PROOFS['buildSHA256'], args.agent_build_sha256)
    asset = current_scheduler(publication, registry, *identity, original, build=build)
    release = lock['dualFlavorRelease']
    release['assets'][SCHEDULER] = provenance['images'][SCHEDULER] = asset
    autoscaler['images']['scheduler'] = asset['reference']
    path = (evidence.directory / CURRENT_PROOF).relative_to(args.root).as_posix()
    lock['schedulerPodProtectionRelease'] = dict(original, carrierRelease=original, scheduler=asset,
                                                  imageProof=path, imageProofSHA256=evidence.sums[CURRENT_PROOF])
    return identity


def verify_scheduler_seal(root, expected, descriptor):
    """Bind both original receipt bytes and the new standalone image to the final inventory."""
    lock, _ = document(root / 'standard-source-lock.json')
    release = lock['dualFlavorRelease']
    protected = lock['schedulerPodProtectionRelease']
    asset = release['assets'][SCHEDULER]
    prefix = 'docs/standard/evidence/site-control-' + descriptor['controlPlaneCommit'][:12] + '/'
    proof = prefix + CURRENT_PROOF
    require(protected == expected == descriptor['schedulerPodProtectionRelease']
            and protected['scheduler'] == asset and lock['sharedPlatformRelease']['images']['scheduler'] == SCHEDULER_PRIOR
            and protected['imageProof'] == proof and protected['imageProofSHA256'] == descriptor['evidenceSHA256'][CURRENT_PROOF]
            == release['evidenceSHA256'][proof], 'Scheduler release or evidence index differs')
    document(root / SCHEDULER_SOURCE['imageProof'], SCHEDULER_SOURCE['imageProofSHA256'])
    image, _ = document(root / proof, protected['imageProofSHA256'])
    build = None
    if asset['sourceTree'] != SCHEDULER_TREE:
        build, _ = document(root / (prefix + AGENT_PROOFS['buildSHA256']), descriptor['ownerAgent']['buildSHA256'])
    require(current_scheduler(image, image['image'].split('/', 1)[0], asset['sourceCommit'], asset['sourceTree'],
                              asset['sourceParents'], protected['carrierRelease'], build=build) == asset,
            'Scheduler runtime asset differs')
    values, _ = document(root / AUTOSCALER_VALUES, release['profileSHA256'][AUTOSCALER_VALUES])
    images, _ = document(root / PROVENANCE, release['profileSHA256'][PROVENANCE])
    require(values['images']['scheduler'] == asset['reference'] and images['images'][SCHEDULER] == asset
            and values['dsga']['scheduler']['podProtectionNamespaces'] == list(SCHEDULER_DOMAINS),
            'Generated Scheduler profiles differ')


GATEWAY_ROLE = 'neon-compute-management-gateway'
GATEWAY_CHART = 'charts/compute-management-gateway'
GATEWAY_ELF = 'opt/neon-control/compute-gateway'
GATEWAY_HARBOR = 'foundations/gateway-harbor.json'
GATEWAY_FIELD = 'foundations/gateway-field.json'


def gateway_asset(base, control, lock, gateway, autoscaler, provenance, publication, site, harbor_sha, registry, version,
                  namespace, cluster_uid, expected_release):
    """原包资产、新来源和实际运行的镜像分别核对。OCI 基线与 Git 父提交不可互换。"""
    from standard_release_profile import digest as oci_digest, pinned
    previous = lock['managementGateway']
    old = previous['asset']
    release = lock['dualFlavorRelease']
    ca = gateway['dsga']['pki']['agentCASecret']
    require(previous == lock['controlRelease']['managementGateway'] and previous['chart'] == GATEWAY_CHART
            and previous['listeners'] == [8443, 8444] and previous['clientCASecret'] == ca
            and old == release['assets'][GATEWAY_ROLE] == provenance['images'][GATEWAY_ROLE]
            and old['reference'] == gateway['image']['reference']
            and gateway['dsga']['enabled'] is True and gateway['dsga']['pki']['enabled'] is True
            and ca and ca == autoscaler['dsga']['agent']['managementCASecret'], 'Gateway parent or private trust differs')
    old_digest = old['reference'].rsplit('@', 1)[-1]
    require(oci_digest(old_digest) and old['reference'] == 'registry.invalid/neon/' + GATEWAY_ROLE + '@' + old_digest
            and pinned(old['elfSHA256']) and oci_digest(old['config']) and oci_digest(old['baseManifest']),
            'Invalid original gateway reference')
    p = publication
    selected = published_reference(p['image'], registry, GATEWAY_ROLE)
    digest_now = selected.rsplit('@', 1)[1]
    require(p['status'] == 'PUBLISHED_VERIFIED' and pinned(p['build_receipt_sha256'])
            and oci_digest(p['config']) and oci_digest(p['base_manifest']) and pinned(harbor_sha)
            and type(p['verified_descriptors']) is int and p['verified_descriptors'] > 0
            and set(p['elf']) == {GATEWAY_ELF} and pinned(p['elf'][GATEWAY_ELF]), 'Gateway publication differs')
    # 站点证明采用原 228 rollout/v1 契约，单独的控制面升级或站点摘要不能代替镜像 ID。
    require(site['schema'] == 'neon-management-gateway-rollout/v1' and site['status'] == 'verified'
            and isinstance(namespace, str) and len(namespace) <= 63
            and re.fullmatch(r'[a-z0-9](?:[-a-z0-9]*[a-z0-9])?', namespace)
            and isinstance(expected_release, str) and len(expected_release) <= 53
            and re.fullmatch(r'[a-z]([-a-z0-9]*[a-z0-9])?', expected_release)
            and site['namespace'] == namespace and site['release'] == expected_release
            and isinstance(cluster_uid, str) and cluster_uid.strip() and cluster_uid == cluster_uid.strip()
            and site['clusterUID'] == cluster_uid
            and site['chartName'] == GATEWAY_CHART.split('/')[1] and site['chartVersion'] == version
            and site['image'] == site['runtimeImageID'] == p['image'] and site['harborReceiptSHA256'] == harbor_sha
            and type(site['from']) is int and type(site['to']) is int and 0 < site['from'] < site['to']
            and all(site[k] and isinstance(site[k], str) for k in ('clusterUID', 'deploymentUID', 'podUID'))
            and pinned(site['chartSHA256']) and pinned(site['targetManifestSHA256']), 'Gateway rollout differs')
    original, current = old['sourceCommit'], p['source_commit']
    head, prior = base.text(control, 'rev-parse', 'HEAD'), lock['controlPlaneCommit']
    require(all(pinned(v, 40) for v in (original, current, prior, head, old['sourceTree'], p['source_tree']))
            and base.text(control, 'rev-parse', original + '^{tree}') == old['sourceTree']
            and base.text(control, 'rev-parse', current + '^{tree}') == p['source_tree']
            and base.text(control, 'show', '-s', '--format=%P', current).split() == p['source_parents']
            and base.text(control, 'merge-base', prior, original) == original
            and base.text(control, 'merge-base', head, prior) == prior
            and base.text(control, 'merge-base', head, current) == current
            and base.text(control, 'merge-base', current, original) == original, 'Gateway source ancestry differs')
    asset = {'reference': selected, 'sourceCommit': current, 'sourceTree': p['source_tree'],
             'baseManifest': p['base_manifest'], 'config': p['config'],
             'elfSHA256': p['elf'][GATEWAY_ELF], 'chartVersion': version}
    if current == original:
        # 原包可能沿用了更早的独立网关。按已签收控制面基准比较后续构建输入，不伪造重建。
        require(asset == old and any(k.endswith('/gateway-harbor.json') and h == harbor_sha
                for k, h in release['evidenceSHA256'].items()), 'Unverified retained gateway')
        require(not base.text(control, 'diff', '--name-only', '--no-renames', prior, head, '--',
                              'api', 'go.work', 'go.work.sum', 'containers/services.lock.json'),
                'Gateway inputs changed since parent qualification')
    else:
        require(current == head and current != prior and digest_now != old_digest and p['base_manifest'] == old_digest
                and p['original_elf'] == {GATEWAY_ELF: old['elfSHA256']}, 'Gateway successor parent differs')
    return asset


def qualified_gateway(base, control, lock, gateway, autoscaler, provenance, evidence, foundations, registry,
                      *, selection):
    """准备和正式封包都从独立原件复算，两个证据摘要同时写进受审配方。"""
    import yaml
    receipts = evidence.read(GATEWAY_HARBOR, foundations / 'gateway-harbor.json')
    # Helm release identity comes from the reviewed site. Never derive the
    # expected cluster and workload namespace from the receipt being checked.
    from standard_release_profile import pinned
    require(pinned(selection.gateway_field_sha256), 'Missing an independently verified gateway rollout digest')
    site = evidence.read(GATEWAY_FIELD, foundations / 'gateway-field.json', selection.gateway_field_sha256)
    require(set(receipts) == {GATEWAY_ROLE}, 'Expected exactly one gateway publication')
    tree = base.text(HERE.parent, 'rev-parse', 'HEAD:' + GATEWAY_CHART)
    chart = yaml.safe_load(base.git(HERE.parent, 'show', tree + ':Chart.yaml'))
    require(chart['name'] == 'compute-management-gateway' and isinstance(chart['version'], str) and chart['version'],
            'Gateway chart identity differs')
    expected_release = selection.gateway_release
    if expected_release is None:
        # Use the same reviewed source as the chart. Never trust the name from the observed rollout.
        profile = json.loads(base.git(HERE.parent, 'show', 'HEAD:profiles/standard-site/site.json'))
        expected_release = profile['releases']['gateway']['release']
    asset = gateway_asset(base, control, lock, gateway, autoscaler, provenance, receipts[GATEWAY_ROLE], site,
                          evidence.sums[GATEWAY_HARBOR], registry, chart['version'],
                          selection.gateway_namespace, selection.gateway_cluster_uid, expected_release)
    return {'asset': asset, 'chart': GATEWAY_CHART, 'chartTree': tree,
            'clientCASecret': gateway['dsga']['pki']['agentCASecret'], 'listeners': [8443, 8444],
            'harborReceiptSHA256': evidence.sums[GATEWAY_HARBOR], 'fieldReceiptSHA256': evidence.sums[GATEWAY_FIELD]}


def verify_gateway_seal(root, descriptor):
    """导出和解包后分别核对完整证明、两份发行锁、资产及最终配置。"""
    material = descriptor['managementGateway']
    asset = material['asset']
    lock, _ = document(root / 'standard-source-lock.json')
    release = lock['dualFlavorRelease']
    prefix = 'docs/standard/evidence/site-control-' + descriptor['controlPlaneCommit'][:12] + '/'
    for key, field in ((GATEWAY_HARBOR, 'harborReceiptSHA256'), (GATEWAY_FIELD, 'fieldReceiptSHA256')):
        require(descriptor['evidenceSHA256'][key] == release['evidenceSHA256'][prefix + key] == material[field],
                'Gateway proof references differ')
        document(root / (prefix + key), material[field])
    profile, _ = document(root / GATEWAY_VALUES, release['profileSHA256'][GATEWAY_VALUES])
    provenance, _ = document(root / PROVENANCE, release['profileSHA256'][PROVENANCE])
    require(lock['managementGateway'] == lock['controlRelease']['managementGateway'] == material
            and release['assets'][GATEWAY_ROLE] == provenance['images'][GATEWAY_ROLE] == asset
            and profile['image']['reference'] == asset['reference']
            and profile['dsga']['pki']['agentCASecret'] == material['clientCASecret'], 'Packaged gateway differs')


# 仅用于 r30 实际基线。历史三代是 OCI 载体，不能签收本轮源码、测试或新发布。
AGENT_ROLE = 'autoscaler-agent'
AGENT_MANIFEST = '336bf15d86e01cd1bf568a52d87413a0ed83660391fec41d165b99d79cad35d5'
AGENT_SUITE = '9d82e3ec23e3332a8626b3525afc4a325df5fe489ed8ead9ca7498eea747ee2a'
AGENT_REFS = {'autoscaling': {'maintenance': '7d79e78e5e6ad4598d0ec93f8c5ea296f3c3d0dc',
                 'orderedParents': ['dc681346bad32d50cfffb606d93b990dadb7dd53',
                                    'c83be6c068f9886d12ef1ae5c6f67c6c178089b1',
                                    '33fb101b515387c49ea512c91af8d9231b851081'],
                 'tree': '9ca69368b9d491c29622a33e81aa026c1c1b850c'},
 'control-plane': {'maintenance': '73010100d02e3354912fffcafcc9c2f259f42edf',
                   'orderedParents': ['6931df03af7213031cab5e3038710fac43d080a5',
                                      '494209e56eef3e0b2ac23247f4d6a3105453d806'],
                   'tree': '2127746638774b8899985f2862352232ed83ed3e'},
 'neon': {'maintenance': '4968d6e02e6aec3beb355edfd15fa188b0ec591f',
          'orderedParents': ['0a348c030b2b3a711762ef9438f71a803c83433c'],
          'tree': 'ba14086fd840645dc0d74ddefe2d6d47a7973b9d'}}
AGENT_CHAIN = [{'baseManifest': 'sha256:33460da61fba319cc1d4d0077e679abcb60d9d2508370763350dee0cbdde4892',
  'commit': 'bdb48cee57fe69cbfe88808a7cabc6fc97bb90ec',
  'config': 'sha256:4673bba5cd8ad1dbdf4b3bd13ba28f140a6f31df3fbba302e14a79a9b73d0bf8',
  'elfSHA256': 'sha256:958f6fa2ac849ce9201f2bad8589e0e8bef5cb043295208d71b80ba2fd628640',
  'gitParents': ['e639770951aba50f0e9d702c8e44b3eea86dfec8'],
  'manifest': 'sha256:718afb6f4193aaa1576b074aa6c06bc2150501ced668c0940bc9122a37436036',
  'tree': 'f888151b742c27c246f3287a36d5e53cda4a402d'},
 {'baseManifest': 'sha256:718afb6f4193aaa1576b074aa6c06bc2150501ced668c0940bc9122a37436036',
  'commit': '084116d6e0c61d75b7a357027dc60ee235fde68d',
  'config': 'sha256:96e0e728a5056980310d349af32a066b27e165e77337074c289e3d3f0a53e0e4',
  'elfSHA256': 'sha256:c465e2091e271d759593f813abc2d3d7d86a7c4aaed8bdf92766139e65e09846',
  'gitParents': ['969453fa73993caf2523da2a3887461414f750f9'],
  'manifest': 'sha256:5dee9db6a341f143f99de6c0c1ea23e8ad1ad1d2b7cf69d0a74eca57fdfd5fc6',
  'tree': 'c42a66e51f7a7a105b6c08fd8a66d254c8c9e0cb'},
 {'baseManifest': 'sha256:5dee9db6a341f143f99de6c0c1ea23e8ad1ad1d2b7cf69d0a74eca57fdfd5fc6',
  'commit': 'fa6a937930b7d475c71b97fd4efc725cc75771df',
  'config': 'sha256:c6f1d3c079781f1ded99f1f5025034807e0285557f6ee65e945fd14f01f9e5a3',
  'elfSHA256': 'sha256:2be9cb4d571e2c6d5be9c8f6f8515cbb5925e9ec10457fd54661b1eff1a707bf',
  'gitParents': ['45e3f7d49aadcc89675b2ff1bac10d83cf30dc41', 'dbabec7f7e7ea724e96ed4a6ee59d08f7f939435'],
  'manifest': 'sha256:423c0463084549f2f3f3b1a238e2e6675e70bfcdc03b0f3c974654d64923708e',
  'tree': '7a84415c4ae2ec67ad7f34c29bca637aea1810c9'}]
AGENT_PINS = ('59bf4dcf278fafa7b383e2546a415ffb3b44ad6571827e0b833540a6e0566d06',
              '23da3315a10f37e1c7ce0f567742bf5ebfcd5dde4a53d725d79b5b450d54c3a7',
              '026cd4d2bbacf74faa3ed7ca80788cb6561e49d0cc5ce9164625d7b23e6e1618')
AGENT_PROOFS = {'nativeSHA256': 'foundations/agent-r10-native.json', 'testsSHA256': 'foundations/agent-r10-tests.json',
                'buildSHA256': 'foundations/agent-build.json', 'harborSHA256': 'foundations/agent-harbor.json',
                'historySHA256': 'foundations/agent-history.json'}


def agent_digest(value):
    """与 118 阶段和原生客户端的 result.raw 保持完全相同的 JSON 字节和单个行尾。"""
    import json
    return sha256((json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()).hexdigest()


# 跨批次只接受已经审阅的三仓输入和九张历史原单。保留第一次编译失败，
# 并将六个可复用进程与原始凭据绑定。补测与复读必须产生两张不同的原单。
AGENT_PRIOR = 'bc93b1927e3917ef965a813f035628bb02121d634a462bc941764dbab11e5056'
AGENT_CHANGE = '4493e408e214a970c9d780fee5e558579803f6bc95ab43178a02b768896d2539'
AGENT_PENDING = ['dsg_hba::tests::native_backend_hba_is_bound_to_database_role_and_branch', 'dsg_hba::tests::native_hba_peer_hold_scram_jwt_reload_proof_and_startup_overrides', 'dsg_hba::tests::native_initialization_observes_original_boot_roles_and_loaded_policy', 'dsg_hba::tests::native_reader_catalog_refresh_requires_replayed_original_role', 'dsg_roles::tests::native_fault_rollback_lock_deadline_and_session_identity', 'dsg_roles::tests::native_replica_attests_replayed_roles_without_catalog_writes', 'dsg_roles::tests::native_retained_primary_attests_existing_roles_without_catalog_updates', 'dsg_roles::tests::native_roles_use_actual_dispatch_and_preserve_admission_and_replay', 'http::routes::dsg::cache_allocation_pipeline::native_go_http_sql_pipeline_server', 'spec::dsg_logical_demand_tests::upgrades_only_the_system_database_on_the_enabled_primary']
AGENT_STEPS = ('index', 'reserve', 'put', 'source', 'hold', 'compile', 'priorLog',
               'library', 'fixtureCheck', 'tests', 'result')
AGENT_RETAINED = ('autoscaling', 'contracts', 'guard-race', 'order', 'rust-focus', 'rust-library')


def agent_scope():
    # 竞态与 Rust 全库都包含重点用例，不能把这些额外记录重复计入 198。
    return dict(matched={'autoscaling': 51, 'control-plane': 25, 'node': 12, 'python': 38, 'rust': 72},
                extraGuardLog=13, literalCases=50, library=dict(listed=169, passed=159, ignored=10),
                pendingNativeCases=list(AGENT_PENDING), scope='LOG_CONTENT_ONLY',
                nativeExecutionVerified=False, qualified=False)


def agent_samples():
    return {f'{run}/{group}.{point}.json'
            for run, groups in (('r07', ('tools', 0, 1)), ('r08', ('tools', 1, 2, 3)), ('r10', ('tools', 0)))
            for group in groups for point in ('before', 'after')}


def agent_prior_digest(rows, done):
    return agent_digest(dict(originals={k: rows[k] for k in AGENT_STEPS[:-2]},
                             retained={k: done['receipts'][k] for k in AGENT_RETAINED},
                             originalFailed=done['originalFailed']))


def agent_tests(native, done, raw_digest):
    """调用方独立验签并固定 native 摘要。此处只复核两次读取共同的原始 summary。"""
    import re
    def pin(value):
        return type(value) is str and re.fullmatch('[0-9a-f]{64}', value) and int(value, 16) > 0

    def exact(obj, fields):
        return type(obj) is dict and set(obj) == set(fields)

    require(exact(native, ('state', 'manifest', 'suite', 'trees', 'originals', 'submitted', 'productTests',
                           'pythonTotal', 'committed', 'releaseQualified')) and native['state'] == 'LOGS_MATCHED'
            and native['manifest'] == AGENT_MANIFEST and native['suite'] == AGENT_SUITE
            and native['trees'] == AGENT_REFS and native['committed'] is native['releaseQualified'] is False
            and all(type(native[k]) is int and native[k] == n for k, n in (
                ('submitted', len(AGENT_STEPS)), ('productTests', 198), ('pythonTotal', 134))),
            'Wrong Agent sources or test inventory')
    require(exact(done, ('scope', 'receipts', 'resources', 'retained', 'new', 'tools', 'preGo', 'stopped',
                         'originalFailed', 'fixture', 'sdk', 'change', 'intent'))
            and exact(done['receipts'], (*AGENT_RETAINED, 'control-plane'))
            and done['retained'] == list(AGENT_RETAINED) and done['new'] == ['control-plane']
            and exact(done['resources'], agent_samples()) and done['change'] == AGENT_CHANGE
            and agent_digest(done['scope']) == agent_digest(agent_scope()), 'Wrong Agent test coverage')
    digests = [done[k] for k in ('tools', 'preGo', 'stopped', 'originalFailed', 'fixture', 'sdk', 'change', 'intent')]
    digests.extend(done['receipts'].values())
    digests.extend(done['resources'].values())
    require(all(pin(h) for h in digests) and len(digests) == len(set(digests)), 'Missing or reused Agent evidence')
    rows = native['originals']
    require(exact(rows, AGENT_STEPS), 'Missing original Agent request')
    identity = {'requestSHA256', 'intentSHA256', 'receiptSHA256'}
    for key, row in rows.items():
        terminal = key in ('tests', 'result')
        require(exact(row, identity | ({'summarySHA256'} if terminal else set()))
                and all(pin(h) for h in row.values()), 'Invalid original Agent request')
    pins = [row[k] for row in rows.values() for k in identity]
    require(len(set(pins)) == len(pins) and set(pins).isdisjoint(digests)
            and rows['tests']['summarySHA256'] == rows['result']['summarySHA256'] == raw_digest == agent_digest(done)
            and agent_prior_digest(rows, done) == AGENT_PRIOR, 'Mixed Agent original, process or summary')


def agent_carrier(base, repo, origins, registry, head):
    """历史层按 OCI 父清单依次验证。Git 可以有多个真实父，按祖先关系另行验证。"""
    prior = None
    for row, observed in zip(AGENT_CHAIN, origins, strict=True):
        commit = row['commit']
        require(observed['source'] == commit and observed['tree'] == row['tree']
                and observed['manifest'] == row['manifest'] and observed['config'] == row['config']
                and observed['elfSHA256'] == row['elfSHA256'] and observed['base'] == row['baseManifest']
                and observed['role'] == 'agent' and observed['targetELF'] == 'usr/bin/autoscaler-agent'
                and observed['status'] == 'PUBLISHED_AND_INDEPENDENT_BLOB_READBACK'
                and type(observed['clusterWrites']) is int and observed['clusterWrites'] == 0
                and all(type(observed[k]) is int and observed[k] > 0 for k in ('verifiedDescriptors', 'verifiedBytes'))
                and published_reference(observed['image'], registry, AGENT_ROLE)
                == 'registry.invalid/neon/' + AGENT_ROLE + '@' + row['manifest'], 'Agent carrier evidence differs')
        require(base.text(repo, 'rev-parse', commit + '^{tree}') == row['tree']
                and base.text(repo, 'show', '-s', '--format=%P', commit).split() == row['gitParents']
                and base.text(repo, 'merge-base', head, commit) == commit, 'Agent carrier source differs')
        if prior is not None:
            require(prior['manifest'] == row['baseManifest']
                    and base.text(repo, 'merge-base', commit, prior['commit']) == prior['commit'],
                    'Agent carrier chain differs')
        prior = row
    return {'originsSHA256': list(AGENT_PINS), 'layers': AGENT_CHAIN}


# Native r10 logs cover only the original integrated tree. The four private
# increments retain their own tested trees, including the last reuse decision.
AUTOSCALING_LINE = [
    ('cbd664ac3924375ebbf4307f5be16caea843f397', '9ca69368b9d491c29622a33e81aa026c1c1b850c', None),
    ('6fcec55a9252496539cf0a99bad548fcff4100f1', 'f98fb3ffe80aaeb5ecb6c55c10f9adba2a732a3e', 'cbd664ac3924375ebbf4307f5be16caea843f397'),
    ('a7b4b9505b72a9107b84744aaa1b52b7aadff8ca', '9c1fad2154c9cc7ab8775568d47ad42948c17b02', '6fcec55a9252496539cf0a99bad548fcff4100f1'),
    ('b2d691da562d657e7db8a5f491148f2ce03fd4d8', '5d5ba866c088a9892b18b785ed270185624481f7', 'a7b4b9505b72a9107b84744aaa1b52b7aadff8ca'),
    ('e5840738cdcd5ab233659475c5a2995514d8588d', '6e4310cb228723373de1acc9f81b0b3eee2701e2', 'b2d691da562d657e7db8a5f491148f2ce03fd4d8'),
]
AUTOSCALING_EVIDENCE = 'e45f796daad1a874255fc3e3107ca53affcf827ced329037a2bd2268973d123e'
AUTOSCALING_BUNDLES = [
    'bd0dd60cebd2074f9499bc0bfaa3df85b4274588f178444a300a698fc937ca4b',
    'f4cdad17e4fc30121df3c1ab81137272c3854234055ecb06889e71dcb49e76a0',
    '067865ded4a248301dfb5b5bd479b11f153d082812cac11e52c8638aff62aacc',
    'e7c76f4d3aefb60d3531797c171786e749382bcf77355a60b3b2eab823729163',
]


def current_autoscaling(commit, tree, parents):
    head, expected, parent = AUTOSCALING_LINE[-1]
    return (commit, tree, parents) == (head, expected, [parent])


def verify_autoscaling_line(base, repo):
    # A merge could keep the same ancestors while replacing untested material.
    for commit, tree, parent in AUTOSCALING_LINE:
        ordered = [parent] if parent else AGENT_REFS['autoscaling']['orderedParents']
        require(base.text(repo, 'rev-parse', commit + '^{tree}') == tree
                and base.text(repo, 'show', '-s', '--format=%P', commit).split() == ordered,
                'Unexpected autoscaling source or parent order')


def verify_agent_increment(identity, build):
    from standard_release_profile import pinned
    commit, tree, parents = identity
    ref = AGENT_REFS['autoscaling']
    require(isinstance(build, dict), 'Missing Agent build')
    if tree == SCHEDULER_TREE:
        require(tree == ref['tree'] and parents == ref['orderedParents']
                and commit not in {c for c, _, _ in AUTOSCALING_LINE[1:]}
                and 'sourceIncrements' not in build and 'linuxSchedulerELFSHA256' not in build
                and build.get('sourceBundleSHA256') not in AUTOSCALING_BUNDLES,
                'Agent baseline identity differs')
        return
    require(current_autoscaling(commit, tree, parents)
            and build.get('sourceCommit') == commit and build.get('sourceTree') == tree
            and build.get('sourceParent') == parents[0] and build.get('latestMaintenanceBase') == ref['maintenance'],
            'Unreviewed autoscaling successor')
    records = build.get('sourceIncrements')
    require(isinstance(records, dict) and agent_digest(records) == AUTOSCALING_EVIDENCE,
            'Missing or altered autoscaling incremental evidence')
    baseline = dict(commit=AUTOSCALING_LINE[0][0], tree=SCHEDULER_TREE, productTests=198, scope='LOG_CONTENT_ONLY')
    changes = records['deltas']
    require(records['baseline'] == baseline and records['releaseQualified'] is False
            and [(d['commit'], d['tree'], d['parent']) for d in changes] == AUTOSCALING_LINE[1:]
            and [d['bundleSHA256'] for d in changes] == AUTOSCALING_BUNDLES
            and changes[-1]['bundleSHA256'] == build.get('sourceBundleSHA256')
            and build.get('tested') == [d['scope'] for d in changes],
            'Autoscaling source bundles or test scopes differ')
    require(pinned(build.get('linuxAgentELFSHA256')) and pinned(build.get('linuxSchedulerELFSHA256'))
            and build['linuxAgentELFSHA256'] != build['linuxSchedulerELFSHA256'],
            'Expected two distinct Linux binaries')


def agent_current(identity, build, image, harbor_sha, registry):
    """暂存测试约束树。实际构建、实际提交和发布回执还须逐项相符。"""
    from standard_release_profile import digest as oci_digest, pinned
    ref = AGENT_REFS['autoscaling']
    commit, tree, parents = identity
    verify_agent_increment(identity, build)
    prior = AGENT_CHAIN[-1]
    require(pinned(commit, 40) and commit not in {x['commit'] for x in AGENT_CHAIN} | set(ref['orderedParents'])
            and commit == build['sourceCommit'] == image['source']
            and tree == build['sourceTree'] == image['tree'] and parents[0] == build['sourceParent']
            and build['latestMaintenanceBase'] == ref['maintenance'], 'Agent integrated Git identity differs')
    require(build['status'] == 'LINUX_INCREMENTAL_TESTS_AND_HARBOR_AGENT_VERIFIED'
            and build['deployedOn228'] is False and pinned(build['sourceBundleSHA256'])
            and type(build['tested']) is list and build['tested']
            and all(isinstance(x, str) and x.strip() for x in build['tested'])
            and pinned(harbor_sha) and build['harborReceiptSHA256'] == harbor_sha
            and image['manifest'] == 'sha256:' + build['harborImageSHA256']
            and image['elfSHA256'] == 'sha256:' + build['linuxAgentELFSHA256'], 'Agent build evidence differs')
    require(image['status'] == 'PUBLISHED_AND_INDEPENDENT_BLOB_READBACK' and image['role'] == 'agent'
            and image['targetELF'] == 'usr/bin/autoscaler-agent' and image['base'] == prior['manifest']
            and all(oci_digest(image[k]) for k in ('manifest', 'config', 'elfSHA256'))
            and image['manifest'] not in {x['manifest'] for x in AGENT_CHAIN}
            and image['elfSHA256'] not in {x['elfSHA256'] for x in AGENT_CHAIN}
            and type(image['clusterWrites']) is int and image['clusterWrites'] == 0
            and all(type(image[k]) is int and image[k] > 0 for k in ('verifiedDescriptors', 'verifiedBytes')),
            'Agent publication and readback differ')
    reference = published_reference(image['image'], registry, AGENT_ROLE)
    require(reference == 'registry.invalid/neon/' + AGENT_ROLE + '@' + image['manifest'], 'Agent image differs')
    return dict(reference=reference, sourceCommit=commit, sourceParent=parents[0], sourceParents=parents,
                sourceTree=tree, config=image['config'], elfSHA256=build['linuxAgentELFSHA256'],
                baseManifest=prior['manifest'], baseSourceCommit=prior['commit'])


def bind_agent(args, base, root, lock, evidence, autoscaler, provenance):
    """原件摘要须先在受信入口核实。只把脱敏的历史来源链写入新证据目录。"""
    from standard_release_profile import pinned
    require(pinned(args.agent_native_sha256) and pinned(args.agent_build_sha256), 'Missing trusted Agent input pins')
    identity = scheduler_source(base, args.autoscaling)
    release = lock['dualFlavorRelease']
    previous, joint = lock['qualifiedOwnerAgent'], lock['jointAgentRelease']
    old = release['assets'][AGENT_ROLE]
    first = AGENT_CHAIN[0]
    require(previous == lock['controlRelease']['ownerAgent'] and previous['asset'] == old == provenance['images'][AGENT_ROLE]
            and old['reference'] == previous['reference'] == autoscaler['images']['agent'] == joint['image']
            == 'registry.invalid/neon/' + AGENT_ROLE + '@' + first['manifest']
            and old['sourceCommit'] == previous['source'] == joint['source'] == first['commit']
            == release['currentOwnerAgentCommit'] and old['sourceTree'] == previous['tree'] == joint['tree'] == first['tree']
            and old['sourceParent'] == previous['sourceParent'] == first['gitParents'][0]
            and old['config'] == first['config'] and old['baseManifest'] == first['baseManifest']
            and 'sha256:' + old['elfSHA256'] == first['elfSHA256']
            and previous['harborSHA256'] == joint['evidenceSHA256']['agent-harbor.json'] == AGENT_PINS[0]
            and joint['evidencePath'] == 'docs/standard/evidence/joint-agent-bdb48cee', 'Agent r30 baseline differs')
    origins = (document(root / joint['evidencePath'] / 'agent-harbor.json', AGENT_PINS[0])[0],
               document(args.foundations / 'agent-084116d6.harbor.json', AGENT_PINS[1])[0],
               document(args.foundations / 'agent-r22-published.json', AGENT_PINS[2])[0]['image'])
    registry = origins[0]['image'].split('/', 1)[0]
    history = agent_carrier(base, args.autoscaling.resolve(strict=True), origins, registry, identity[0])
    path = evidence.directory / AGENT_PROOFS['historySHA256']
    path.parent.mkdir(parents=True, exist_ok=True)
    data = encode(history)
    with path.open('xb') as stream:
        stream.write(data)
    history_sha = sha256(data).hexdigest()
    require(document(path, history_sha)[1] == data, 'Agent history readback differs')
    evidence.sums[AGENT_PROOFS['historySHA256']] = history_sha

    def take(key, pin=None):
        name = AGENT_PROOFS[key]
        return evidence.read(name, args.foundations / Path(name).name, pin)

    native = take('nativeSHA256', args.agent_native_sha256)
    done = take('testsSHA256')
    agent_tests(native, done, evidence.sums[AGENT_PROOFS['testsSHA256']])
    build = take('buildSHA256', args.agent_build_sha256)
    image = take('harborSHA256', build['harborReceiptSHA256'])
    pins = {k: evidence.sums[path] for k, path in AGENT_PROOFS.items()}
    asset = agent_current(identity, build, image, pins['harborSHA256'], registry)
    return image, asset, dict(pins, sourceParents=identity[2]), identity


def verify_agent_seal(root, descriptor, native_sha, build_sha):
    """源锁生成后和归档重新打开后都要复核，禁止以重新计算普通文件清单取代受信原件。"""
    lock, _ = document(root / 'standard-source-lock.json')
    release = lock['dualFlavorRelease']
    owner = descriptor['ownerAgent']
    require(owner == lock['qualifiedOwnerAgent'] == lock['controlRelease']['ownerAgent']
            and owner['nativeSHA256'] == native_sha and owner['buildSHA256'] == build_sha, 'Agent seal differs')
    prefix = 'docs/standard/evidence/site-control-' + descriptor['controlPlaneCommit'][:12] + '/'
    docs = {}
    require({p for p in descriptor['evidenceSHA256'] if p.startswith('foundations/agent-r')
             and p.endswith(('-native.json', '-tests.json'))}
            == {AGENT_PROOFS[k] for k in ('nativeSHA256', 'testsSHA256')}, 'Mixed Agent receipt batches')
    for key, path in AGENT_PROOFS.items():
        require(owner[key] == descriptor['evidenceSHA256'][path] == release['evidenceSHA256'][prefix + path],
                'Agent evidence index differs')
        docs[key], _ = document(root / (prefix + path), owner[key])
    require(docs['historySHA256'] == {'originsSHA256': list(AGENT_PINS), 'layers': AGENT_CHAIN},
            'Historical Agent evidence differs')
    first, _ = document(root / 'docs/standard/evidence/joint-agent-bdb48cee/agent-harbor.json', AGENT_PINS[0])
    agent_tests(docs['nativeSHA256'], docs['testsSHA256'], owner['testsSHA256'])
    identity = (owner['source'], owner['tree'], owner['sourceParents'])
    asset = agent_current(identity, docs['buildSHA256'], docs['harborSHA256'], owner['harborSHA256'],
                          first['image'].split('/', 1)[0])
    scheduler = lock['schedulerPodProtectionRelease']['scheduler']
    values, _ = document(root / AUTOSCALER_VALUES, release['profileSHA256'][AUTOSCALER_VALUES])
    provenance, _ = document(root / PROVENANCE, release['profileSHA256'][PROVENANCE])
    require(identity == (scheduler['sourceCommit'], scheduler['sourceTree'], scheduler['sourceParents'])
            and owner['sourceParent'] == asset['sourceParent']
            and release['currentOwnerAgentCommit'] == asset['sourceCommit']
            and asset == owner['asset'] == release['assets'][AGENT_ROLE] == provenance['images'][AGENT_ROLE]
            and owner['reference'] == asset['reference'] == values['images']['agent'], 'Packaged Agent differs')


def foundation_profiles(args, helper, root, evidence, lock, control, values):
    release = lock['dualFlavorRelease']
    hashes, assets = release['profileSHA256'], release['assets']
    gateway, _ = document(root / GATEWAY_VALUES, hashes.get(GATEWAY_VALUES))
    autoscaler, _ = document(root / AUTOSCALER_VALUES, hashes[AUTOSCALER_VALUES])
    provenance, _ = document(root / PROVENANCE, hashes[PROVENANCE])
    if args.base_sha256 == SCHEDULER_BASE:
        autoscaler, provenance = install_scheduler_evidence(args, helper.base, root, lock, autoscaler, provenance)
    if args.base_sha256 == SCHEDULER_BASE:
        agent, upgraded, agent_lineage, agent_identity = bind_agent(args, helper.base, root, lock, evidence,
                                                                  autoscaler, provenance)
        agent_pin = upgraded['reference']
        assets[AGENT_ROLE] = provenance['images'][AGENT_ROLE] = upgraded
        release['currentOwnerAgentCommit'] = upgraded['sourceCommit']
        autoscaler['images']['agent'] = agent_pin
    else:
        source = evidence.read('foundations/agent-build.json', args.foundations / 'agent-build.json')
        agent = evidence.read('foundations/agent-harbor.json', args.foundations / 'agent-harbor.json', source['harborReceiptSHA256'])['autoscaler-agent']
        old_agent = assets['autoscaler-agent']
        require(source['status'] == 'LINUX_INCREMENTAL_TESTS_AND_HARBOR_AGENT_VERIFIED' and agent['status'] == 'PUBLISHED_VERIFIED'
                and source['sourceCommit'] == agent['source_commit'] and source['sourceParent'] == old_agent['sourceCommit']
                and agent['base_manifest'] == old_agent['reference'].rsplit('@', 1)[1]
                and agent['image'].endswith('@sha256:' + source['harborImageSHA256'])
                and source['linuxAgentELFSHA256'] == agent['elf']['usr/bin/autoscaler-agent']
                and autoscaler['images']['agent'] == old_agent['reference'] and provenance['images']['autoscaler-agent'] == old_agent,
                'Owner Agent was not built from the retained native placement contract')
        agent_pin = published_reference(agent['image'], agent['image'].split('/', 1)[0], 'autoscaler-agent')
        upgraded = dict(old_agent, reference=agent_pin, sourceCommit=agent['source_commit'], sourceParent=source['sourceParent'],
                        sourceTree=source['sourceTree'], config=agent['config'], baseManifest=agent['base_manifest'],
                        elfSHA256=source['linuxAgentELFSHA256'])
        assets['autoscaler-agent'] = provenance['images']['autoscaler-agent'] = upgraded
        release['currentOwnerAgentCommit'] = agent['source_commit']
        autoscaler['images']['agent'] = agent_pin
    if args.base_sha256 == SCHEDULER_BASE:
        args.scheduler_source = bind_current_scheduler(args, helper.base, lock, evidence, autoscaler, provenance,
                                                       agent['image'].split('/', 1)[0])
        require(args.scheduler_source == agent_identity, 'Agent and Scheduler commits differ')

    gateway_material = qualified_gateway(helper.base, control, lock, gateway, autoscaler, provenance,
                                         evidence, args.foundations, agent['image'].split('/', 1)[0], selection=args)
    asset = gateway_material['asset']
    assets[GATEWAY_ROLE] = provenance['images'][GATEWAY_ROLE] = asset
    gateway['image']['reference'] = asset['reference']
    gateway['service'] = {'type': 'ClusterIP'}
    lock['managementGateway'] = gateway_material
    lock['qualifiedOwnerAgent'] = {'apiVersion': 'neon-standard-owner-agent-successor/v1', 'asset': upgraded,
                                  'reference': agent_pin, 'source': upgraded['sourceCommit'], 'sourceParent': upgraded['sourceParent'],
                                  'tree': upgraded['sourceTree'], 'harborSHA256': evidence.sums['foundations/agent-harbor.json']}
    if args.base_sha256 == SCHEDULER_BASE:
        lock['qualifiedOwnerAgent'].update(agent_lineage)
    return {VALUES: values, GATEWAY_VALUES: gateway, AUTOSCALER_VALUES: autoscaler, PROVENANCE: provenance}


def pack(args):
    helper = load_packaging()
    base = helper.base
    helm = HERE.parent
    require(digest(args.base) == args.base_sha256, 'Base standard package SHA-256 differs')
    root = args.root = base.unpack(args.base, args.out)
    lock_path = root / 'standard-source-lock.json'
    lock, previous_lock = document(lock_path)
    release = lock['dualFlavorRelease']
    old_helm, old_cp = lock['helmCommit'], lock['controlPlaneCommit']
    head = base.text(helm, 'rev-parse', 'HEAD')
    b8 = args.site_commit
    control = args.control
    commit = base.text(control, 'rev-parse', 'HEAD')
    chart = base.text(control, 'rev-parse', 'HEAD:' + CONTROL_CHART)
    require(base.text(control, 'merge-base', old_cp, commit) == old_cp
            and base.text(helm, 'merge-base', old_helm, head) == old_helm
            and base.text(helm, 'merge-base', b8, head) == b8
            and not base.text(control, 'status', '--porcelain', '--untracked-files=no'), 'Unrelated or dirty integration inputs')
    require(base.text(control, 'rev-parse', old_cp + ':api/go.mod', old_cp + ':api/go.sum', old_cp + ':web', old_cp + ':containers/services.lock.json') ==
            base.text(control, 'rev-parse', 'HEAD:api/go.mod', 'HEAD:api/go.sum', 'HEAD:web', 'HEAD:containers/services.lock.json'),
            'A retained SDK, Console or PostgREST source input changed')
    maintained_chart, _, _ = control_chart_sources(base.git, helm, control, chart)
    evidence = helper.Evidence(root / 'docs/standard/evidence' / ('site-control-' + commit[:12]))
    build = evidence.read('api/build.json', args.api / 'build/result.json')
    harbor = evidence.read('api/harbor.json', args.api / 'harbor/result.json')
    require(build['status'] == 'BUILT_VERIFIED' and harbor['status'] == 'PUBLISHED_VERIFIED' and not harbor['cluster_deployed']
            and harbor['build_sha256'] == evidence.sums['api/build.json'] and harbor['commit'] == build['commit'] == commit
            and harbor['opt_in_helm_commit'] == b8 and harbor['chart_tree'] == build['source']['control_chart_tree'] == chart
            and harbor['tree'] == build['source']['tree'] == base.text(control, 'rev-parse', 'HEAD^{tree}')
            and harbor['integration_tests_sha256'] == build['integration_tests_sha256'], 'Control build, tests or Harbor metadata differs')
    api = helper.image(evidence, 'api', args.api, harbor['images']['api'], build['images']['api'], commit)
    branches, branch_source = verify_branch_roles(evidence, args.branch, control, commit, base)
    migrations = migration_delta(base, control, old_cp, commit, evidence)
    values, _ = document(root / VALUES, release['profileSHA256'][VALUES])
    require(not values['managedAuth']['enabled'] and not values['dataAPI']['enabled'] and not values.get('branchRelayCertificates', {}).get('enabled'),
            'Standard base must keep optional branch services dormant')
    workloads = release['workloadImages']
    require(values['api']['image']['reference'] == workloads['apiWorker'], 'Original Control API pin differs')
    values['api']['image']['reference'] = workloads['apiWorker'] = api
    for role, (workload, _, section, key) in AUTH_ROLES.items():
        require(values[section][key] == workloads[workload], f'Original {role} pin differs')
        values[section][key] = workloads[workload] = branches[role]
    profiles = foundation_profiles(args, helper, root, evidence, lock, control, values)
    # 站点自定义域由安装器追加。保护名单与已验收的调度器不能随旧 Agent 配置回退。
    declared, _ = document(helm / AUTOSCALER_VALUES)
    generated = profiles[AUTOSCALER_VALUES]
    scheduler = lock.get('schedulerPodProtectionRelease', {}).get('scheduler')
    require(scheduler and scheduler == release['assets']['dsga403-scheduler']
            == profiles[PROVENANCE]['images']['dsga403-scheduler']
            and generated['images']['scheduler'] == scheduler['reference']
            and generated['dsga']['scheduler']['podProtectionNamespaces']
            == declared['dsga']['scheduler']['podProtectionNamespaces'],
            'Verify the retained Scheduler and protected namespaces before preparing site profiles')
    versions = [row['version'] for row in migrations]
    descriptor = {'apiVersion': 'neon-standard-qualified-site-control/v1', 'parentArchiveSHA256': args.base_sha256,
                  'parentSourceLockSHA256': sha256(previous_lock).hexdigest(), 'parentHelm': old_helm,
                  'siteToolSource': b8, 'controlPlaneCommit': commit, 'controlChartTree': chart,
                  'maintainedControlChartTree': maintained_chart,
                  'workloadImages': workloads, 'branchRuntimeSource': branch_source, 'branchServicesDefault': 'dormant',
                  'forwardMigrations': versions, 'migrationFiles': migrations, 'managementGateway': lock['managementGateway'],
                  'ownerAgent': lock['qualifiedOwnerAgent']}
    if not migrations:
        descriptor['unchangedMigrationsSHA256'] = evidence.sums[UNCHANGED_PROOF]
    if args.base_sha256 == SCHEDULER_BASE:
        descriptor['schedulerPodProtectionRelease'] = lock['schedulerPodProtectionRelease']
    prepared_recipe = encode(descriptor)
    if args.prepare:
        for name, content in profiles.items():
            (helm / name).write_bytes(encode(content))
        (helm / RECIPE).write_bytes(prepared_recipe)
        require(document(helm / RECIPE)[1] == prepared_recipe, 'Prepared recipe readback differs')
        return

    require(not base.text(helm, 'status', '--porcelain', '--untracked-files=no'), 'Maintained Helm source differs')
    base.export_changes(helm, old_helm, root, managed_profiles=tuple(profiles))
    require(document(helm / RECIPE)[1] == document(root / RECIPE)[1] == prepared_recipe,
            'Frozen release recipe differs')
    base.chart(control, CONTROL_CHART, root / 'control-plane-chart/neon-control-plane')
    for name, content in profiles.items():
        require(document(helm / name)[0] == content, f'Frozen profile differs at {name}')
        (root / name).write_bytes(encode(content))
        release['profileSHA256'][name] = digest(root / name)
    source = release['source']
    source.update(controlPlaneCommit=commit, controlPlaneTree=harbor['tree'], auditedControlChartTree=chart)
    source['workloadCommits'].update(apiWorker=commit, managedAuth=branch_source, dataGateway=branch_source)
    pilot = helper.pilot(evidence, args, {'pilot': base.text(args.pilot / 'control', 'rev-parse', 'HEAD')}, commit, harbor['images']['api']['digest'])
    descriptor.update(helmCommit=head, previousReleaseManifestSHA256=release['manifestSHA256'],
                      qualifiedComputePilot=pilot, evidenceSHA256=evidence.sums)
    desc = evidence.directory / 'release.json'
    desc.write_bytes(encode(descriptor))
    release['manifestSHA256'] = digest(desc)
    prefix = evidence.directory.relative_to(root)
    release['evidenceSHA256'].update({(prefix / name).as_posix(): value for name, value in evidence.sums.items()})
    lock.update(helmCommit=head, controlPlaneCommit=commit, controlRelease=descriptor, qualifiedComputePilot=pilot)
    verify_packaged_control_charts(root, base.git, helm, control, maintained_chart, chart)
    source_lock = encode(lock)
    lock_path.write_bytes(source_lock)
    verify_migration_seal(root, prepared_recipe, descriptor)
    verify_gateway_seal(root, descriptor)
    if args.base_sha256 == SCHEDULER_BASE:
        verify_scheduler_seal(root, descriptor['schedulerPodProtectionRelease'], descriptor)
        verify_agent_seal(root, descriptor, args.agent_native_sha256, args.agent_build_sha256)
        require(scheduler_source(base, args.autoscaling) == args.scheduler_source, 'Scheduler source changed')
    inventory = root / 'SHA256SUMS'
    files = sorted(p for p in root.rglob('*') if p.is_file() and p != inventory)
    inventory_bytes = ''.join(f'{digest(p)}  {p.relative_to(root).as_posix()}\n' for p in files).encode()
    inventory.write_bytes(inventory_bytes)
    base.verified_files(root)
    members = standard_archive_members(root, inventory_bytes, source_lock)

    def normalize(member):
        member.uid = member.gid = member.mtime = 0
        member.uname = member.gname = ''
        return member

    archive = args.out / 'neon-standard.tgz'
    with archive.open('xb') as raw, gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as stream:
        with tarfile.open(fileobj=stream, mode='w') as tar:
            tar.add(root, arcname='neon-standard', filter=normalize)
    verified_digest = verify_standard_archive(archive, members)
    reopened = base.unpack(archive, args.out / 'verify')
    verify_migration_seal(reopened, prepared_recipe, descriptor)
    verify_gateway_seal(reopened, descriptor)
    if args.base_sha256 == SCHEDULER_BASE:
        verify_scheduler_seal(reopened, descriptor['schedulerPodProtectionRelease'], descriptor)
        verify_agent_seal(reopened, descriptor, args.agent_native_sha256, args.agent_build_sha256)
        require(scheduler_source(base, args.autoscaling) == args.scheduler_source, 'Scheduler source changed')
    verify_packaged_control_charts(reopened, base.git, helm, control, maintained_chart, chart)
    require(digest(reopened / 'SHA256SUMS') == digest(inventory), 'Reopened standard inventory differs')
    require(digest(archive) == verified_digest and inventory.read_bytes() == inventory_bytes
            and lock_path.read_bytes() == source_lock, 'Verified package bytes changed before receipt')
    for source, expected in ((helm, head), (control, commit)):
        require(base.text(source, 'rev-parse', 'HEAD') == expected
                and not base.text(source, 'status', '--porcelain', '--untracked-files=no'),
                'Qualified site source changed before receipt')
    result = {'status': 'VERIFIED_STANDARD_QUALIFIED_SITE_CONTROL', 'archive': str(archive), 'sha256': verified_digest,
              'sourceLockSHA256': digest(lock_path), 'inventorySHA256': digest(inventory), 'members': len(files) + 1,
              'siteCatalogSHA256': release['siteCatalogSHA256'], 'helm': head, 'control': commit, 'controlChartTree': chart,
              'maintainedControlChartTree': maintained_chart,
              'workloads': workloads, 'pilot': pilot['image'], 'forwardMigrations': versions, 'clusterWrites': 0}
    (args.out / 'result.json').write_bytes(encode(result))
    print(encode(result).decode(), end='')


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    for field in ('base', 'control', 'api', 'branch', 'foundations', 'out'):
        cli.add_argument('--' + field, type=Path, required=True)
    cli.add_argument('--pilot', type=Path)
    cli.add_argument('--autoscaling', type=Path)
    cli.add_argument('--agent-native-sha256', help='Digest of independently verified r10 native evidence')
    cli.add_argument('--agent-build-sha256', help='Digest of independently verified Agent build evidence')
    cli.add_argument('--base-sha256', required=True)
    cli.add_argument('--site-commit', required=True)
    # CI supplies the reviewed Helm release, never the observed rollout's name.
    cli.add_argument('--gateway-release', help='Independently approved site release override')
    cli.add_argument('--gateway-namespace', required=True)
    cli.add_argument('--gateway-cluster-uid', required=True)
    cli.add_argument('--gateway-field-sha256', required=True)
    cli.add_argument('--prepare', action='store_true')
    args = cli.parse_args()
    if not args.prepare and not args.pilot:
        cli.error('Provide the matching Pilot release before freezing the archive')
    pack(args)
