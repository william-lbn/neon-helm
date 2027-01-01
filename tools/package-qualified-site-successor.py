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

from standard_contract import product_version, set_product_version, product_receipt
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


def _carrier_required(args):
    return args.base_sha256 == SCHEDULER_BASE or getattr(args, 'scheduler_carrier', None) is not None


def _carrier_inputs(args, base, target):
    """Only the Scheduler takes inputs from the independently pinned carrier."""
    path = getattr(args, 'scheduler_carrier', None)
    if path is None:
        return None
    from standard_scheduler_parent import LIMIT, verify_direct_parent
    from standard_release_profile import pinned
    require(args.base_sha256 != SCHEDULER_BASE and pinned(args.base_sha256),
            'Unexpected active parent or redundant carrier')

    def archive(file):
        size = file.stat().st_size
        require(file.is_file() and not file.is_symlink() and 0 < size <= LIMIT,
                'Expected a bounded, original Control archive')
        with file.open('rb') as stream:
            raw = stream.read(size + 1)
        require(len(raw) == size, 'Control archive size changed')
        return raw

    # Derive the original source from the pinned carrier. Do not extract
    # an alternate archive merely to learn which ancestor it claims.
    producer = SCHEDULER_OLD_CONTROL
    repo = (args.control, '--no-replace-objects')
    active_commit = base.text(*repo, 'rev-parse', producer + '^1')
    require(pinned(active_commit, 40) and base.text(*repo, 'merge-base', producer, target) == producer,
            'Target source does not contain the carrier changes')
    source_lock, link = verify_direct_parent(
        archive(args.base), archive(path), scheduler_base=SCHEDULER_BASE, scheduler_lock=SCHEDULER_LOCK,
        scheduler_sums=SCHEDULER_SUMS, active_commit=base.git(*repo, 'cat-file', 'commit', active_commit),
        carrier_commit=base.git(*repo, 'cat-file', 'commit', producer),
        active_sql_tree=base.text(*repo, 'rev-parse', active_commit + ':' + MIGRATIONS),
        carrier_sql_tree=base.text(*repo, 'rev-parse', producer + ':' + MIGRATIONS))
    require(link['activeArchiveSHA256'] == args.base_sha256 and link['activeCommit'] == active_commit
            and link['carrierCommit'] == producer and link['controlChartTree']
            == base.text(*repo, 'rev-parse', active_commit + ':' + CONTROL_CHART)
            == base.text(*repo, 'rev-parse', producer + ':' + CONTROL_CHART),
            'Installed parent and Scheduler ancestry do not match')
    return source_lock, link


def _check_active_parent(descriptor, binding, sealed=None):
    """Keep the installed Control and the Scheduler carrier distinct in every output."""
    if binding is None:
        require('schedulerParentProof' not in descriptor, 'Unexpected alternate Scheduler ancestry')
        return
    carrier, prior = binding
    parent = carrier['controlRelease']
    protected = descriptor['schedulerPodProtectionRelease']['carrierRelease']
    require(encode(descriptor.get('schedulerParentProof')) == encode(prior)
            and prior['activeSourceLockSHA256'] == descriptor['parentSourceLockSHA256'] == parent['parentSourceLockSHA256']
            and prior['activeArchiveSHA256'] == descriptor['parentArchiveSHA256'] == parent['parentArchiveSHA256']
            and prior['activeAPIWorker'] == descriptor['controlInputs']['previousAPIImage']
            and prior['activeAPIWorker'] != prior['carrierAPIWorker']
            and prior['carrierArchiveSHA256'] == SCHEDULER_BASE == protected['parentArchiveSHA256']
            and prior['carrierSourceLockSHA256'] == SCHEDULER_LOCK and prior['carrierInventorySHA256'] == SCHEDULER_SUMS
            and prior['carrierCommit'] == SCHEDULER_OLD_CONTROL == carrier['controlPlaneCommit']
            and descriptor['parentHelm'] == parent['parentHelm'] == protected['packagedHelmBase'],
            'Release lost its installed Control or Scheduler identity')
    if sealed is not None:
        require(encode(sealed['controlRelease']) == encode(descriptor)
                and descriptor['previousReleaseManifestSHA256'] == parent['previousReleaseManifestSHA256'],
                'Sealed release lost its previous Control manifest')


def install_scheduler_evidence(args, base, root, lock, autoscaler, provenance):
    """Preserve the source archive and stage only the reviewed proof under the new private output."""
    binding = getattr(args, 'verified_carrier', None)
    source_lock = lock
    expected_lock, expected_sums = SCHEDULER_LOCK, SCHEDULER_SUMS
    if binding is not None:
        source_lock, link = binding
        expected_lock, expected_sums = link['activeSourceLockSHA256'], link['activeInventorySHA256']
    require(digest(root / 'standard-source-lock.json') == expected_lock
            and digest(root / 'SHA256SUMS') == expected_sums, 'Scheduler parent lock or inventory differs')
    source = SCHEDULER_SOURCE['helmCommit']
    require(base.text(HERE.parent, 'merge-base', 'HEAD', source) == source
            and base.text(HERE.parent, 'rev-parse', source + '^{tree}') == SCHEDULER_SOURCE['helmTree']
            and base.text(HERE.parent, 'show', '-s', '--format=%P', source) == SCHEDULER_SOURCE['helmParent'],
            'Scheduler protection sources absent from the maintained Helm history')
    receipt, raw = document(args.foundations / 'scheduler.harbor.json', SCHEDULER_SOURCE['imageProofSHA256'])
    updated, values, images = scheduler_update(source_lock, autoscaler, provenance, receipt)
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


# r10 covers only the original tree. The fourth of thirteen increments retains
# the kernel checks from a different tree with four identical source files.
AUTOSCALING_LINE = [
    ('cbd664ac3924375ebbf4307f5be16caea843f397', '9ca69368b9d491c29622a33e81aa026c1c1b850c', None),
    ('6fcec55a9252496539cf0a99bad548fcff4100f1', 'f98fb3ffe80aaeb5ecb6c55c10f9adba2a732a3e', 'cbd664ac3924375ebbf4307f5be16caea843f397'),
    ('a7b4b9505b72a9107b84744aaa1b52b7aadff8ca', '9c1fad2154c9cc7ab8775568d47ad42948c17b02', '6fcec55a9252496539cf0a99bad548fcff4100f1'),
    ('b2d691da562d657e7db8a5f491148f2ce03fd4d8', '5d5ba866c088a9892b18b785ed270185624481f7', 'a7b4b9505b72a9107b84744aaa1b52b7aadff8ca'),
    ('e5840738cdcd5ab233659475c5a2995514d8588d', '6e4310cb228723373de1acc9f81b0b3eee2701e2', 'b2d691da562d657e7db8a5f491148f2ce03fd4d8'),
    ('a0a3339ffdf399916b6e4daa8736a293aac76635', 'f3a6bcd2a98652292718631039e8e5c13d563945', 'e5840738cdcd5ab233659475c5a2995514d8588d'),
    ('c2d44196ecf8f58405dc3a12719b7481c4f4a616', '511a32851992b8e3eb05ce5c72e8518c635673d7', 'a0a3339ffdf399916b6e4daa8736a293aac76635'),
    ('f0b44b14485a00b77c20d440b42ec919e69a4d54', 'ef140434e72a0dd491768f9eecd1e0b3c257ccfc', 'c2d44196ecf8f58405dc3a12719b7481c4f4a616'),
    ('57658fb52f7e2ee1e813fd62e7afd802cac023f1', '1251ebbf857e111fafea01bf5d5087eb6f214fec', 'f0b44b14485a00b77c20d440b42ec919e69a4d54'),
    ('2a9608ba0a04f3016a1f23e9021781b3ff6678ce', '3ecae1ccf37868dec42a8b92c3476d09568227e0', '57658fb52f7e2ee1e813fd62e7afd802cac023f1'),
    ('456dcf17ec60a14ff5527f4e995ffd0597e2d110', '8cb8e41baedab823a2eaaf5125afd02122191ae8', '2a9608ba0a04f3016a1f23e9021781b3ff6678ce'),
    ('bab08e99c0a2794a96e9b1b9360e448221bbbaed', 'c91536e8b830ebea78034155440782e210aa9600', '456dcf17ec60a14ff5527f4e995ffd0597e2d110'),
    ('1aa378d3dae3b95a31e1d189770c408b20dc36a8', '60713f67555850003772a65a6f1e93208ec47f10', 'bab08e99c0a2794a96e9b1b9360e448221bbbaed'),
    ('40cc7ddeff433b442f336d323090f17819fb9336', '0ab13cd9e1c0c0ada42b340ed4fa3728935e3f8e', '1aa378d3dae3b95a31e1d189770c408b20dc36a8'),
]
AUTOSCALING_EVIDENCE = '73b623f6a60bd0537c2a8d4211fd4ade4ee5dfffad380a75366e7aab88e28ffa'
AUTOSCALING_BUNDLES = [
    'bd0dd60cebd2074f9499bc0bfaa3df85b4274588f178444a300a698fc937ca4b',
    'f4cdad17e4fc30121df3c1ab81137272c3854234055ecb06889e71dcb49e76a0',
    '067865ded4a248301dfb5b5bd479b11f153d082812cac11e52c8638aff62aacc',
    'e7c76f4d3aefb60d3531797c171786e749382bcf77355a60b3b2eab823729163',
    'b04e81fff75aab14b2d9c24d0476ed63bc1429577eb8973a5dfb1d8720722766',
    '104adb4ae87919ba61e784bc47e906721abf69d59bdafdc05dae14136acae1c0',
    '8dec4171304934fc58d93da59bb6d887b39e753172fc6376eeeeb6f2329ecb94',
    '960beee9324e33d90c5cc2c6cd82fe4fcf4f3f2373c71d28e38a57d0bb6b84ed',
    '0cffb4a19792b3cd0d190e96e681b7eea0673859ecb3d3de33603f9ed918641a',
    '013f96a0954a65f0e7e989d75dc13e0d2f2585e4ba1b7dbf0470c9804e4a199b',
    '818e2bea2e11e826f9f09a0e21e90c5fe098b3ed5555761832d01723fa45f13f',
    'bd23f9a387f6722e74c3b327701c6cf5fcecfc3c2705de554834a11880bcb468',
    '8080f42402b7cc03c1d6d7186f4e1d1652e2f9c12eb72ed077a2490a9073af57',
]


