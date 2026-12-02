#!/usr/bin/env python3
"""对已安装站点的控制面升级做服务端预演，并保存原 release 与候选的精确范围。"""
import argparse
from base64 import b64decode
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess

import yaml

from standard_contract import atomic_json, lock_state, private_state, safe_path, verify_images
from standard_control_upgrade import candidate_values, control_changes, manifest_digest, require, site_images, validate_catalog


def run(args, *, cwd=None, timeout=45):
    command = subprocess.run(args, cwd=cwd, timeout=timeout, capture_output=True)
    if command.returncode:
        raise RuntimeError(f'{Path(args[0]).name} {args[1]} exited {command.returncode}')
    return command.stdout


def read(path):
    return json.loads(safe_path(path).read_bytes())


def digest(data):
    return sha256(data).hexdigest()


def preview(package, state, out, catalog_file=None):
    os.umask(0o077)
    config_file = safe_path(state / 'config' / 'site.json')
    config = read(config_file)
    install = private_state(state / 'install', readonly=True)
    entry = config['releases']['control']
    namespace, release = entry['namespace'], entry['release']
    package = safe_path(package)
    helm = str(package / 'bin' / 'helm')
    chart = package / 'control-plane-chart' / 'neon-control-plane'
    run(['sha256sum', '--check', '--strict', '--status', 'SHA256SUMS'], cwd=package)
    source = read(package / 'standard-source-lock.json')
    meta = yaml.safe_load((chart / 'Chart.yaml').read_bytes())
    requested_chart = meta['name'] + '-' + str(meta['version'])
    images = site_images(source, config['registry'], config['toolsImage'])
    os.environ['KUBECONFIG'] = str(safe_path(config['kubeconfig']))
    kube = ['kubectl', '--request-timeout=8s']
    scope = ['-n', namespace]
    release_scope = [release, *scope]
    receipt = read(install / 'receipt.json')
    require(receipt['status'] == 'installed' and receipt['site'] == config['name']
            and receipt['inputSHA256'] == digest(config_file.read_bytes()), 'Original installed site receipt differs')

    def snapshot():
        cluster = run(kube + ['get', 'ns', 'kube-system', '-o', 'jsonpath={.metadata.uid}']).decode()
        require(cluster == receipt['clusterUID'], 'Installed cluster identity changed')
        ns_uid = run(kube + ['get', 'ns', namespace, '-o', 'jsonpath={.metadata.uid}']).decode()
        history = json.loads(run([helm, 'history', *release_scope, '-o', 'json']))[-1]
        require(history['status'] == 'deployed', 'Expected a deployed original release')
        manifest = run([helm, 'get', 'manifest', *release_scope])
        values = json.loads(run([helm, 'get', 'values', *release_scope, '-o', 'json']))
        secret = json.loads(run(kube + scope + ['get', 'secret', values['dsga']['runtimeCatalogSecret'], '-o', 'json']))
        catalog = b64decode(secret['data']['catalog.json'], validate=True)
        return {'clusterUID': cluster, 'namespaceUID': ns_uid, 'namespace': namespace, 'release': release,
                'revision': int(history['revision']), 'chart': history['chart'], 'catalogUID': secret['metadata']['uid'],
                'catalogResourceVersion': secret['metadata']['resourceVersion'], 'catalogSHA256': digest(catalog),
                'manifestDigest': manifest_digest(manifest, namespace)}, manifest, values, catalog

    out = safe_path(out)
    with lock_state(install, readonly=True):
        original, previous, values, held_catalog = snapshot()
        require(not any(yaml.safe_load_all(run([helm, 'get', 'hooks', *release_scope]))), 'Control hooks require separate upgrade review')
        current_secret = values['dsga']['runtimeCatalogSecret']
        next_secret, next_hash = current_secret, original['catalogSHA256']
        candidate = safe_path(catalog_file).read_bytes() if catalog_file is not None else held_catalog
        def uid_for(kind, ns, name):
            return run(kube + ['-n', ns, 'get', kind, name, '-o', 'jsonpath={.metadata.uid}']).decode()
        validate_catalog(source, held_catalog, candidate, uid_for)
        next_hash = digest(candidate)
        if next_hash != original['catalogSHA256']:
            next_secret = 'neon-c1-runtime-' + next_hash[:24]
        wanted = candidate_values(values, images, next_secret)
        verified = verify_images(config, set(images.values()))
        require(set(verified) == set(images.values()), 'Registry did not verify each candidate image')
        # A new private directory prevents overwriting an earlier partial or complete preview.
        out.mkdir(mode=0o700, parents=False)
        private_state(out, readonly=True)
        candidate_path = atomic_json(out / 'candidate-values.private.json', wanted)
        proposed = json.loads(run([helm, 'upgrade', release, str(chart), *scope, '--reset-values', '-f',
                                   str(candidate_path), '--dry-run=server', '-o', 'json']))
        require(not proposed.get('hooks') and proposed['name'] == release and proposed['namespace'] == namespace
                and int(proposed['version']) == original['revision'] + 1, 'Unexpected server upgrade identity or hooks')
        rendered = proposed['manifest'].encode()
        diff = control_changes(previous, rendered, namespace, release, original['chart'], requested_chart, images,
                               current_secret, next_secret)
        again, _, live_values, _ = snapshot()
        require(again == original and live_values == values, 'Site changed during server-side preview')
        report = {'apiVersion': 'neon-control-upgrade-preview/v1', 'status': 'server-previewed',
                  'original': original, 'targetChart': requested_chart, 'targetRevision': int(proposed['version']),
                  'helmCommit': source['helmCommit'], 'controlPlaneCommit': source['controlPlaneCommit'],
                  'packageInventorySHA256': digest((package / 'SHA256SUMS').read_bytes()),
                  'candidateManifestDigest': manifest_digest(rendered, namespace),
                  'candidateValuesSHA256': digest(candidate_path.read_bytes()),
                  'candidateCatalog': {'name': next_secret, 'sha256': next_hash, 'changed': current_secret != next_secret},
                  'changes': diff, 'clusterChanged': False}
        atomic_json(out / 'preview.json', report)
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--package', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--site-operation', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--catalog-file', type=Path, help='已绑定到原站点的候选 Catalog；此动作只预演引用')
    args = parser.parse_args()
    result = preview(args.package, args.site_operation, args.out, args.catalog_file)
    print(json.dumps({'status': result['status'], 'originalRevision': result['original']['revision'],
                      'targetRevision': result['targetRevision'], 'objects': result['changes']['objects'],
                      'clusterChanged': False}))


if __name__ == '__main__':
    main()
