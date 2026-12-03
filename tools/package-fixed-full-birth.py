#!/usr/bin/env python3
"""Lock the fully qualified fixed-birth API/Worker and its exact pilot command."""
import argparse
import gzip
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import tarfile

PARENT = '97aae1bd7b26bd5eca180dc987b02120ffe1d5fb5a599450b63a333fa1548a65'
LOCK = '0e80b4b48c9b17177b6c155a11e6dc59e41554467fa36e962beb4be05cacde70'
HELM = '895459275b5221d67207df6073c6a0096bc5e57b'
CONTROL = '2e744747f475b802c6e316d4f94f2e8940a068d8'
WEB = 'registry.invalid/neon/dsga403-control-web@sha256:dcff4a0ad8c4a6953c6393d196fd553a87e0a60217aa3a8de9668d70ba9c60c8'
CATALOG = 'c29ded7cdda1f8f7cfd927ef91b542b3150760f8219fbf9a5ee6b1d1cc62145a'
VALUES = 'profiles/standard-site/values/control.json'
RECIPE = 'docs/standard/releases/fixed-full-birth.json'
HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('pack_fixed_parent', HERE / 'package-control-successor.py')
previous = importlib.util.module_from_spec(spec)
spec.loader.exec_module(previous)
base = previous.base


def h(raw):
    return sha256(raw).hexdigest()


def document(path):
    return json.loads(path.read_bytes())


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(data, sort_keys=True, indent=2) + '\n').encode())


def git(path, *cmd):
    return subprocess.check_output(['git', '-C', path, *cmd], stderr=subprocess.DEVNULL, text=True, timeout=30).strip()