# 在已审阅的原九段之后逐项核实实际执行、仅编译列名和独立 CI。None 表示原批没有列名清单。
AUTOSCALING_CHECKS = (
    ('go:recovery:admission', 7, 0, None, 52200920633,
         '71a91f68c169e6b8e5d7cb865a58d6910878eb0d220fb98800276acfd04eb9c1',
         'adcb8b6e2aaf0ded4147b6e6aaf1bf6079c32296715c20d4a98659ca0701331c'),
    ('go:recovery:inspect', 2, 0, None, 52250979320,
         '11757e0a021a3fabe551e7f945113ab3346731dc482cfe4267b7415f1d1ec40e',
         '48594dad218d87416de2a246c10a663740afc257caac33c5b71fab0c2fdea389'),
    ('go:runner:cpu-window', 5, 0, None, 52443183320,
         'ab3bf2107c4f51d09f0ee71f8e0c2421fd9b1a6f71c7a41e043a04e68ce8f0f7',
         'bb787daf010ca82be8c894cf97d45dff00ca5aac366a7c6a30f5c75048ff0371'),
    ('go:cpu:observation-and-authorization', 45, 42, 16, 52476089899,
         '2cbc41f98960c0d2646765de713add0f04d96957b7d942455a5981d4880dfbbd',
         '3ac817d7364fd9dc273e61d5e6bc758f829056a5825559f6dafedf83c4b89d74'),
)
# 原构建入口和完整非测试 Go 源码由两份签发树的逐文件复核确定。
AUTOSCALING_MODULE = ('82fc56c14658706b95883271f7bc059b48ca3a91c8413249cfdf1dc7a293297f',
                       '66f2e9ce367e08053a7ec3a13cce6ade426c9e9feafd85c778618762760e85ad')
AUTOSCALING_PROGRAMS = {
    'autoscaler-agent': ('linuxAgentELFSHA256', 'autoscaler-agent/cmd',
        'f4afb6f02454f107eccd4786eefbe989759188bd555a6150173c26456b2a303a',
        '90cfd813b53b23d1e8d2843d6b4a77a66bf4e6b57c503d4afc7abb2ea08dee3a'),
    'kube-scheduler': ('linuxSchedulerELFSHA256', 'autoscale-scheduler/cmd',
        'ca5fc56a32342475271ebcc72d82fae75fe767f1f7928d7f261e585f7af69fa6',
        'a4fa58b54b674a86a0986fd4299ed781d30e02abf70d6bce3853950ca937334a'),
}
# 四段原单中的测试、恢复和 Runner 程序，以及上代两个构建输出均无权充当本次生产 ELF。
AUTOSCALING_EXCLUDED_ELFS = (
    'b0e5cbf0c690cd5972b65f300a1421ce03f02242061c969e62a0bfba4065925d',  # 456dcf17 dsga-service-recovery
    'dd3054175cc8775647e01613ec7f26a0420f6dfdb01d4d5f4a5db1cfb32462bf',  # 456dcf17 recovery.test
    'bcc16ed97a26a5ac188fd08036bc99da7164a16ac96b09db9e8f3cd56ef7720c',  # bab08e99 dsga-service-recovery
    'b84b92e1c071fe7cbd6d6718d58da2895736cdf88a1c693feba53677300c08ec',  # bab08e99 recovery.test
    'be4ef773861102e0cebeb22a9e91131574232fded7c08cf4c5a405ebfdd4299d',  # 1aa378d3 runner
    'af0bef25ebe8d693ed62ff522b9ed616011cb60615e018ebb2e1c59a36cbdd01',  # 1aa378d3 runner.test
    '1e45072fa72a224d0311ea8b748e8a82916ed0423c51f0bdcd25138b5e18bb0e',  # 40cc7dde agent.test
    'b18439de55aae64c93b5fa892e1d5a0b903e6041f312cf898e4c7372228a69ee',  # 40cc7dde agentcmd.test
    'af5b2b14565cd0ba0a0344d59120210139be12b78db35644e0c382b526a8d1fa',  # 40cc7dde owner.test
    'e35714e22fd68a7f8aece692ef48aa5d98cf0370d2335f37a115b555a90b0f05',  # 40cc7dde reader.test
    'fa4fac1f309f6dd0f4219083cce201ee6d4cd51e262bfd79ac9fef213f4288b9',  # 40cc7dde runner.test
    'e902cfb56a36d017d6d1688220e2783e95f403733ce84684591c9b3b79bdc673',  # 40cc7dde scheduler.test
    'aa241ed3da08093a5f587191f08038373c9440d75be036023bbe8f7c67ca3329',  # 40cc7dde selection.test
    '0270df3c95bee1106c6d23fc943eecdfcc512b7bf09f6c750fa1cdc091e564ba',  # agent
    '1c1ab1e902b03e588b7b80a262668161cfd1336c57e8ad71667654af65cddfa5',  # scheduler
)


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


def verify_autoscaling_binaries(build):
    """复核受信构建回执中的生产程序与独立读回。两个镜像还须分别核对同一 ELF。"""
    from standard_release_profile import pinned
    programs = build.get('productionBinaries')
    require(isinstance(programs, dict) and programs.keys() == AUTOSCALING_PROGRAMS.keys(),
            'Expected both production binaries')
    builds, readbacks = set(), set()
    for name, (field, entrypoint, closure, dockerfile) in AUTOSCALING_PROGRAMS.items():
        row = programs[name]
        expected = dict(sourceCommit=build['sourceCommit'], sourceTree=build['sourceTree'],
                        sourceBundleSHA256=build['sourceBundleSHA256'], platform='linux/amd64',
                        goModSHA256=AUTOSCALING_MODULE[0], goSumSHA256=AUTOSCALING_MODULE[1],
                        package='github.com/neondatabase/autoscaling/' + entrypoint,
                        targetELF='usr/bin/' + name, filesSHA256=closure, dockerfileSHA256=dockerfile)
        require(isinstance(row, dict) and row.keys() == expected.keys() | {'elf', 'buildReceiptSHA256', 'readbackReceiptSHA256'}
                and all(row[k] == v for k, v in expected.items())
                and pinned(row['buildReceiptSHA256']) and pinned(row['readbackReceiptSHA256']),
                f'Unverified production source or receipts for {name}')
        builds.add(row['buildReceiptSHA256'])
        readbacks.add(row['readbackReceiptSHA256'])
        elf = row['elf']
        require(isinstance(elf, dict) and set(elf) == {'bytes', 'sha256', 'embedded', 'metadata'}
                and type(elf['bytes']) is int and elf['bytes'] > 0 and pinned(elf['embedded']) and pinned(elf['metadata'])
                and elf['sha256'] == build[field] and elf['sha256'] not in AUTOSCALING_EXCLUDED_ELFS,
                f'Invalid production ELF for {name}')
    require(builds.isdisjoint(readbacks), 'Build receipt cannot serve as its independent readback')


