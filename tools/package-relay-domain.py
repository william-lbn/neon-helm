#!/usr/bin/env python3
"""Assemble a standard Control release with retained catalogs and optional branch relays."""

import argparse
import gzip
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tarfile


ARCHIVE = '8c6c9a1017a7079f39ed5e17c58cb8b51a0e10306503a1b9f68c04ca130389c5'
LOCK = 'fa2bdbdcec6bb2c96caf47417724f445fa265c37eac113b16cdd5bcfd24a57c8'
CATALOG = 'c29ded7cdda1f8f7cfd927ef91b542b3150760f8219fbf9a5ee6b1d1cc62145a'
HELM_BASE = '93b55c4756bfb9ab17b1b0a8045db505fd595682'
HELM_TOOLS = '238ab50b30eba548f3fd02560cdb16b465fb81a8'
CONTROL_BASE = 'ca3c4c6560a1ab1d9732795d913e523d50eb7c7d'
CONTROL = 'c681b37e062aad4055928dbce09b05d9d9b1a721'
CHART = '61d0161b4afeeeb25bd52e92190b09976abd3cf4'
PUBLISHED = 'sha256:c809bb399f18a6c9cf8228c02471fcb936075df334bfd8fdc7fe9cb5791733df'
VALUES = 'profiles/standard-site/values/control.json'
RECIPE = 'docs/standard/releases/branch-relay-site-domain.json'
CHART_SRC = 'charts/neon-control-plane'


def checksum(path):
    return sha256(path.read_bytes()).hexdigest()


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], text=True, timeout=30).strip()


def put(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(doc, sort_keys=True, indent=2) + '\n').encode())


def jsonfile(path):
    return json.loads(path.read_bytes())


def load_tools(tools):
    sys.path.insert(0, str(tools))
    spec = importlib.util.spec_from_file_location('control_release_tools', tools / 'package-control-successor.py')
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    return helper


