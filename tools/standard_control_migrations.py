"""Bind an API/Worker rollout to its sealed SQL delta and settled predecessor."""
from hashlib import sha256
import re

from standard_contract import private_state, safe_path
from standard_release_profile import document, encode, pinned, require


def versions(numbers):
    require(type(numbers) is list and all(type(n) is int and 0 < n <= 2147483647 for n in numbers)
            and numbers == sorted(set(numbers)), 'Expected ordered distinct Control migration versions')
    return numbers


def sql_index(descriptor):
    """Use the exact two evidence forms emitted by package-qualified-site-successor."""
    additions = versions(descriptor['forwardMigrations'])
    files = descriptor['migrationFiles']
    require(type(files) is list and len(additions) == len(files), 'Incomplete migration list')
    if not additions:
        checksum = descriptor.get('unchangedMigrationsSHA256')
        require(pinned(checksum), 'An empty delta requires the unchanged SQL inventory')
        return {'metadata/unchanged-migrations.json': checksum}
    require('unchangedMigrationsSHA256' not in descriptor, 'Ambiguous migration evidence')
    expected = {}
    for version, item in zip(additions, files):
        require(type(item) is dict and set(item) == {'version', 'path', 'sha256'}
                and type(item['version']) is int and item['version'] == version and pinned(item['sha256']),
                'Unexpected Control migration record')
        match = re.fullmatch(r'api/internal/control/migrations/(([0-9]+)_[a-z0-9_]+\.sql)', item['path'])
        require(match and int(match[2]) == version, 'Unbound Control migration path')
        expected['metadata/' + match[1]] = item['sha256']
    return expected


def _sealed(package, source):
    lock, raw = document(safe_path(package / 'standard-source-lock.json'))
    require(encode(lock) == encode(source), 'Control source changed during review')
    commit, release = lock['controlPlaneCommit'], lock['dualFlavorRelease']
    descriptor = lock.get('controlRelease')
    require(pinned(commit, 40) and type(descriptor) is dict
            and descriptor['apiVersion'] == 'neon-standard-qualified-site-control/v1'
            and descriptor['controlPlaneCommit'] == commit == release['source']['controlPlaneCommit']
            == release['source']['workloadCommits']['apiWorker']
            and descriptor['workloadImages']['apiWorker'] == release['workloadImages']['apiWorker']
            and pinned(descriptor['parentSourceLockSHA256']), 'Missing qualified Control migration source')
    prefix = 'docs/standard/evidence/site-control-' + commit[:12] + '/'
    manifest = safe_path(package / prefix / 'release.json')
    require(pinned(release['manifestSHA256']) and
            document(manifest, release['manifestSHA256'])[1] == encode(descriptor),
            'Control release differs from its sealed migration descriptor')
    expected = sql_index(descriptor)
    require(expected == {k: v for k, v in descriptor['evidenceSHA256'].items() if k.startswith('metadata/')}
            == {k[len(prefix):]: v for k, v in release['evidenceSHA256'].items()
                if k.startswith(prefix + 'metadata/')}, 'Control SQL inventory differs')
    unchanged = None
    if descriptor['forwardMigrations']:
        for key, checksum in expected.items():
            path = safe_path(package / prefix / key)
            require(path.is_file() and path.stat().st_size > 0 and sha256(path.read_bytes()).hexdigest() == checksum,
                    'Sealed Control SQL changed')
    else:
        name = 'metadata/unchanged-migrations.json'
        proof, _ = document(safe_path(package / prefix / name), expected[name])
        require(proof['apiVersion'] == 'neon-standard-unchanged-migrations/v1'
                and proof['controlPlaneCommit'] == commit and pinned(proof['parentTree'], 40)
                and proof['parentTree'] == proof['controlTree'], 'Unchanged SQL trees differ')
        unchanged = versions(proof['versions'])
    return descriptor, sha256(raw).hexdigest(), unchanged


def _previous(site, original):
    rev, name = original['revision'], original['release']
    root = site / 'control-upgrades'
    directory = safe_path(root / f'{name}-r{rev-1}-r{rev}')
    rolled = not safe_path(directory / 'receipt.json').exists()
    if rolled:
        directory = root / f'{name}-r{rev-2}-r{rev-1}'
        require(rev >= 3 and safe_path(directory / 'receipt.json').is_file(),
                'No settled Control migration baseline for this revision')
    journal = private_state(directory, readonly=True)
    previous, raw = document(safe_path(journal / 'receipt.json'))
    old = previous['original']
    require(previous['apiVersion'] == 'neon-control-upgrade/v1'
            and all(old[k] == original[k] for k in ('clusterUID', 'namespaceUID', 'namespace', 'release'))
            and old['revision'] == previous['previousRevision'] == previous['targetRevision'] - 1
            and previous['exit']['reference'], 'Original Control settlement differs')
    packages = previous['packages']
    if rolled:
        require(previous['stage'] == 'rollback-exit-recorded'
                and previous['targetRevision'] + 1 == rev == previous['rollback']['revision'],
                'Expected settled branch rollback')
        package, manifest, key = packages['original'], old['manifestDigest'], 'original'
        before = previous['originalMigrations']
    else:
        verified = previous['verified']
        require(previous['stage'] == 'maintenance-exit-recorded'
                and verified['revision'] == previous['targetRevision'] == rev,
                'Expected settled Control release')
        package = packages.get('effectiveControl', packages['candidate'])
        manifest, key, before = verified['manifestDigest'], 'candidate', verified['migrations']
    catalog = previous['catalogs'][key]
    require(manifest == original['manifestDigest'] and catalog['uid'] == original['catalogUID']
            and catalog['sha256'] == original['catalogSHA256'], 'Original release or Catalog changed')
    return package['sourceLockSHA256'], versions(before), sha256(raw).hexdigest()


def check_origin(parent, before, descriptor, unchanged):
    additions = versions(descriptor['forwardMigrations'])
    require(pinned(parent) and parent == descriptor['parentSourceLockSHA256'] and versions(before)
            and not set(before).intersection(additions)
            and (unchanged is None if additions else unchanged == before),
            'SQL delta does not start at the settled release')


def migration_review(package, source, site, original, changes):
    # The descriptor describes the original publication. It must not be replayed
    # on a later Catalog-only, Web-only or activation step using the same image.
    workloads = changes['workloads']
    if all(workloads[k]['previous'] == workloads[k]['candidate'] for k in ('api', 'worker')):
        return None
    descriptor, target, unchanged = _sealed(package, source)
    parent, before, receipt = _previous(site, original)
    check_origin(parent, before, descriptor, unchanged)
    return dict(sourceLockSHA256=target, parentSourceLockSHA256=parent, originalReceiptSHA256=receipt,
                originalMigrations=before, forwardMigrations=descriptor['forwardMigrations'])


def check_contract(review, preview, contract):
    require(encode(review) == encode(preview.get('migrationReview'))
            and versions(contract['forwardMigrations']) == (review['forwardMigrations'] if review else []),
            'Maintenance migration list differs from the reviewed release')
    if contract['forwardMigrations']:
        reference = contract['maintenance'].get('backupReference')
        require(type(reference) is str and reference.strip(), 'Missing metadata backup reference')


def check_baseline(review, packages, current):
    if review is not None:
        require(review['parentSourceLockSHA256'] == packages['original']['sourceLockSHA256']
                and review['sourceLockSHA256'] == packages['candidate']['sourceLockSHA256']
                and review['originalMigrations'] == versions(current),
                'Original metadata or effective Control package differs from the reviewed release')