def verify_agent_increment(identity, build):
    from standard_release_profile import pinned
    commit, tree, parents = identity
    ref = AGENT_REFS['autoscaling']
    require(isinstance(build, dict), 'Missing Agent build')
    if tree == SCHEDULER_TREE:
        require(tree == ref['tree'] and parents == ref['orderedParents']
                and commit not in {c for c, _, _ in AUTOSCALING_LINE[1:]}
                and 'sourceIncrements' not in build and 'linuxSchedulerELFSHA256' not in build
                and 'productionBinaries' not in build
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
    changes = records.get('deltas')
    require(records.get('baseline') == baseline and records.get('releaseQualified') is False
            and isinstance(changes, list) and len(changes) == len(AUTOSCALING_BUNDLES) == 9 + len(AUTOSCALING_CHECKS)
            and all(isinstance(d, dict) for d in changes)
            and [(d.get('commit'), d.get('tree'), d.get('parent')) for d in changes] == AUTOSCALING_LINE[1:]
            and [d.get('bundleSHA256') for d in changes] == AUTOSCALING_BUNDLES
            and all(d.get('executedOnTree') is (i != 3) and pinned(d.get('testedTree'), 40)
                    and (d['testedTree'] == d['tree']) == (i != 3) for i, d in enumerate(changes))
            and changes[-1]['bundleSHA256'] == build.get('sourceBundleSHA256')
            and build.get('tested') == [d.get('scope') for d in changes],
            'Autoscaling source bundles or test scopes differ')
    for d, (scope, cases, subcases, listed, run, names, receipt) in zip(changes[9:], AUTOSCALING_CHECKS, strict=True):
        expected = dict(scope=scope, cases=cases, subcases=subcases, compiledOnly=listed, caseDigest=names,
                        ci=dict(run=run, success=10, sha256=receipt))
        require(expected.keys() <= d.keys() and agent_digest({k: d[k] for k in expected}) == agent_digest(expected),
                'Executed, listed-only or CI evidence differs')
    require(pinned(build.get('linuxAgentELFSHA256')) and pinned(build.get('linuxSchedulerELFSHA256'))
            and build['linuxAgentELFSHA256'] != build['linuxSchedulerELFSHA256'],
            'Expected two distinct Linux binaries')
    verify_autoscaling_binaries(build)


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
    if _carrier_required(args):
        autoscaler, provenance = install_scheduler_evidence(args, helper.base, root, lock, autoscaler, provenance)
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
    if _carrier_required(args):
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
    if _carrier_required(args):
        lock['qualifiedOwnerAgent'].update(agent_lineage)
    return {VALUES: values, GATEWAY_VALUES: gateway, AUTOSCALER_VALUES: autoscaler, PROVENANCE: provenance}


# 只认可已审阅的构建配方和忽略规则。固定的是文件对象，不限定提交、站点或仓库地址。
# 配方改变时须重新审查所有 COPY、跨阶段输入及测试目录边界。
_WEB_RECIPE = {
    'Dockerfile.web': 'cb0b41b551aff2222c6151bb791a952d2c636a11',
    '.dockerignore': '3100f2eb9d066ab3eee8d736aa3c4e3dcdfbe6db',
    'tools/build-args.mjs': '31f1995488d7f25e896cf1fc99199a79beccd450',
}
_WEB_SERVICE_LOCK = 'containers/services.lock.json'
_WEB_NGINX = 'charts/neon-control-plane/files/nginx.conf'
_WEB_RETAIN = (*_WEB_RECIPE, 'containers/builders.lock.json', '.github/workflows/ci.yml',
               '.github/workflows/dsga-control-artifacts.yml', _WEB_NGINX, _WEB_SERVICE_LOCK)
_WEB_IGNORE = 'Dockerfile.web.dockerignore'
_WEB_COPY = ('web/package.json', 'web/package-lock.json', 'web/index.html', 'web/tsconfig.json',
             'web/vite.config.ts', 'web/src/', 'web/public/', 'web/scripts/', _WEB_NGINX)


def _web_listing(raw):
    # 原始 ls-tree -rz 保留路径、类型及文件模式，不能把路径中的换行当成新的记录。
    require(type(raw) is bytes and raw.endswith(b'\0'), 'Incomplete Web Git listing')
    entries = {}
    for row in raw[:-1].split(b'\0'):
        meta, sep, name = row.partition(b'\t')
        path = name.decode('utf-8')
        require(sep and path not in entries and (path.startswith('web/') or path in _WEB_RETAIN)
                and all(part not in ('', '.', '..', '.git') for part in path.split('/'))
                and '\\' not in path and path.isprintable()
                and re.fullmatch(rb'100(?:644|755) blob [0-9a-f]{40}', meta) and meta[-40:] != b'0' * 40,
                'Unexpected Web Git entry or ignore override')
        entries[path] = meta.decode('ascii')
    require(all(entries.get(p) == '100644 blob ' + oid for p, oid in _WEB_RECIPE.items())
            and all(entries.get(p, '').startswith('100644 blob ') for p in _WEB_RETAIN),
            'Unreviewed Web recipe or missing retained input')
    return entries


def _retained_web_bytes(before, after, release, values):
    # 比对完整 Web 目录。即使当前配方没有复制，也不放过测试目录外的未知改动。
    old, new = _web_listing(before), _web_listing(after)
    changed = sorted(p for p in old.keys() | new.keys() if old.get(p) != new.get(p))
    for p in changed:
        require(p.startswith(('web/e2e/', 'web/tests/'))
                and all(t[p].startswith('100644 blob ') for t in (old, new) if p in t),
                'Changed retained Web or service input')

    def context(tree):
        files = {}
        for source in _WEB_COPY:
            group = {p: entry for p, entry in tree.items()
                     if (p.startswith(source) if source.endswith('/') else p == source)}
            require(group, 'Missing Web COPY source')
            files.update(group)
        return files

    copied = context(old)
    require(copied == context(new) and not set(changed).intersection(copied), 'Web build context changed')
    # 原镜像的构建提交可独立于控制面合并提交。沿用原发布锁，禁止把来源改签为候选提交。
    source = release['source']['workloadCommits']['web']
    image = release['workloadImages']['web']
    require(type(source) is str and re.fullmatch('[0-9a-f]{40}', source) and int(source, 16)
            and type(image) is str and image == values['web']['image']['reference']
            and published_reference(image, 'registry.invalid', 'dsga403-control-web') == image,
            'Retained Web image or source differs')

    def fingerprint(v):
        data = json.dumps(v, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n'
        return sha256(data.encode()).hexdigest()

    return dict(webSource=source, webImage=image, webInputSHA256=fingerprint(copied), webInputCount=len(copied),
                webRecipeSHA256=fingerprint({k: old[k] for k in _WEB_RETAIN}),
                webTestChanges=len(changed), serviceLock=old[_WEB_SERVICE_LOCK].split()[-1])


# 只读取父包已有、由原始 SHA256 锁定的同一组发布材料。后继包复开再验一次。
_WEB_RECORDS = ('control/integration.json', 'web/build.json', 'web/harbor.json',
                'web/tests.json', 'web/manifest.json')


def _web_publication(web, docs, pins):
    from standard_release_profile import pinned
    joined, build, harbor, tests, manifest = (docs[key] for key in _WEB_RECORDS)
    src, tree = web['webSource'], web['webTree']
    require(pinned(src, 40) and pinned(tree, 40)
            and joined['componentTreesMatchTestedSources'] is True
            and joined['webSource'] == build['commit'] == tests['source'] == harbor['source'] == src
            and joined['webTree'] == build['webTree'] == tests['webTree'] == harbor['webTree'] == tree
            and harbor['status'] == 'PUBLISHED_VERIFIED' and tests['status'] == 'PASS'
            and type(tests['tests']) is int and type(harbor['tests']) is int
            and tests['tests'] == harbor['tests'] > 0, 'Web publication is not the retained source')
    _web_manifest(web, build['web'], harbor['web'], manifest, pins)


def _web_manifest(web, built, row, manifest, pins):
    src = web['webSource']
    digest = 'sha256:' + pins['web/manifest.json']
    require(manifest['schemaVersion'] == 2 and manifest['layers']
            and row['config'] == manifest['config']['digest'] == built['config_id']
            and row['source_commit'] == src and row['digest'] == digest
            and row['staging_and_harbor_identical'] is True
            and row['blobs_verified'] == len({d['digest'] for d in [manifest['config'], *manifest['layers']]})
            and row['reference'].endswith('@' + digest)
            and published_reference(row['reference'], row['reference'].split('/', 1)[0],
                                    'dsga403-control-web') == web['webImage'], 'Web manifest or registry receipt differs')


# 一体化初始化版本把 Web 与 API 放在同一批构建和发布回执中。
_INIT_WEB_RECORDS = ('carriers/summary.json', 'control/build.json', 'control/harbor.json', 'web/manifest.json')
_INIT_WEB_RECIPE = 'docs/standard/releases/init-control.json'


def _init_web_publication(web, recipe, record, docs, pins):
    from standard_release_profile import pinned
    carriers, build, harbor, manifest = (docs[k] for k in _INIT_WEB_RECORDS)
    source = build['source']
    commit = web['webSource']
    require(recipe['apiVersion'] == 'neon-init-control-release-source/v1'
            and record['apiVersion'] == 'neon-init-control-release/v1'
            and record['sourceRecipeSHA256'] == sha256(encode(recipe)).hexdigest()
            and recipe['materialSHA256'] == pins['carriers/summary.json']
            and recipe['apiWebHarborSHA256'] == pins['control/harbor.json']
            and all(record['evidenceSHA256'].get(k) == v for k, v in pins.items())
            and carriers['status'] == 'VERIFIED_SIX_NATIVE_INIT_CARRIERS' and len(carriers['carriers']) == 6,
            'Init Web evidence or receipt linkage differs')
    require(pinned(commit, 40) and pinned(web['webTree'], 40) and build['status'] == 'BUILT_VERIFIED'
            and harbor['status'] == 'PUBLISHED_VERIFIED'
            and commit == recipe['control'] == record['control']['controlPlaneCommit']
            == record['control']['workloadCommits']['web'] == source['commit'] == build['commit'] == harbor['commit']
            and web['webImage'] == record['workloadImages']['web'] and source['web_tree'] == web['webTree']
            and source['tree'] == web['webSourceTree'] == record['control']['controlPlaneTree'] == harbor['tree']
            and source['control_chart_tree'] == record['control']['auditedControlChartTree'] == harbor['chart_tree']
            and pins['control/build.json'] == harbor['build_sha256'], 'Original init Web build differs')
    _web_manifest(web, build['images']['web'], harbor['images']['web'], manifest, pins)


# A changed console cannot inherit the parent's publication. Bind a separate
# immutable publication to both the Git COPY inputs and this release's API.
_WEB_BUILD_RECORDS = ('web/build.json', 'web/harbor.json', 'web/manifest.json',
                      'web/config.json', 'web/ci.json', 'web/assets.json')


def _console_ci(ci, commit):
    query, run = ci['query'], ci['run']
    jobs = [j for j in ci['jobs'] if j['name'] == 'TypeScript console']
    require(query == {'repo_full_name': 'william-lbn/control-plane', 'event': 'push', 'commit_sha': commit}
            and type(run['id']) is int and run['id'] > 0 and len(jobs) == 1 and jobs[0]['run_id'] == run['id']
            and all(x['status'] == 'completed' and x['conclusion'] == 'success' for x in (run, jobs[0])),
            'Missing or ambiguous Console CI for this commit')
    steps = jobs[0]['steps']
    previous = 0
    for name in ('Run npm ci --no-audit --fund=false', 'Run npm run format:check', 'Run npm test', 'Run npm run build'):
        hits = [s for s in steps if s['name'] == name]
        require(len(hits) == 1 and hits[0]['status'] == 'completed' and hits[0]['conclusion'] == 'success'
                and type(hits[0]['number']) is int and hits[0]['number'] > previous,
                'Console CI must install, format-check, test and build in order')
        previous = hits[0]['number']


def _console_release(web, docs, pins):
    """Use the same checks before writing the recipe and when reopening the final archive."""
    from standard_release_profile import pinned, digest as immutable
    build, harbor, manifest, config, ci, assets = (docs[k] for k in _WEB_BUILD_RECORDS)
    src = web['webSource']
    _console_ci(ci, src)
    require(pinned(src, 40) and pinned(web['webTree'], 40) and pinned(web['webSourceTree'], 40)
            and all(pinned(pins[k]) for k in _WEB_BUILD_RECORDS)
            and harbor['status'] == 'PUBLISHED_VERIFIED' and harbor['cluster_deployed'] is False
            and harbor['source'] == build['commit'] == src and harbor['buildSHA256'] == pins['web/build.json']
            and build['status'] == 'BUILT_VERIFIED' and build['ciSHA256'] == pins['web/ci.json']
            and all(build[k] == web[k] for k in ('webTree', 'webSourceTree', 'webInputSHA256',
                                                   'webInputCount', 'webRecipeSHA256', 'serviceLock')),
            'Console source, context or release evidence differs')
    require('index.html' in assets and any(k.startswith('assets/') and k.endswith('.js') for k in assets)
            and all(k.isprintable() and '\\' not in k and all(p and not p.startswith('.') for p in k.split('/'))
                    and pinned(v) for k, v in assets.items())
            and build['assetsSHA256'] == pins['web/assets.json'] == harbor['assetsSHA256']
            and build['entrySHA256'] == assets['index.html'], 'Console static files differ')
    spec = config['config']
    labels = spec['Labels']
    descriptors = [manifest['config'], *manifest['layers']]
    require(manifest['schemaVersion'] == 2 and manifest['mediaType'] == 'application/vnd.oci.image.manifest.v1+json'
            and len(manifest['layers']) >= 2
            and all(immutable(r['digest']) and type(r['size']) is int and r['size'] > 0 for r in descriptors)
            and manifest['config']['digest'] == 'sha256:' + pins['web/config.json']
            and config['os'] == 'linux' and config['architecture'] == 'amd64'
            and config['rootfs']['type'] == 'layers'
            and len(config['rootfs']['diff_ids']) == len(manifest['layers'])
            and all(immutable(h) for h in config['rootfs']['diff_ids'])
            and spec['User'] == '101:101' and spec['Entrypoint'] == ['nginx', '-g', 'daemon off;']
            and not spec.get('Cmd') and '8080/tcp' in spec['ExposedPorts']
            and labels['org.opencontainers.image.revision'] == src
            and labels['org.opencontainers.image.base.digest'] == build['baseDigest']
            and immutable(build['baseDigest']) and labels['io.neon.console.assets'] == pins['web/assets.json']
            and labels['io.neon.console.inputs'] == web['webInputSHA256'], 'Console image configuration differs')
    _web_manifest(web, build['web'], harbor['web'], manifest, pins)


def _independent_console(base, args, parent, values):
    """A producer may have a different Web subtree. Trust only its own COPY inputs."""
    from standard_release_profile import pinned
    source = parent['dualFlavorRelease']['source']
    old, producer = parent['controlPlaneCommit'], source['workloadCommits']['web']
    require(pinned(old, 40) and pinned(producer, 40) and old == source['controlPlaneCommit'],
            'Previous control or Console revision differs')
    repo = getattr(args, 'web_control', None) or args.control
    require(base.text(repo, 'rev-parse', producer + '^{commit}') == producer
            and base.text(args.control, 'rev-parse', old + '^{tree}') == source['controlPlaneTree'],
            'Missing previous source or parent tree')

    def listing(repository, revision):
        return base.git(repository, 'ls-tree', '-rz', '--full-tree', revision, '--', 'web', *_WEB_RETAIN, _WEB_IGNORE)

    raw = listing(repo, producer)
    produced, baseline = _web_listing(raw), _web_listing(listing(args.control, old))
    require(all(produced[p] == baseline[p] for p in _WEB_RETAIN),
            'Producer recipe, service lock or workflow changed')
    identity = _retained_web_bytes(raw, raw, parent['dualFlavorRelease'], values)
    builders = json.loads(base.git(repo, 'show', producer + ':containers/builders.lock.json'))
    nginx = base.git(repo, 'show', producer + ':' + _WEB_NGINX)
    identity.update(webTree=base.text(repo, 'rev-parse', producer + ':web'),
                    webSourceTree=base.text(repo, 'rev-parse', producer + '^{tree}'),
                    parentControlWebTree=base.text(args.control, 'rev-parse', old + ':web'),
                    runtime=builders['images']['web'], nginxSHA256=sha256(nginx).hexdigest())
    require(all(pinned(identity[k], 40) for k in ('webTree', 'webSourceTree', 'parentControlWebTree')),
            'Missing producer or parent Web tree')
    return identity


def _previous_console(root, base, args, approved, read):
    from standard_previous_console import open_previous
    parent, _ = read('source-lock.json', None)
    release = parent['dualFlavorRelease']
    values, _ = read('values.json', release['profileSHA256'][VALUES])
    web = _independent_console(base, args, parent, values)
    # Never use the two-receipt format to bypass an existing full publication.
    require(not any(name.endswith('/web/manifest.json') and web['webImage'].endswith('@sha256:' + checksum)
                    for name, checksum in release['evidenceSHA256'].items()), 'Use the full existing publication')
    return open_previous(root, parent, web, approved, read, _console_ci)


def _seal_previous_console(args, base, evidence, approved):
    def read(name, expected):
        original = {'source-lock.json': args.root / 'standard-source-lock.json', 'values.json': args.root / VALUES}
        key = 'previous-web/' + name
        evidence.read(key, original.get(name, args.foundations / key), expected)
        return document(evidence.directory / key, evidence.sums[key])

    return _previous_console(args.root, base, args, approved, read)


def _new_console(args, base, evidence, release, values, original, commit, tree, expected):
    from standard_release_profile import pinned
    require(pinned(expected), 'Pin the independent Web publication receipt')
    # A new image still has to start from an intact predecessor. Reopen that
    # evidence before any changes to the profile or workload references.
    approved = getattr(args, 'previous_web_harbor_sha256', None)
    if approved is None:
        parent = _previous_web(base, args.control, original, commit, release, values,
                               web_control=getattr(args, 'web_control', None), parent_only=True)
        prior = _retained_web_evidence(args.root, release, parent)
    else:
        prior = _seal_previous_console(args, base, evidence, approved)
        parent = prior['source']
    docs = {k: evidence.read(k, args.foundations / k, expected if k == 'web/harbor.json' else None)
            for k in _WEB_BUILD_RECORDS}
    registry = docs['web/harbor.json']['web']['reference'].split('/', 1)[0]
    api, _ = document(args.api / 'harbor/result.json', evidence.sums['api/harbor.json'])
    require(registry == api['images']['api']['reference'].split('/', 1)[0], 'Web and API registry differ')
    image = published_reference(docs['web/harbor.json']['web']['reference'], registry, 'dsga403-control-web')
    require(image != parent['webImage'], 'Do not rebind a retained image to a different commit')
    raw = base.git(args.control, 'ls-tree', '-rz', '--full-tree', commit, '--', 'web', *_WEB_RETAIN, _WEB_IGNORE)
    ident = {'source': {'workloadCommits': {'web': commit}}, 'workloadImages': {'web': image}}
    result = _retained_web_bytes(raw, raw, ident, {'web': {'image': {'reference': image}}})
    require(result['serviceLock'] == parent['serviceLock'], 'A Web publication cannot replace the service lock')
    root = base.text(args.control, 'rev-parse', commit + ':web')
    result.update(webTree=root, candidateWebTree=root, webSourceTree=tree)
    result['publication'] = dict(prefix='docs/standard/evidence/site-control-' + commit[:12] + '/',
                                 sha256={k: evidence.sums[k] for k in _WEB_BUILD_RECORDS})
    result['previousPublication'] = prior
    _console_release(result, docs, evidence.sums)
    builders = json.loads(base.git(args.control, 'show', commit + ':containers/builders.lock.json'))
    require(builders['images']['web'].endswith('@' + docs['web/build.json']['baseDigest']),
            'Web runtime does not match the source lock')
    release['source']['workloadCommits']['web'] = commit
    values['web']['image']['reference'] = release['workloadImages']['web'] = image
    return result


def _retained_web_evidence(root, release, web):
    # 旧站点可由多代控制面继承。按已签收的镜像摘要选择唯一一组，不能跨目录拼接。
    sums = release['evidenceSHA256']
    tail = 'web/manifest.json'
    paths = [path[:-len(tail)] for path, checksum in sums.items()
             if re.fullmatch(r'docs/standard/evidence/(?:control|init|site-control)-[0-9a-f]{12}/web/manifest\.json', path)
             and web['webImage'].endswith('@sha256:' + checksum)]
    require(len(paths) == 1, 'Missing or ambiguous retained Web publication')
    prefix = paths[0]
    if prefix.startswith('docs/standard/evidence/site-control-'):
        require(prefix == 'docs/standard/evidence/site-control-' + web['webSource'][:12] + '/'
                and all(prefix + k in sums for k in _WEB_BUILD_RECORDS), 'Missing Console evidence or wrong producer')
        pins = {k: sums[prefix + k] for k in _WEB_BUILD_RECORDS}
        docs = {k: document(root / (prefix + k), v)[0] for k, v in pins.items()}
        _console_release(web, docs, pins)
        return dict(prefix=prefix, sha256=pins)
    if prefix.startswith('docs/standard/evidence/init-'):
        require(all(prefix + k in sums for k in _INIT_WEB_RECORDS), 'Missing init Web evidence')
        pins = {k: sums[prefix + k] for k in _INIT_WEB_RECORDS}
        require(prefix == 'docs/standard/evidence/init-' + pins['carriers/summary.json'][:12] + '/',
                'Init carrier and Web publication directories differ')
        docs = {k: document(root / (prefix + k), v)[0] for k, v in pins.items()}
        recipe, raw = document(root / _INIT_WEB_RECIPE)
        record, data = document(root / (prefix + 'release.json'))
        require(raw == encode(recipe), 'Original init recipe encoding differs')
        _init_web_publication(web, recipe, record, docs, pins)
        return dict(prefix=prefix, sha256=pins, recipeSHA256=sha256(raw).hexdigest(),
                    releaseSHA256=sha256(data).hexdigest())
    require(all(prefix + key in sums for key in _WEB_RECORDS), 'Incomplete retained Web publication')
    pins = {key: sums[prefix + key] for key in _WEB_RECORDS}
    docs = {key: document(root / (prefix + key), checksum)[0] for key, checksum in pins.items()}
    _web_publication(web, docs, pins)
    require(prefix == 'docs/standard/evidence/control-' + docs['control/integration.json']['source'][:12] + '/',
            'Incorrect Web evidence namespace')
    return dict(prefix=prefix, sha256=pins)


def _previous_web(base, control, old_cp, commit, release, values, *, web_control=None, parent_only=False):
    """按真实的 Web 构建提交核对父包输入，随后只允许控制面中的测试变化。"""
    require(all(type(oid) is str and re.fullmatch('[0-9a-f]{40}', oid) and int(oid, 16)
                for oid in (old_cp, commit)) and base.text(control, 'rev-parse', 'HEAD') == commit,
            'Unexpected Web source revision')

    def listing(rev):
        return base.git(control, 'ls-tree', '-rz', '--full-tree', rev, '--', 'web', *_WEB_RETAIN, _WEB_IGNORE)

    if parent_only:
        commit = old_cp
    result = _retained_web_bytes(listing(old_cp), listing(commit), release, values)
    original, current = [base.text(control, 'rev-parse', rev + ':web') for rev in (old_cp, commit)]
    require(all(re.fullmatch('[0-9a-f]{40}', oid) and int(oid, 16) for oid in (original, current))
            and (original == current) == (result['webTestChanges'] == 0), 'Web tree and delta disagree')

    # 真实 Web 可能从独立仓库构建。用原包工作负载提交查 Git 对象，不取该仓库 HEAD。
    repo = control if web_control is None else web_control
    source = result['webSource']
    args = ('--', 'web', *_WEB_RECIPE, _WEB_IGNORE, 'containers/builders.lock.json', _WEB_NGINX)
    require(base.text(repo, 'rev-parse', source + '^{commit}') == source
            and base.text(repo, 'rev-parse', source + ':web') == original
            and base.git(repo, 'ls-tree', '-rz', '--full-tree', source, *args)
            == base.git(control, 'ls-tree', '-rz', '--full-tree', old_cp, *args),
            'Original Web producer and parent inputs differ')
    tree = base.text(repo, 'rev-parse', source + '^{tree}')
    require(re.fullmatch('[0-9a-f]{40}', tree) and int(tree, 16), 'Missing Web producer root')
    return dict(result, webSourceTree=tree, webTree=original, candidateWebTree=current)


def retained_web(base, control, old_cp, commit, release, values, *, web_control=None):
    return _previous_web(base, control, old_cp, commit, release, values, web_control=web_control)


# 控制面 SDK、宿主退役 SDK 和 Web 有各自的来源。任何一项的验收都不能代替另一项。
SDK_PROOF = 'inputs/control-sdk.json'
API_DOCKERFILE_SHA256 = 'cb653dc70d8045743c3798e3dcbb5f85990733aa862cd8934e14704338faf7a7'
API_RECORDS = ('api/build.json', 'api/harbor.json', 'api/manifest.json')


def sdk_delta(previous, candidate, old_mod, new_mod, old_sum, new_sum):
    """只允许原替换项换版并保留历史校验和。其他依赖变化需要独立评审。"""
    from standard_release_profile import pinned
    fields = {'module', 'replacementModule', 'version', 'sum', 'goModSum', 'git_commit', 'tree', 'zipSHA256'}
    for row in (previous, candidate):
        require(set(row) == fields and pinned(row['git_commit'], 40) and pinned(row['tree'], 40)
                and pinned(row['zipSHA256']) and re.fullmatch(r'v0\.0\.0-\d{14}-[0-9a-f]{12}', row['version'])
                and row['version'].endswith('-' + row['git_commit'][:12])
                and all(re.fullmatch(r'h1:[A-Za-z0-9+/]{43}=', row[k]) for k in ('sum', 'goModSum')),
                'Incomplete SDK provenance')
    unchanged = previous == candidate
    require(all(candidate[k] == previous[k] for k in ('module', 'replacementModule'))
            and (unchanged or candidate['git_commit'] != previous['git_commit']),
            'Unreviewed module or altered SDK metadata')
    prefix = 'replace {module} => {replacementModule} '.format(**previous).encode()
    old_line, new_line = [prefix + row['version'].encode() + b'\n' for row in (previous, candidate)]
    require(old_mod.splitlines(True).count(old_line) == 1
            and old_mod.replace(old_line, new_line, 1) == new_mod
            and new_mod.splitlines(True).count(new_line) == 1, 'Unexpected go.mod delta')

    def lines(row):
        key = '{replacementModule} {version}'.format(**row)
        return [(key + suffix + ' ' + row[field] + '\n').encode()
                for suffix, field in (('', 'sum'), ('/go.mod', 'goModSum'))]

    before, after = lines(previous), lines(candidate)
    original = old_sum.splitlines(True)
    require(all(original.count(line) == 1 for line in before)
            and (unchanged or not any(line.startswith(tuple(item.rsplit(b' ', 1)[0] + b' ' for item in after))
                                      for line in original)), 'Old or new SDK checksums ambiguous')
    # go.sum 的整体排序不是按 ASCII 排列版本号。只比较本次替换项的两个增量。
    require(b''.join(before) in old_sum and new_sum == old_sum.replace(
        b''.join(before), b''.join(before if unchanged else before + after), 1), 'Unexpected go.sum delta')
    return {'goModSHA256': sha256(new_mod).hexdigest(), 'goSumSHA256': sha256(new_sum).hexdigest()}


def sdk_archive(data, sdk, listing):
    """独立比对 Git 模块文件、实际 ZIP 和 Go h1。包内路径仅作字典键，不解压到磁盘。"""
    from base64 import b64encode
    import io
    import zipfile
    require(sha256(data).hexdigest() == sdk['zipSHA256'] and listing.endswith(b'\0'), 'SDK bytes differ')
    files = {}
    for record in listing[:-1].split(b'\0'):
        meta, path = record.split(b'\t', 1)
        mode, kind, oid = meta.decode('ascii').split()
        name = path.decode('utf-8')
        require(mode in ('100644', '100755') and kind == 'blob' and re.fullmatch('[0-9a-f]{40}', oid)
                and name not in files and not any(c in name for c in '\r\n\\')
                and not set(name.split('/')) & {'', '.', '..', 'vendor'}, 'Unexpected SDK Git layout')
        files[name] = oid
    nested = {p[:-len('go.mod')] for p in files if p.endswith('/go.mod')}
    prefix = '{replacementModule}@{version}/'.format(**sdk)
    wanted = {prefix + p: oid for p, oid in files.items() if not p.startswith(tuple(nested))}
    require(prefix + 'go.mod' in wanted and len(wanted) == len({k.casefold() for k in wanted}),
            'Missing or ambiguous SDK module')
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        rows = archive.infolist()
        require(len(rows) == len(wanted) and {r.filename for r in rows} == set(wanted)
                and sum(r.file_size for r in rows) <= 500 << 20, 'SDK archive inventory differs')
        checks = {}
        for entry in rows:
            require(entry.orig_filename == entry.filename and not entry.is_dir()
                    and (entry.external_attr >> 16) & 0o170000 in (0, 0o100000), 'Irregular SDK entry')
            raw = archive.read(entry)
            require(len(raw) == entry.file_size and migration_object_id('blob', raw) == wanted[entry.filename],
                    'SDK file differs from Git')
            if entry.filename == prefix + 'go.mod':
                require(raw.splitlines()[:1] == [('module ' + sdk['module']).encode()], 'SDK module differs')
            checks[entry.filename] = sha256(raw).hexdigest()

    def h1(entries):
        lines = ''.join(entries[k] + '  ' + k + '\n' for k in sorted(entries))
        return 'h1:' + b64encode(sha256(lines.encode()).digest()).decode('ascii')

    require(h1(checks) == sdk['sum'] and h1({'go.mod': checks[prefix + 'go.mod']}) == sdk['goModSum'],
            'SDK checksum differs from archive')
    return len(checks)


def sdk_programs(receipt, commit, tree, pins, hashes):
    """独立核验器须从最终 API 镜像中的两个 ELF 取证，不能借用先前的单独编译记录。"""
    from standard_release_profile import pinned
    sdk = receipt['sdk']
    require(set(receipt) == {'sdk', 'programs', 'controlCommit', 'controlTree', 'apiBuildSHA256',
                             'apiManifestSHA256', 'apiHarborSHA256', 'apiDockerfileSHA256',
                             'goModSHA256', 'goSumSHA256'}
            and receipt['controlCommit'] == commit and receipt['controlTree'] == tree
            and all(pinned(pins[k]) for k in API_RECORDS)
            and receipt['apiHarborSHA256'] == pins['api/harbor.json']
            and receipt['apiDockerfileSHA256'] == API_DOCKERFILE_SHA256
            and receipt['apiBuildSHA256'] == pins['api/build.json']
            and receipt['apiManifestSHA256'] == pins['api/manifest.json']
            and all(receipt[k] == v for k, v in hashes.items()), 'SDK receipt belongs to another build')
    programs = receipt['programs']
    require(set(programs) == {'control-api', 'control-worker'}
            and len({r['elfSHA256'] for r in programs.values()}) == 2, 'Missing or duplicate API binary')
    for name, binary in programs.items():
        require(pinned(binary['elfSHA256']) and binary == dict(
            elfSHA256=binary['elfSHA256'], command='./cmd/' + name, module=sdk['module'],
            replacementModule=sdk['replacementModule'], version=sdk['version'], sum=sdk['sum']),
            'SDK embedded in API differs')


def _api_recipe(data, entry):
    oid = migration_object_id('blob', data)
    require(entry == f'100644 blob {oid}\tDockerfile.api\0'.encode()
            and sha256(data).hexdigest() == API_DOCKERFILE_SHA256, 'Unreviewed Control API Dockerfile')


def _sdk_proof_required(same_dependencies, previous_image, manifest_sha):
    from standard_release_profile import pinned
    require(pinned(manifest_sha) and published_reference(
        previous_image, 'registry.invalid', 'dsga403-control-api') == previous_image, 'Unknown parent API image')
    return not same_dependencies or not previous_image.endswith('@sha256:' + manifest_sha)


def _api_publication(docs, pins, commit, tree, chart, site_commit):
    from standard_release_profile import pinned
    build, harbor, manifest = (docs[k] for k in API_RECORDS)
    row = harbor['images']['api']
    digest = 'sha256:' + pins['api/manifest.json']
    require(build['status'] == 'BUILT_VERIFIED' and harbor['status'] == 'PUBLISHED_VERIFIED'
            and harbor['cluster_deployed'] is False and harbor['build_sha256'] == pins['api/build.json']
            and harbor['commit'] == build['commit'] == commit
            and harbor['tree'] == build['source']['tree'] == tree
            and harbor['chart_tree'] == build['source']['control_chart_tree'] == chart
            and harbor['opt_in_helm_commit'] == site_commit and pinned(build['integration_tests_sha256'])
            and harbor['integration_tests_sha256'] == build['integration_tests_sha256']
            and manifest['schemaVersion'] == 2 and manifest['layers']
            and row['source_commit'] == commit and row['staging_and_harbor_identical'] is True
            and row['digest'] == digest and row['reference'].endswith('@' + digest)
            and row['config'] == manifest['config']['digest'] == build['images']['api']['config_id']
            and row['blobs_verified'] == len({d['digest'] for d in [manifest['config'], *manifest['layers']]}),
            'Control API build, Harbor or manifest differs')
    host = row['reference'].split('/', 1)[0]
    require(host and host.lower() != 'registry.invalid', 'Unpublished API image')
    return published_reference(row['reference'], host, 'dsga403-control-api')


def control_inputs(args, base, evidence, lock, values, original, commit, tree):
    from datetime import datetime, timezone
    from standard_release_profile import pinned
    control = args.control
    release = lock['dualFlavorRelease']
    approval = getattr(args, 'web_publication_sha256', None)
    if approval is None:
        require(getattr(args, 'previous_web_harbor_sha256', None) is None, 'A new Console approval is required')
        retained = retained_web(base, control, original, commit, release, values,
                                web_control=getattr(args, 'web_control', None))
        retained['publication'] = _retained_web_evidence(args.root, release, retained)
    else:
        retained = _new_console(args, base, evidence, release, values, original, commit, tree, approval)
    parent_image = release['workloadImages']['apiWorker']
    require(parent_image == values['api']['image']['reference'], 'Original API value differs')
    _api_recipe(base.git(control, 'show', commit + ':Dockerfile.api'),
                base.git(control, 'ls-tree', '-z', commit, '--', 'Dockerfile.api'))

    def dependencies(ref):
        result = []
        for path in ('api/go.mod', 'api/go.sum'):
            body = base.git(control, 'show', ref + ':' + path)
            oid = migration_object_id('blob', body)
            require(base.git(control, 'ls-tree', '-z', ref, '--', path)
                    == f'100644 blob {oid}\t{path}\0'.encode(), 'Control dependency file or mode differs')
            result.append(body)
        return tuple(result)

    before, after = dependencies(original), dependencies(commit)
    previous = release['source']['controlPlaneSDK']
    require(previous['git_commit'] == lock['controlPlaneSDKCommit'], 'Control SDK baseline mismatch')
    result = dict(web=retained, sdk=previous, previousSDKCommit=previous['git_commit'], previousAPIImage=parent_image,
                  controlTree=tree, goModSHA256=sha256(after[0]).hexdigest(), goSumSHA256=sha256(after[1]).hexdigest())
    if not _sdk_proof_required(before == after, parent_image, evidence.sums['api/manifest.json']):
        require(args.control_sdk_sha256 is None, 'Unused SDK proof')
        return result
    require(pinned(args.control_sdk_sha256) and args.autoscaling, 'Pin the independent SDK receipt and source')
    proof = evidence.read(SDK_PROOF, args.foundations / 'control-sdk.json', args.control_sdk_sha256)
    sdk = proof['sdk']
    hashes = sdk_delta(previous, sdk, before[0], after[0], before[1], after[1])
    sdk_programs(proof, commit, tree, evidence.sums, hashes)
    rev, repo = sdk['git_commit'], args.autoscaling
    stamp = int(base.text(repo, 'show', '-s', '--format=%ct', rev))
    expected = datetime.fromtimestamp(stamp, timezone.utc).strftime('v0.0.0-%Y%m%d%H%M%S-') + rev[:12]
    require(sdk['version'] == expected and base.text(repo, 'rev-parse', rev + '^{tree}') == sdk['tree']
            and base.text(repo, 'merge-base', previous['git_commit'], rev) == previous['git_commit']
            and base.text(repo, 'merge-base', rev, 'HEAD') == rev, 'SDK history differs')
    path = args.foundations / 'control-sdk.zip'
    require(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= 500 << 20,
            'Expected bounded SDK module ZIP')
    count = sdk_archive(path.read_bytes(), sdk, base.git(repo, 'ls-tree', '-r', '-z', rev))
    result.update(sdk=sdk, moduleFiles=count, receiptSHA256=args.control_sdk_sha256)
    lock['controlPlaneSDKCommit'] = rev
    release['source']['controlPlaneSDK'] = sdk
    return result


def verify_control_inputs(root, descriptor, expected, web_approval=None, *, base=None, args=None):
    lock, _ = document(root / 'standard-source-lock.json')
    release = lock['dualFlavorRelease']
    source, inputs = release['source'], descriptor['controlInputs']
    commit = descriptor['controlPlaneCommit']
    web, sdk = inputs['web'], inputs['sdk']
    values, _ = document(root / VALUES, release['profileSHA256'][VALUES])
    require(lock['controlRelease'] == descriptor and source['controlPlaneCommit'] == lock['controlPlaneCommit'] == commit
            and inputs['controlTree'] == source['controlPlaneTree'] and source['controlPlaneSDK'] == sdk
            and lock['controlPlaneSDKCommit'] == sdk['git_commit']
            and source['workloadCommits']['web'] == web['webSource']
            and web['webImage'] == values['web']['image']['reference'] == release['workloadImages']['web']
            and descriptor['workloadImages'] == release['workloadImages']
            and source['workloadCommits']['apiWorker'] == commit
            and source['auditedControlChartTree'] == descriptor['controlChartTree']
            and web['publication'] == _retained_web_evidence(root, release, web), 'Reopened Control source linkage differs')
    pins = descriptor['evidenceSHA256']
    prefix = 'docs/standard/evidence/site-control-' + commit[:12] + '/'
    approved = getattr(args, 'previous_web_harbor_sha256', None)
    previous = {k for k in pins if k.startswith('previous-web/')}
    if approved is not None:
        require(web_approval is not None and base is not None and
                previous == {'previous-web/' + k for k in ('source-lock.json', 'values.json', 'manifest.json',
                                                            'config.json', 'ci.json')}
                and descriptor['parentSourceLockSHA256'] == pins['previous-web/source-lock.json'],
                'Incomplete predecessor or wrong parent')

        def read(name, checksum):
            key = 'previous-web/' + name
            require(pins[key] == release['evidenceSHA256'][prefix + key]
                    and (checksum is None or checksum == pins[key]), 'Reopened predecessor differs')
            return document(root / (prefix + key), pins[key])

        prior = _previous_console(root, base, args, approved, read)
        require(prior == web['previousPublication'] and prior['source']['webImage'] != web['webImage']
                and prior['source']['serviceLock'] == web['serviceLock'], 'Unexpected previous Console binding')
    else:
        require(not previous, 'Unexpected independent predecessor')
    if web_approval is not None:
        require(web['webSource'] == commit and web['webSourceTree'] == inputs['controlTree']
                and web['publication']['prefix'] == prefix and web['publication']['sha256']['web/harbor.json'] == web_approval
                and all(web['publication']['sha256'][k] == pins[k] for k in _WEB_BUILD_RECORDS),
                'Reopened Console publication differs from approval')
    else:
        require('previousPublication' not in web, 'Unexpected Console replacement')
    docs = {}
    for key in API_RECORDS + (() if expected is None else (SDK_PROOF,)):
        require(release['evidenceSHA256'][prefix + key] == pins[key], 'API evidence inventory differs')
        docs[key], _ = document(root / (prefix + key), pins[key])
    ref = _api_publication(docs, pins, commit, inputs['controlTree'], descriptor['controlChartTree'],
                           descriptor['siteToolSource'])
    require(ref == values['api']['image']['reference'] == release['workloadImages']['apiWorker'],
            'Reopened API profile or image differs')
    needed = _sdk_proof_required(inputs['previousSDKCommit'] == sdk['git_commit'],
                                 inputs['previousAPIImage'], pins['api/manifest.json'])
    require(needed == (expected is not None), 'SDK proof decision differs')
    if not needed:
        require(SDK_PROOF not in pins and prefix + SDK_PROOF not in release['evidenceSHA256']
                and 'receiptSHA256' not in inputs, 'Unexpected SDK proof')
        return
    require(expected == pins[SDK_PROOF] == inputs['receiptSHA256'] and docs[SDK_PROOF]['sdk'] == sdk,
            'SDK receipt pin differs')
    sdk_programs(docs[SDK_PROOF], commit, inputs['controlTree'], pins,
                 {k: inputs[k] for k in ('goModSHA256', 'goSumSHA256')})


def pack(args):
    compact_approval = getattr(args, 'compact_compute_sha256', None)
    require(not args.prepare or compact_approval is None,
            'Compact promotion requires a previously frozen and tested qualification package')
    helper = load_packaging()
    base = helper.base
    helm = HERE.parent
    control = args.control
    commit = base.text(control, 'rev-parse', 'HEAD')
    args.verified_carrier = _carrier_inputs(args, base, commit)
    require(digest(args.base) == args.base_sha256, 'Base standard package SHA-256 differs')
    root = args.root = base.unpack(args.base, args.out)
    lock_path = root / 'standard-source-lock.json'
    lock, previous_lock = document(lock_path)
    release = lock['dualFlavorRelease']
    old_helm, old_cp = lock['helmCommit'], lock['controlPlaneCommit']
    if args.verified_carrier is not None:
        prior = args.verified_carrier[1]
        require(old_cp == prior['activeCommit'] and sha256(previous_lock).hexdigest() == prior['activeSourceLockSHA256']
                and digest(root / 'SHA256SUMS') == prior['activeInventorySHA256'],
                'Unpacked Control, source lock or inventory differs from the installed release')
    head = base.text(helm, 'rev-parse', 'HEAD')
    b8 = args.site_commit
    chart = base.text(control, 'rev-parse', 'HEAD:' + CONTROL_CHART)
    require(base.text(control, 'merge-base', old_cp, commit) == old_cp
            and base.text(helm, 'merge-base', old_helm, head) == old_helm
            and base.text(helm, 'merge-base', b8, head) == b8
            and not base.text(control, 'status', '--porcelain', '--untracked-files=no'), 'Unrelated or dirty integration inputs')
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
    inputs = control_inputs(args, base, evidence, lock, values, old_cp, commit, harbor['tree'])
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
    if _carrier_required(args):
        descriptor['schedulerPodProtectionRelease'] = lock['schedulerPodProtectionRelease']
    descriptor['controlInputs'] = inputs
    if args.verified_carrier is not None:
        descriptor['schedulerParentProof'] = dict(args.verified_carrier[1])
    _check_active_parent(descriptor, args.verified_carrier)
    if args.compute_sizing_sha256 is not None:
        from standard_compute_sizing import prepare
        descriptor['computeSizing'] = prepare(helm, root, base, evidence, args.foundations,
                                               args.compute_sizing_sha256, release, commit, harbor['tree'], api,
                                               control=control)
    requested_version = getattr(args, 'product_version', None)
    set_product_version(descriptor, requested_version)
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
    set_product_version(lock, requested_version)
    source_lock = encode(lock)
    lock_path.write_bytes(source_lock)
    verify_migration_seal(root, prepared_recipe, descriptor)
    verify_control_inputs(root, descriptor, args.control_sdk_sha256, getattr(args, "web_publication_sha256", None),
                          base=base, args=args)
    if args.compute_sizing_sha256 is not None:
        from standard_compute_sizing import fresh_catalog, canonical_sha
        projected = fresh_catalog(root / 'profiles/standard-site', 'runtime-catalog-template.json', {}, None)
        require(canonical_sha(projected) == descriptor['computeSizing']['catalogSHA256'],
                'Reopened compute sizing differs')
    verify_gateway_seal(root, descriptor)
    _check_active_parent(descriptor, args.verified_carrier, document(lock_path)[0])
    if _carrier_required(args):
        verify_scheduler_seal(root, descriptor['schedulerPodProtectionRelease'], descriptor)
        verify_agent_seal(root, descriptor, args.agent_native_sha256, args.agent_build_sha256)
        require(scheduler_source(base, args.autoscaling) == args.scheduler_source, 'Scheduler source changed')
    if compact_approval is not None:
        from standard_compute_promotion import prepare as promote_compact, verify_package
        # Reproduce the same source lock before adding the qualified profiles.
        manifest = args.foundations / 'compact-compute' / 'manifest.json'
        compact_binding = promote_compact(root, control, manifest, compact_approval)
        verify_package(root, compact_approval, compact_binding)
        source_lock = lock_path.read_bytes()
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
    if compact_approval is not None:
        verify_package(reopened, compact_approval, compact_binding)
    verify_migration_seal(reopened, prepared_recipe, descriptor)
    verify_control_inputs(reopened, descriptor, args.control_sdk_sha256, getattr(args, "web_publication_sha256", None),
                          base=base, args=args)
    if args.compute_sizing_sha256 is not None:
        from standard_compute_sizing import fresh_catalog, canonical_sha
        projected = fresh_catalog(reopened / 'profiles/standard-site', 'runtime-catalog-template.json', {}, None)
        require(canonical_sha(projected) == descriptor['computeSizing']['catalogSHA256'],
                'Reopened compute sizing differs')
    verify_gateway_seal(reopened, descriptor)
    _check_active_parent(descriptor, args.verified_carrier, document(reopened / 'standard-source-lock.json')[0])
    if _carrier_required(args):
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
    if compact_approval is not None:
        result['qualifiedComputeProfiles'] = {k:compact_binding[k] for k in
            ('apiVersion','manifestSHA256','poolSHA256','count','parentLockSHA256')}
    result.update(product_receipt(source_lock))
    (args.out / 'result.json').write_bytes(encode(result))
    print(encode(result).decode(), end='')


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    for field in ('base', 'control', 'api', 'branch', 'foundations', 'out'):
        cli.add_argument('--' + field, type=Path, required=True)
    cli.add_argument('--control-sdk-sha256', help='Approved receipt for the final API and Worker image')
    cli.add_argument('--compute-sizing-sha256', help='Independent approval of the reviewed ordinary compute matrix')
    cli.add_argument('--compact-compute-sha256', help='SHA-256 of the reviewed private first-birth manifest')
    cli.add_argument('--web-publication-sha256', help='Approved SHA-256 of foundations/web/harbor.json for a new Console')
    cli.add_argument('--previous-web-harbor-sha256',
                     help='Pin the previous paired publication for a complete Console replacement only')
    cli.add_argument('--web-control', type=Path, help='Repository containing the original Web build commit')
    cli.add_argument('--pilot', type=Path)
    cli.add_argument('--autoscaling', type=Path)
    cli.add_argument('--agent-native-sha256', help='Digest of independently verified r10 native evidence')
    cli.add_argument('--agent-build-sha256', help='Digest of independently verified Agent build evidence')
    cli.add_argument('--product-version', type=product_version, help='Product release label for prepare and pack')
    cli.add_argument('--base-sha256', required=True)
    cli.add_argument('--scheduler-carrier', type=Path,
                     help='Pinned direct successor used only for Scheduler provenance. The active package stays --base.')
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
