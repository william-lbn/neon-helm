"""Bind an existing Control package to a direct Scheduler carrier.

The installed package remains the authority for the Control API, SQL delta
and rollback. The independently pinned successor supplies Scheduler lineage.
"""
from copy import deepcopy
from hashlib import sha1, sha256
import io
import json
from pathlib import PurePosixPath
import re
import tarfile

from standard_release_profile import encode, pinned, require, require_document


LOCK = 'standard-source-lock.json'
SUMS = 'SHA256SUMS'
CONTROL = 'profiles/standard-site/values/control.json'
AUTOSCALER = 'profiles/standard-site/values/autoscaler.json'
PROVENANCE = 'profiles/standard-site/image-provenance.json'
CATALOG = 'profiles/standard-site/runtime-catalog-template.json'
SCHEDULER = 'dsga403-scheduler'
LIMIT = 128 << 20


def _sha(raw):
    return sha256(raw).hexdigest()


def _parse(raw):
    return json.loads(raw, object_pairs_hook=require_document)


def _inventory(raw, expected):
    """Hash every archive member without extraction or retaining binary assets."""
    require(type(raw) is bytes and 0 < len(raw) <= LIMIT and _sha(raw) == expected,
            'Unexpected standard package')
    members, files, saved = set(), {}, {}
    total = 0
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:gz') as archive:
        for member in archive:
            path = PurePosixPath(member.name)
            require(path.parts and path.parts[0] == 'neon-standard' and '..' not in path.parts
                    and path.as_posix() == member.name and '\\' not in member.name
                    and path not in members and len(members) < 4096 and not member.mode & 0o7000
                    and (member.isdir() or member.isfile() and not member.issparse()),
                    'Unexpected standard package member')
            members.add(path)
            if member.isdir():
                continue
            name = path.relative_to('neon-standard').as_posix()
            total += member.size
            require(name != '.' and 0 <= member.size <= LIMIT and total <= 4 * LIMIT,
                    'Standard package size limit')
            with archive.extractfile(member) as stream:
                if name in (LOCK, SUMS, CONTROL, AUTOSCALER, PROVENANCE) or name.endswith('/control-harbor.json'):
                    require(0 < member.size <= 8 << 20, 'Oversized package metadata')
                    saved[name] = stream.read()
                    checksum = _sha(saved[name])
                else:
                    digest = sha256()
                    while block := stream.read(1 << 20):
                        digest.update(block)
                    checksum = digest.hexdigest()
            if name != SUMS:
                files[name] = (checksum, member.mode)
    declared = {}
    for line in saved[SUMS].decode('utf-8').splitlines():
        checksum, sep, name = line.partition('  ')
        require(sep and pinned(checksum) and name not in declared, 'Invalid standard package checksums')
        declared[name] = checksum
    require(declared == {path: value[0] for path, value in files.items()}, 'Unverified standard package files')
    return files, saved


def _commit(raw, expected, tree, parent=None):
    require(type(raw) is bytes and 0 < len(raw) < 1 << 20 and pinned(expected, 40) and pinned(tree, 40)
            and sha1(b'commit %d\0' % len(raw) + raw, usedforsecurity=False).hexdigest() == expected,
            'Control commit bytes differ')
    headers, sep, _ = raw.partition(b'\n\n')
    rows = headers.splitlines()
    require(sep and rows[0] == b'tree ' + tree.encode('ascii')
            and len([k for k in rows if k.startswith(b'tree ')]) == 1
            and (parent is None or [k for k in rows if k.startswith(b'parent ')] ==
                 [b'parent ' + parent.encode('ascii')]), 'Unexpected Control root or parent set')


