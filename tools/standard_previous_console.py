"""Validate separately built Console predecessors during a full replacement.

The original source lock is immutable. Only consent to a new Console permits
this path. A different build context can never authorize retaining an image.
"""
import re
from hashlib import sha256

from standard_release_profile import digest, document, pinned, published_reference, require


def validate_publication(web, build, harbor, manifest, config, config_size, stage_sha):
    """Check the linked historical build, publication and raw OCI records."""
    source, tree = web['webSource'], web['webSourceTree']
    image = web['webImage']
    name = 'dsga403-control-web'
    published = harbor['image']
    host = published.partition('/')[0]
    staging = build['image'].partition('/')[0]
    require(pinned(source, 40) and pinned(tree, 40) and pinned(stage_sha)
            and source == build['source'] == harbor['source'] and tree == build['sourceTree'] == harbor['sourceTree']
            and harbor['stageReceiptSHA256'] == 'sha256:' + stage_sha
            and harbor['status'] == 'PUBLISHED_VERIFIED' and build['formalHarbor'] == 'pending'
            and build['installed228'] is False and harbor['installed228'] is False,
            'Web producer, publication or stage binding differs')
    require(host and staging and host not in ('registry.invalid', staging)
            and published_reference(published, host, name) == published_reference(build['image'], staging, name) == image
            and digest(harbor['manifest']) and image.endswith('@' + harbor['manifest'])
            and harbor['tag'] == published.partition('@')[0] + ':candidate-' + source[:16],
            'Previous Web publication is not the pinned image')
    assets = build['assets']
    require(isinstance(assets, dict) and 'index.html' in assets
            and any(path.startswith('assets/') and path.endswith('.js') for path in assets)
            and all(path and '\\' not in path and path.isprintable() and
                    all(s not in ('', '.', '..') for s in path.split('/')) and pinned(value)
                    for path, value in assets.items())
            and pinned(web['nginxSHA256']) and web['nginxSHA256'] == build['nginxSHA256']
            and build['baseReference'] == web['runtime'] and digest(web['runtime'].partition('@')[2])
            and digest(build['baseConfig']), 'Previous Web runtime or static files differ')
    require(type(manifest.get('schemaVersion')) is int and manifest['schemaVersion'] == 2
            and manifest['mediaType'] in ('application/vnd.oci.image.manifest.v1+json',
                                         'application/vnd.docker.distribution.manifest.v2+json')
            and 'artifactType' not in manifest and 'subject' not in manifest
            and type(manifest['layers']) is list and 1 < len(manifest['layers']) <= 128,
            'Expected a platform image manifest')
    descriptors = {}
    require(manifest['config']['mediaType'] in ('application/vnd.oci.image.config.v1+json',
                                                'application/vnd.docker.container.image.v1+json')
            and all(layer['mediaType'] in ('application/vnd.oci.image.layer.v1.tar',
                                           'application/vnd.oci.image.layer.v1.tar+gzip',
                                           'application/vnd.docker.image.rootfs.diff.tar.gzip')
                    for layer in manifest['layers']), 'Unknown Web config or layer type')
    for item in [manifest['config'], *manifest['layers']]:
        value, n = item['digest'], item['size']
        require(digest(value) and type(n) is int and n > 0 and descriptors.setdefault(value, n) == n
                and 'urls' not in item and 'data' not in item, 'Invalid Web descriptor')
    require(type(harbor['descriptors']) is int and len(descriptors) == harbor['descriptors']
            and type(config_size) is int and manifest['config']['size'] == config_size
            and manifest['config']['digest'] == harbor['config'] == build['imageConfig']
            and config['os'] == 'linux' and config['architecture'] == 'amd64'
            and config['rootfs']['type'] == 'layers' and type(config['rootfs']['diff_ids']) is list
            and len(config['rootfs']['diff_ids']) == len(manifest['layers'])
            and all(digest(h) for h in config['rootfs']['diff_ids']), 'Previous Web config or layers differ')
    spec = config['config']
    require(spec['User'] == '101:101' and spec['Entrypoint'] == ['nginx', '-g', 'daemon off;']
            and not spec.get('Cmd') and '8080/tcp' in spec['ExposedPorts']
            and spec['Labels']['org.opencontainers.image.revision'] == source,
            'Previous Web runtime identity differs')


def publication_pair(root, release, web, approved):
    """Discover a single content-bound pair. Never infer source from a directory name."""
    require(pinned(approved), 'Pin the previous Web publication')
    sums = release['evidenceSHA256']
    rows = []
    for name, checksum in sums.items():
        match = re.fullmatch(r'(docs/standard/evidence/[a-z0-9][a-z0-9-]*/web/)harbor\.json', name)
        if not match:
            continue
        prefix = match.group(1)
        published, _ = document(root / name, checksum)
        if not isinstance(published.get('manifest'), str) or not web['webImage'].endswith('@' + published['manifest']):
            continue
        require(checksum == approved and prefix + 'manifest.json' not in sums,
                'Conflicting source or existing full manifest')
        stage = sums[prefix + 'build.json']
        built, _ = document(root / (prefix + 'build.json'), stage)
        rows.append((prefix, built, published, stage))
    require(len(rows) == 1, 'Expected a unique locked Web predecessor')
    return rows[0]


def open_previous(root, parent, web, approved, read, ci_check):
    """Check against original bytes both while packaging and after extraction."""
    release = parent['dualFlavorRelease']
    require(web['webSource'] == release['source']['workloadCommits']['web']
            and web['webImage'] == release['workloadImages']['web'] == parent['controlRelease']['workloadImages']['web'],
            'Previous Web not selected by both release locks')
    prefix, build, published, stage = publication_pair(root, release, web, approved)
    digest_id = web['webImage'].partition('@sha256:')[2]
    require(pinned(digest_id) and digest(published['config']), 'Previous manifest or config pin')
    manifest, _ = read('manifest.json', digest_id)
    config, raw = read('config.json', published['config'][7:])
    validate_publication(web, build, published, manifest, config, len(raw), stage)
    ci, ci_bytes = read('ci.json', None)
    ci_check(ci, web['webSource'])
    run = ci['run']
    require(run['event'] == 'push' and run['head_sha'] == web['webSource']
            and run['path'] == '.github/workflows/ci.yml'
            and type(run['run_attempt']) is int and run['run_attempt'] > 0
            and len({j['id'] for j in ci['jobs']}) == len(ci['jobs'])
            and all(j['run_id'] == run['id'] and j['head_sha'] == run['head_sha']
                    and j['run_attempt'] == run['run_attempt'] for j in ci['jobs']),
            'Previous Console CI does not identify this build')
    return dict(prefix=prefix, buildSHA256=stage, publicationSHA256=approved,
                ciSHA256=sha256(ci_bytes).hexdigest(), ciRun=run['id'], ciAttempt=run['run_attempt'],
                manifestSHA256=digest_id, configSHA256=sha256(raw).hexdigest(), source=web)