def assemble(args):
    assert h(args.base.read_bytes()) == PARENT
    args.out.mkdir(parents=True)
    root = base.unpack(args.base, args.out)
    lock_path = root / 'standard-source-lock.json'
    lock = document(lock_path)
    assert h(lock_path.read_bytes()) == LOCK and lock['helmCommit'] == HELM and lock['controlPlaneCommit'] == CONTROL
    helm = HERE.parent
    helm_head = git(helm, 'rev-parse', 'HEAD')
    if args.prepare:
        assert helm_head == HELM
    else:
        assert git(helm, 'rev-parse', 'HEAD^') == HELM
        assert set(git(helm, 'diff', '--name-only', 'HEAD^', 'HEAD').splitlines()) == {'tools/package-fixed-full-birth.py', VALUES, RECIPE}
        base.export_changes(helm, HELM, root, managed_profiles=(VALUES,))
    ctl = args.control / 'control'
    images = args.control / 'images'
    pilot = images / 'pilot'
    rev, tree = [git(ctl, 'rev-parse', ref) for ref in ('HEAD', 'HEAD^{tree}')]
    chart = git(ctl, 'rev-parse', 'HEAD:charts/neon-control-plane')
    assert git(ctl, 'rev-parse', 'HEAD^') == CONTROL and not git(ctl, 'status', '--porcelain')
    assert chart == git(ctl, 'rev-parse', 'HEAD^:charts/neon-control-plane')
    assert git(ctl, 'rev-parse', 'HEAD:web') == git(ctl, 'rev-parse', 'HEAD^:web')
    assert git(ctl, 'rev-parse', 'HEAD:contracts') == git(ctl, 'rev-parse', 'HEAD^:contracts')
    dual = lock['dualFlavorRelease']
    assert dual['siteCatalogSHA256'] == CATALOG and dual['workloadImages']['web'] == WEB
    assert dual['source']['auditedControlChartTree'] == chart
    material = previous.Evidence(root / 'docs/standard/evidence' / ('control-fixed-' + rev[:12]))
    tests = material.read('control/real-http.json', args.control / 'test-receipt.json')
    y = material.read('api/build.json', images / 'build/result.json')
    a = material.read('api/harbor.json', images / 'harbor/result.json')
    manifest = material.read('api/manifest.json', images / 'harbor/api-manifest.json')
    digest = a['images']['api']['digest']
    ref = a['images']['api']['reference']
    assert tests['status'] == 'TESTED_FIXED_FULL_BIRTH' and tests['source'] == rev and tests['base'] == CONTROL
    assert list(tests['metadataPGLogsSHA256']) == ['17', '18'] and tests['fixtures']['publicSHA256'] == CATALOG
    assert len(tests['fixtures']['trials']) == 2 and all(len(z['cacheVectors']) >= 2 for z in tests['fixtures']['trials'])
    assert h((args.control / 'control.bundle').read_bytes()) == tests['sourceBundleSHA256']
    assert y['status'] == 'BUILT_VERIFIED' and a['status'] == 'PUBLISHED_VERIFIED' and y['commit'] == a['commit'] == rev
    assert y['source']['tree'] == a['tree'] == tree and y['source']['control_chart_tree'] == a['chart_tree'] == chart
    assert y['source']['api_tree'] == git(ctl, 'rev-parse', 'HEAD:api')
    assert a['build_sha256'] == material.sums['api/build.json']
    assert a['images']['api']['source_commit'] == rev and a['images']['api']['staging_and_harbor_identical']
    assert digest == 'sha256:' + material.sums['api/manifest.json'] and manifest['config']['digest'] == a['images']['api']['config']
    assert ref.endswith('/neon/dsga403-control-api@' + digest) and re.fullmatch('sha256:[0-9a-f]{64}', digest)
    published = 'registry.invalid/neon/dsga403-control-api@' + digest
    pilot_rev = git(pilot / 'control', 'rev-parse', 'HEAD')
    args.root = root
    args.pilot = pilot
    command = previous.pilot(material, args, {'pilot': pilot_rev}, rev, digest)
    recipe = {'apiVersion':'neon-fixed-birth-control/v1','parentArchiveSHA256':PARENT,'parentHelm':HELM,
              'control':rev,'controlTree':tree,'qualifiedComputePilot':pilot_rev,
              'workloads':{'apiWorker':published,'web':WEB,'pilot':command['image']},
              'cacheOnlyTransitionsPreserved':True,'testSHA256':material.sums['control/real-http.json']}
    values_path = root / VALUES
    assert h(values_path.read_bytes()) == dual['profileSHA256'][VALUES]
    values = document(values_path)
    assert values['api']['image']['reference'] == dual['workloadImages']['apiWorker']
    assert values['web']['image']['reference'] == WEB
    values['api']['image']['reference'] = published
    if args.prepare:
        write(helm / VALUES, values)
        write(helm / RECIPE, recipe)
        return
    assert document(root / RECIPE) == recipe and document(helm / VALUES) == values
    write(values_path, values)
    dual['profileSHA256'][VALUES] = h(values_path.read_bytes())
    dual['workloadImages']['apiWorker'] = published
    dual['source'].update(controlPlaneCommit=rev,controlPlaneTree=tree,workloadCommits={'apiWorker':rev,'web':CONTROL})
    desc = {'apiVersion':'neon-fixed-birth-control-release/v1','helmCommit':helm_head,
            'control':dual['source'],'workloadImages':dual['workloadImages'],'qualifiedComputePilot':command,
            'parentArchiveSHA256':PARENT,'parentSourceLockSHA256':LOCK,'priorControlManifestSHA256':dual['manifestSHA256'],
            'sourceRecipeSHA256':h((root / RECIPE).read_bytes()),'evidenceSHA256':material.sums}
    write(material.directory / 'release.json', desc)
    dual['manifestSHA256'] = h((material.directory / 'release.json').read_bytes())
    dual['evidenceSHA256'].update({(material.directory.relative_to(root)/name).as_posix():value for name,value in material.sums.items()})
    lock.update(helmCommit=helm_head,controlPlaneCommit=rev,controlRelease=desc,qualifiedComputePilot=command)
    write(lock_path,lock)
    sums = root / 'SHA256SUMS'
    files = sorted(f for f in root.rglob('*') if f.is_file() and f!=sums)
    sums.write_text(''.join(h(f.read_bytes())+'  '+f.relative_to(root).as_posix()+'\n' for f in files))
    base.verified_files(root)
    def norm(entry):
        entry.uid=entry.gid=entry.mtime=0
        entry.uname=entry.gname=''
        return entry
    archive = args.out / 'neon-standard.tgz'
    with archive.open('xb') as f, gzip.GzipFile(filename='',mode='wb',fileobj=f,mtime=0) as g, tarfile.open(fileobj=g,mode='w') as t:
        t.add(root,arcname='neon-standard',filter=norm)
    reopened = base.unpack(archive,args.out/'verify')
    assert h((reopened/'SHA256SUMS').read_bytes()) == h(sums.read_bytes())
    report={'status':'VERIFIED_STANDARD_FIXED_FULL_BIRTH','archive':str(archive),'sha256':h(archive.read_bytes()),
      'sourceLockSHA256':h(lock_path.read_bytes()),'inventorySHA256':h(sums.read_bytes()),'helm':helm_head,'control':rev,
      'controlTree':tree,'parent':PARENT,'members':len(files)+1,'catalog':CATALOG,'workloads':desc['workloadImages'],'pilot':command}
    write(args.out / 'result.json',report)
    print(json.dumps(report))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('base','control','out'):
        parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--prepare',action='store_true')
    assemble(parser.parse_args())