def _identity(lock, files, saved, commit, parent=None):
    release, descriptor = lock['dualFlavorRelease'], lock['controlRelease']
    source = release['source']
    head = lock['controlPlaneCommit']
    _commit(commit, head, source['controlPlaneTree'], parent)
    require(head == source['controlPlaneCommit'] == source['workloadCommits']['apiWorker']
            == descriptor['controlPlaneCommit'] and pinned(lock['helmCommit'], 40)
            and descriptor['apiVersion'] == 'neon-standard-qualified-site-control/v1'
            and _sha(encode(descriptor)) == release['manifestSHA256']
            and descriptor['controlChartTree'] == source['auditedControlChartTree']
            and pinned(descriptor['controlChartTree'], 40)
            and 'schedulerPodProtectionRelease' not in lock
            and all(files[name][0] == release['profileSHA256'][name]
                    for name in (CONTROL, CATALOG, AUTOSCALER, PROVENANCE)),
            'Unexpected source or profile in Scheduler lineage')
    control = _parse(saved[CONTROL])
    image = control['api']['image']['reference']
    require(image == descriptor['workloadImages']['apiWorker'] == release['workloadImages']['apiWorker']
            and re.fullmatch(r'registry\.invalid/neon/dsga403-control-api@sha256:[a-f0-9]{64}', image),
            'Control API and Worker image differs')
    receipts = [k for k in saved if re.fullmatch(
        r'docs/standard/evidence/[a-z0-9-]+-' + head[:12] + r'/control-harbor\.json', k)]
    require(len(receipts) == 1, 'Expected one original Control publication')
    path = receipts[0]
    publication = _parse(saved[path])
    manifest = path.removesuffix('control-harbor.json') + 'release.json'
    require(files[manifest][0] == release['manifestSHA256']
            and files[path][0] == release['evidenceSHA256'][path] == descriptor['evidenceSHA256']['control-harbor.json']
            and publication['status'] == 'PUBLISHED_VERIFIED' and publication['clusterWrites'] == 0
            and publication['sourceCommit'] == head and publication['sourceTree'] == source['controlPlaneTree']
            and publication['manifest'] == image.split('@')[1]
            and type(publication['verifiedDescriptors']) is int and publication['verifiedDescriptors'] > 0,
            'Control release publication does not match its source and image')
    # Older releases retained an earlier asset in dualFlavorRelease. Only
    # sharedPlatformRelease names the Scheduler actually selected in values.
    prior = lock['sharedPlatformRelease']['images']['scheduler']
    require(_parse(saved[AUTOSCALER])['images']['scheduler'] == prior['reference']
            and _parse(saved[PROVENANCE])['images'][SCHEDULER] == prior,
            'Scheduler and original platform profiles disagree')
    return control, path


def _same(left, right):
    # Preserve JSON types (e.g. false must not match the number zero).
    def canonical(value):
        return json.dumps(value, sort_keys=True, allow_nan=False, separators=(',', ':'))
    return canonical(left) == canonical(right)