def pack(args):
    assert checksum(args.base) == ARCHIVE
    assert git(args.control, 'rev-parse', 'HEAD') == CONTROL
    assert git(args.control, 'merge-base', CONTROL_BASE, CONTROL) == CONTROL_BASE
    assert git(args.control, 'rev-parse', 'HEAD:' + CHART_SRC) == CHART
    assert git(args.helm, 'merge-base', HELM_BASE, HELM_TOOLS) == HELM_BASE
    assert git(args.helm, 'rev-parse', 'HEAD:' + CHART_SRC) == CHART
    pilot_dir = args.images / 'pilot'
    args.pilot = pilot_dir
    args.out.mkdir(parents=True)
    helper = load_tools(args.original / 'tools')
    root = args.root = helper.base.unpack(args.base, args.out)
    lock_path = root / 'standard-source-lock.json'
    assert checksum(lock_path) == LOCK
    lock = jsonfile(lock_path)
    dual = lock['dualFlavorRelease']
    assert lock['helmCommit'] == HELM_BASE and lock['controlPlaneCommit'] == CONTROL_BASE
    assert dual['siteCatalogSHA256'] == CATALOG
    assert git(args.control, 'rev-parse', 'HEAD:web') == git(args.control, 'rev-parse', f'{CONTROL_BASE}:web')
    code = git(args.helm, 'rev-parse', 'HEAD')
    if not args.prepare:
        assert git(args.helm, 'merge-base', HELM_TOOLS, code) == HELM_TOOLS
        assert not git(args.helm, 'status', '--porcelain')
        allowed = {'tools/package-relay-domain.py', VALUES, RECIPE}
        changed = set(git(args.helm, 'diff', '--name-only', HELM_TOOLS, code).splitlines())
        assert allowed <= changed and all(x in allowed or x.startswith(CHART_SRC + '/') for x in changed)
        helper.base.export_changes(args.helm, HELM_BASE, root, managed_profiles=(VALUES,))
    material = helper.Evidence(root / 'docs/standard/evidence' / ('branch-relay-' + CONTROL[:12]))
    tested = material.read('tests/r15-integration.json', args.tests)
    assert tested['status'] == 'B8_R15_DNS_AND_BINDING_INTEGRATED_TESTED_118'
    assert tested['control']['head'] == CONTROL and tested['helm']['head'] == HELM_TOOLS
    a = material.read('api/build.json', args.images / 'build/result.json')
    h = material.read('api/harbor.json', args.images / 'harbor/result.json')
    assert a['status'] == 'BUILT_VERIFIED' and h['status'] == 'PUBLISHED_VERIFIED'
    assert a['commit'] == h['commit'] == CONTROL and h['build_sha256'] == material.sums['api/build.json']
    assert a['source']['control_chart_tree'] == h['chart_tree'] == CHART
    assert h['images']['api']['digest'] == PUBLISHED
    api = helper.image(material, 'api', args.images, h['images']['api'], a['images']['api'], CONTROL)
    web = dual['workloadImages']['web']
    values_path = root / VALUES
    assert checksum(values_path) == dual['profileSHA256'][VALUES]
    values = jsonfile(values_path)
    assert values['api']['image']['reference'] == dual['workloadImages']['apiWorker']
    assert values['web']['image']['reference'] == web
    assert not values['managedAuth']['enabled'] and not values['dataAPI']['enabled']
    values['api']['image']['reference'] = api
    pilot_revision = git(pilot_dir / 'control','rev-parse','HEAD')
    command = helper.pilot(material, args, {'pilot': pilot_revision}, CONTROL, PUBLISHED)
    recipe = {'apiVersion':'neon-branch-relay-site-domain/v1','parentArchiveSHA256':ARCHIVE,'parentSourceLockSHA256':LOCK,
              'parentHelm':HELM_BASE,'qualifiedToolSource':HELM_TOOLS,'control':CONTROL,'controlChartTree':CHART,
              'workloads':{'apiWorker':api,'web':web,'pilot':command['image']},'testsSHA256':material.sums['tests/r15-integration.json'],
              'automaticServiceEnablement':False}
    if args.prepare:
        put(args.helm / VALUES, values)
        put(args.helm / RECIPE, recipe)
        return
    assert recipe == jsonfile(root / RECIPE) and values == jsonfile(args.helm / VALUES)
    helper.base.chart(args.control, CHART_SRC, root / 'control-plane-chart/neon-control-plane')
    put(values_path, values)
    dual['profileSHA256'][VALUES] = checksum(values_path)
    dual['workloadImages']['apiWorker'] = api
    source = dual['source']
    source.update(controlPlaneCommit=CONTROL,controlPlaneTree=a['source']['tree'],auditedControlChartTree=CHART)
    source['workloadCommits']['apiWorker'] = CONTROL
    release = dict(recipe,helmCommit=code,qualifiedComputePilot=command,controlSource=source,
                   priorReleaseManifestSHA256=dual['manifestSHA256'],evidenceSHA256=material.sums)
    put(material.directory / 'release.json', release)
    dual['manifestSHA256'] = checksum(material.directory / 'release.json')
    dual['evidenceSHA256'].update({(material.directory.relative_to(root) / k).as_posix():v for k,v in material.sums.items()})
    lock.update(helmCommit=code, controlPlaneCommit=CONTROL, controlRelease=release, qualifiedComputePilot=command)
    put(lock_path, lock)
    sums = root / 'SHA256SUMS'
    files = sorted(x for x in root.rglob('*') if x.is_file() and x != sums)
    sums.write_text(''.join(f'{checksum(x)}  {x.relative_to(root).as_posix()}\n' for x in files), encoding='utf-8')
    helper.base.verified_files(root)
    def normalized(member):
        member.uid = member.gid = member.mtime = 0
        member.uname = member.gname = ''
        return member
    archive = args.out / 'neon-standard.tgz'
    with archive.open('xb') as output, gzip.GzipFile(filename='', mode='wb', fileobj=output, mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode='w') as tar:
            tar.add(root, arcname='neon-standard', filter=normalized)
    proof = helper.base.unpack(archive, args.out / 'verify')
    assert checksum(proof / 'SHA256SUMS') == checksum(sums)
    result = {'status':'VERIFIED_STANDARD_RELAY_DOMAIN','archive':str(archive),'sha256':checksum(archive),
              'helm':code,'control':CONTROL,'catalog':CATALOG,'sourceLockSHA256':checksum(lock_path),
              'inventorySHA256':checksum(sums),'members':len(files)+1,'workloads':recipe['workloads']}
    put(args.out / 'result.json', result)
    print(json.dumps(result))


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    for arg in ('base','original','helm','control','images','out','tests'):
        cli.add_argument('--'+arg, required=True, type=Path)
    cli.add_argument('--prepare', action='store_true')
    pack(cli.parse_args())
