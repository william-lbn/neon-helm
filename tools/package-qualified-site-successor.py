"""Seal a qualified Control and B8 site release over the current standard archive."""

import argparse
import gzip
from hashlib import file_digest, sha256
import importlib.util
from pathlib import Path
import re
import tarfile

import yaml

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
CATALOG_ONLY_CHART_FILES = {'Chart.yaml', '.helmignore', 'README.md'}
CATALOG_ONLY_CHART_FIELDS = {'version', 'home', 'sources', 'maintainers', 'keywords'}


def digest(path):
    with path.open('rb') as source:
        return file_digest(source, 'sha256').hexdigest()


def load_packaging():
    spec = importlib.util.spec_from_file_location('site_base_packaging', HERE / 'package-control-successor.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def maintained_chart_tree(base, helm, control, vendor_tree):
    maintained = base.text(helm, 'rev-parse', 'HEAD:' + CONTROL_CHART)
    changes = set(base.text(helm, 'diff', '--no-renames', '--name-only', vendor_tree, maintained).splitlines())
    require(changes <= CATALOG_ONLY_CHART_FILES, 'Maintained Control Chart changes the release inputs')
    if 'Chart.yaml' in changes:
        def effective_metadata(repo):
            chart = yaml.safe_load(base.git(repo, 'show', 'HEAD:' + CONTROL_CHART + '/Chart.yaml'))
            return {key: value for key, value in chart.items() if key not in CATALOG_ONLY_CHART_FIELDS}

        require(effective_metadata(control) == effective_metadata(helm), 'Maintained Control Chart changes vendor metadata')
    return maintained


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


def migration_delta(git, control, original, commit, evidence):
    delta = git.text(control, 'diff', '--name-status', original, commit, '--', MIGRATIONS)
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


def foundation_profiles(args, helper, root, evidence, lock, control, values):
    release = lock['dualFlavorRelease']
    hashes, assets = release['profileSHA256'], release['assets']
    gateway, _ = document(root / GATEWAY_VALUES, hashes.get(GATEWAY_VALUES))
    autoscaler, _ = document(root / AUTOSCALER_VALUES, hashes[AUTOSCALER_VALUES])
    provenance, _ = document(root / PROVENANCE, hashes[PROVENANCE])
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

    repo = 'neon-compute-management-gateway'
    publication = evidence.read('foundations/gateway-harbor.json', args.foundations / 'gateway-harbor.json')[repo]
    site = evidence.read('foundations/gateway-field.json', args.foundations / 'gateway-field.json')
    current = publication['source_commit']
    require(publication['status'] == 'PUBLISHED_VERIFIED' and site['image'] == publication['image'] and site['release'] == repo
            and helper.base.text(control, 'rev-parse', current + '^{tree}') == publication['source_tree']
            and helper.base.text(control, 'merge-base', 'HEAD', current) == current and gateway['dsga']['enabled'] and gateway['dsga']['pki']['enabled']
            and gateway['dsga']['pki']['agentCASecret'] == autoscaler['dsga']['agent']['managementCASecret'],
            'Selected gateway image, maintenance source or private trust projection differs')
    ref = publication['image']
    gateway_pin = published_reference(ref, ref.split('/', 1)[0], repo)
    asset = {'reference': gateway_pin, 'sourceCommit': current, 'sourceTree': publication['source_tree'],
             'baseManifest': publication['base_manifest'], 'config': publication['config'],
             'elfSHA256': publication['elf']['opt/neon-control/compute-gateway'], 'chartVersion': site['chartVersion']}
    assets[repo] = provenance['images'][repo] = asset
    gateway['image']['reference'] = gateway_pin
    gateway['service'] = {'type': 'ClusterIP'}
    gateway_material = {'asset': asset, 'chart': 'charts/compute-management-gateway',
                        'chartTree': helper.base.text(HERE.parent, 'rev-parse', 'HEAD:charts/compute-management-gateway'),
                        'clientCASecret': gateway['dsga']['pki']['agentCASecret'], 'listeners': [8443, 8444]}
    lock['managementGateway'] = gateway_material
    lock['qualifiedOwnerAgent'] = {'apiVersion': 'neon-standard-owner-agent-successor/v1', 'asset': upgraded,
                                  'reference': agent_pin, 'source': upgraded['sourceCommit'], 'sourceParent': upgraded['sourceParent'],
                                  'tree': upgraded['sourceTree'], 'harborSHA256': evidence.sums['foundations/agent-harbor.json']}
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
    maintained_chart = maintained_chart_tree(base, helm, control, chart)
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
    versions = [row['version'] for row in migrations]
    descriptor = {'apiVersion': 'neon-standard-qualified-site-control/v1', 'parentArchiveSHA256': args.base_sha256,
                  'parentSourceLockSHA256': sha256(previous_lock).hexdigest(), 'parentHelm': old_helm,
                  'siteToolSource': b8, 'controlPlaneCommit': commit, 'controlChartTree': chart,
                  'maintainedControlChartTree': maintained_chart,
                  'workloadImages': workloads, 'branchRuntimeSource': branch_source, 'branchServicesDefault': 'dormant',
                  'forwardMigrations': versions, 'migrationFiles': migrations, 'managementGateway': lock['managementGateway'],
                  'ownerAgent': lock['qualifiedOwnerAgent']}
    if args.prepare:
        for name, content in profiles.items():
            (helm / name).write_bytes(encode(content))
        (helm / RECIPE).write_bytes(encode(descriptor))
        return

    require(not base.text(helm, 'status', '--porcelain', '--untracked-files=no'), 'Maintained Helm source differs')
    base.export_changes(helm, old_helm, root, managed_profiles=tuple(profiles))
    require(document(root / RECIPE)[0] == descriptor, 'Frozen release recipe differs')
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
    lock_path.write_bytes(encode(lock))
    inventory = root / 'SHA256SUMS'
    files = sorted(p for p in root.rglob('*') if p.is_file() and p != inventory)
    inventory.write_text(''.join(f'{digest(p)}  {p.relative_to(root).as_posix()}\n' for p in files))
    base.verified_files(root)

    def normalize(member):
        member.uid = member.gid = member.mtime = 0
        member.uname = member.gname = ''
        return member

    archive = args.out / 'neon-standard.tgz'
    with archive.open('xb') as raw, gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as stream:
        with tarfile.open(fileobj=stream, mode='w') as tar:
            tar.add(root, arcname='neon-standard', filter=normalize)
    reopened = base.unpack(archive, args.out / 'verify')
    require(digest(reopened / 'SHA256SUMS') == digest(inventory), 'Reopened standard inventory differs')
    result = {'status': 'VERIFIED_STANDARD_QUALIFIED_SITE_CONTROL', 'archive': str(archive), 'sha256': digest(archive),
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
    cli.add_argument('--base-sha256', required=True)
    cli.add_argument('--site-commit', required=True)
    cli.add_argument('--prepare', action='store_true')
    args = cli.parse_args()
    if not args.prepare and not args.pilot:
        cli.error('Provide the matching Pilot release before freezing the archive')
    pack(args)