def verify_direct_parent(active_archive, carrier_archive, *, scheduler_base, scheduler_lock, scheduler_sums,
                         active_commit, carrier_commit, active_sql_tree, carrier_sql_tree):
    """Verify both .tgz byte strings before using the carrier for Scheduler input only.

    Supply the issuer's three approved Scheduler digests. Commit bytes and
    migration subtree IDs come from the trusted Git reader at the two exact
    revisions, independently of the archive declarations.
    """
    require(all(pinned(x) for x in (scheduler_base, scheduler_lock, scheduler_sums)),
            'Missing independent Scheduler carrier anchors')
    new, current = _inventory(carrier_archive, scheduler_base)
    require(new[LOCK][0] == scheduler_lock and _sha(current[SUMS]) == scheduler_sums,
            'Scheduler carrier source lock or inventory differs')
    carrier = _parse(current[LOCK])
    desc = carrier['controlRelease']
    active_sha, active_lock = desc['parentArchiveSHA256'], desc['parentSourceLockSHA256']
    require(pinned(active_sha) and pinned(active_lock) and active_sha != scheduler_base,
            'Missing direct archive parent')
    old, prior = _inventory(active_archive, active_sha)
    require(old[LOCK][0] == active_lock, 'Wrong active source lock')
    active = _parse(prior[LOCK])
    first, second = active['controlPlaneCommit'], carrier['controlPlaneCommit']
    original, prior_publication = _identity(active, old, prior, active_commit)
    selected, publication = _identity(carrier, new, current, carrier_commit, first)
    require(pinned(active_sql_tree, 40) and active_sql_tree == carrier_sql_tree
            and desc['forwardMigrations'] == [] and desc['migrationFiles'] == [],
            'A Scheduler carrier must preserve all SQL scripts')

    active_image = original['api']['image']['reference']
    carrier_image = selected['api']['image']['reference']
    original['api']['image']['reference'] = carrier_image
    require(active_image != carrier_image and _same(original, selected),
            'Expected only a new API and Worker image in Control values')
    additional = set(new) - set(old)
    manifest = publication.removesuffix('control-harbor.json') + 'release.json'
    require(additional == {manifest, publication} and old.keys() <= new.keys()
            and {k for k in old if old[k] != new[k]} == {CONTROL, LOCK}
            and all(old[k][1] == new[k][1] for k in (CONTROL, LOCK))
            and _parse(current[publication])['base'] == active_image.split('@')[1]
            and desc['evidenceSHA256'] == {'control-harbor.json': new[publication][0]},
            'Scheduler carrier changed protected files or publication evidence')

    # Reconstruct the only allowed lock transition from the active source,
    # accounting for the new API identity without replacing old dependencies.
    expected = deepcopy(active)
    expected['controlPlaneCommit'] = second
    release = expected['dualFlavorRelease']
    change = expected['controlRelease']
    change.update(parentArchiveSHA256=active_sha, parentSourceLockSHA256=active_lock,
                  parentHelm=active['helmCommit'], controlPlaneCommit=second,
                  previousReleaseManifestSHA256=release['manifestSHA256'],
                  evidenceSHA256={'control-harbor.json': new[publication][0]})
    release['manifestSHA256'] = new[manifest][0]
    release['profileSHA256'][CONTROL] = new[CONTROL][0]
    release['evidenceSHA256'][publication] = new[publication][0]
    release['source'].update(controlPlaneCommit=second, controlPlaneTree=carrier['dualFlavorRelease']['source']['controlPlaneTree'])
    release['source']['workloadCommits']['apiWorker'] = second
    release['workloadImages']['apiWorker'] = change['workloadImages']['apiWorker'] = carrier_image
    require(_same(expected, carrier), 'Protected Scheduler or Control release identity changed')
    chart_root = 'control-plane-chart/neon-control-plane/'
    chart = {k[len(chart_root):]: v[0] for k, v in old.items() if k.startswith(chart_root)}
    require('Chart.yaml' in chart, 'Missing original Control Chart')
    chart_digest = _sha((json.dumps(chart, sort_keys=True, separators=(',', ':')) + '\n').encode())
    proof = dict(activeArchiveSHA256=active_sha, activeSourceLockSHA256=active_lock,
                 activeInventorySHA256=_sha(prior[SUMS]), activeCommit=first, activeAPIWorker=active_image,
                 carrierArchiveSHA256=scheduler_base, carrierSourceLockSHA256=scheduler_lock,
                 carrierInventorySHA256=scheduler_sums, carrierCommit=second, carrierAPIWorker=carrier_image,
                 controlChartTree=desc['controlChartTree'], chartSHA256=chart_digest, migrationsTree=active_sql_tree,
                 scheduler=active['sharedPlatformRelease']['images']['scheduler']['reference'],
                 originalAsset=active['dualFlavorRelease']['assets'][SCHEDULER]['reference'],
                 activePublicationSHA256=old[prior_publication][0], carrierPublicationSHA256=new[publication][0],
                 activeProfileSHA256=old[CONTROL][0], carrierProfileSHA256=new[CONTROL][0],
                 activeFiles=len(old), carrierFiles=len(new))
    return carrier, proof
