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
from standard_branch_activation import branch_binding, checked_branch_changes, packaged_branch_images, relay_values
from standard_console_activation import activation_values, certificate_binding, checked_changes, login_binding
from standard_control_upgrade import candidate_values, foundation_bindings, installed_images, manifest_digest, require, role_deployment_name, site_images, sizing_review
from standard_control_upgrade import sizing_pool
from standard_control_migrations import migration_review
from standard_existing_bindings import check_site_wiring, confirm_held, retained_hosts, validate_catalog


def run(args, *, cwd=None, timeout=45):
    command = subprocess.run(args, cwd=cwd, timeout=timeout, capture_output=True)
    if command.returncode:
        raise RuntimeError(f'{Path(args[0]).name} {args[1]} exited {command.returncode}')
    return command.stdout


def read(path):
    return json.loads(safe_path(path).read_bytes())


def digest(data):
    return sha256(data).hexdigest()


def preview(package, state, out, catalog_file=None, installed_package=None, foundations=None, console_state=None,
            *, enable_pitr=False, branch_state=None, branch_target=None, sizing=None):
    os.umask(0o077)
    config_file = safe_path(state / 'config' / 'site.json')
    config = read(config_file)
    install = private_state(state / 'install', readonly=True)
    entry = config['releases']['control']
    namespace, release = entry['namespace'], entry['release']
    package = safe_path(package)
    helm = str(package / 'bin' / 'helm')
    chart_package = safe_path(installed_package) if installed_package is not None else package
    kind = 'catalog-only' if installed_package is not None else 'control-release'
    require(sizing is None or kind == 'catalog-only' or
            (catalog_file is None and console_state is None and not enable_pitr and
             branch_state is None and branch_target is None),
            'Existing sizing may only accompany a separate control release with the original Catalog')
    require(console_state is None or (kind == 'control-release' and catalog_file is None),
            'Activate Console HTTPS using the original installed Catalog')
    require(not enable_pitr or (kind == 'control-release' and catalog_file is None and console_state is None),
            'Activate historical restore separately with the original installed Catalog')
    require(bool(branch_state)==bool(branch_target) and
            (not branch_state or (kind=='control-release' and catalog_file is None and not enable_pitr and console_state is None)),
            'Activate prepared branch relay separately with the installed Chart, images and Catalog')
    chart = chart_package / 'control-plane-chart' / 'neon-control-plane'
    run(['sha256sum', '--check', '--strict', '--status', 'SHA256SUMS'], cwd=package)
    source = read(package / 'standard-source-lock.json')
    if kind == 'catalog-only':
        require(foundations is not None and catalog_file is not None and 'dualFlavorRelease' in source,
                'Catalog-only upgrade requires a dual release, private Catalog and two verified foundations')
        run(['sha256sum','--check','--strict','--status','SHA256SUMS'],cwd=chart_package)
    else:
        require(foundations is None,'Foundation inputs require catalog-only mode')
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
        original = {'clusterUID': cluster, 'namespaceUID': ns_uid, 'namespace': namespace, 'release': release,
                'revision': int(history['revision']), 'chart': history['chart'], 'catalogUID': secret['metadata']['uid'],
                'catalogResourceVersion': secret['metadata']['resourceVersion'], 'catalogSHA256': digest(catalog),
                'manifestDigest': manifest_digest(manifest, namespace)}
        if branch_state:
            original['valuesSHA256'] = digest(json.dumps(values,sort_keys=True,separators=(',',':')).encode())
        return original, manifest, values, catalog

    out = safe_path(out)
    with lock_state(install, readonly=True):
        original, previous, values, held_catalog = snapshot()
        if kind == 'catalog-only':
            require(original['chart']==requested_chart,'Catalog-only mode must use the installed Chart version')
            images=installed_images(values)
        if enable_pitr or branch_state:
            require(original['chart'] == requested_chart and images == installed_images(values),
                    'This activation must preserve the original control Chart and images')
        require(not any(yaml.safe_load_all(run([helm, 'get', 'hooks', *release_scope]))), 'Control hooks require separate upgrade review')
        current_secret = values['dsga']['runtimeCatalogSecret']
        next_secret, next_hash = current_secret, original['catalogSHA256']
        candidate = safe_path(catalog_file).read_bytes() if catalog_file is not None else held_catalog
        if kind=='catalog-only' and any(r['creation']['flavor_id'] not in ('standard','guest-hugetlb') for r in json.loads(candidate)['releases']):
            wanted_images=site_images(source,config['registry'],config['toolsImage'])
            require(all(images[k]==wanted_images[k] for k in ('api','worker')),'Qualified shapes require the original verified CP image')
        def uid_for(kind, ns, name):
            return run(kube + ['-n', ns, 'get', kind, name, '-o', 'jsonpath={.metadata.uid}']).decode()
        foundation=None
        if foundations is not None:
            def foundation_helm(action, cfg, *args):
                return run([helm,*action.split(),cfg['release'],'-n',cfg['namespace'],*args])
            def deploy(role):
                name=role_deployment_name(previous,namespace,release,role)
                return json.loads(run(kube+scope+['get','deployment',name,'-o','json']))
            foundation=foundation_bindings(safe_path(foundations),config,source,original,current_secret,foundation_helm,deploy)
        validate_catalog(source, held_catalog, candidate, uid_for, foundation['held'] if foundation else None,
                         sizing=sizing, package=package, site=config, images=images, scope=kind, catalog_file=catalog_file)
        if sizing is not None:
            def authority():
                secret = json.loads(run(kube + scope + ['get', 'secret', current_secret, '-o', 'json']))
                confirm_held(install, receipt, config, original, current_secret, held_catalog, secret,
                             lambda *args: run([helm, *args, *scope]))
                return check_site_wiring(install, receipt, config, original, json.loads(candidate),
                                         lambda *args: run([*kube, *args]))

            def current_pool(prior=None):
                if kind == 'catalog-only':
                    dsga = {}
                    verified = foundation_bindings(safe_path(foundations), config, source, original, current_secret,
                                                   foundation_helm, deploy, sizing_hosts=dsga)
                    require(verified == foundation, 'Sizing Foundation changed during preview')
                else:
                    dsga = retained_hosts(install, config, lambda *args: run([helm, *args]))
                return sizing_pool(config, install, receipt, dsga, json.loads(candidate),
                                   lambda *args: run([*kube, *args, '-o', 'json']), prior)
            first_site = authority()
            first_pool = current_pool()
        next_hash = digest(candidate)
        if next_hash != original['catalogSHA256']:
            next_secret = 'neon-c1-runtime-' + next_hash[:24]
        console = None
        if console_state is not None:
            get = lambda args: run(kube + scope + args)
            console, _ = certificate_binding(console_state, config['name'], original, values, get)
            console['login'] = login_binding(values, namespace, receipt, get)
        wanted = activation_values(candidate_values(values, images, next_secret, enable_pitr=enable_pitr), console)
        branch = None
        if branch_state:
            branch, _ = branch_binding(branch_state, branch_target, package, config, original, receipt, values,
                                       lambda args: run(kube + scope + args))
            wanted = relay_values(wanted, branch)
        candidate_images = set(images.values()) | packaged_branch_images(branch)
        verified = verify_images(config, candidate_images)
        require(set(verified) == candidate_images, 'Registry did not verify each candidate image')
        # A new private directory prevents overwriting an earlier partial or complete preview.
        out.mkdir(mode=0o700, parents=False)
        private_state(out, readonly=True)
        candidate_path = atomic_json(out / 'candidate-values.private.json', wanted)
        proposed = json.loads(run([helm, 'upgrade', release, str(chart), *scope, '--reset-values', '-f',
                                   str(candidate_path), '--dry-run=server', '-o', 'json']))
        require(not proposed.get('hooks') and proposed['name'] == release and proposed['namespace'] == namespace
                and int(proposed['version']) == original['revision'] + 1, 'Unexpected server upgrade identity or hooks')
        rendered = proposed['manifest'].encode()
        if branch:
            diff = checked_branch_changes(previous, rendered, namespace, release, original['chart'], images,
                                          current_secret, branch, wanted)
            checked, _ = branch_binding(branch_state, branch_target, package, config, original, receipt, values,
                                        lambda args: run(kube + scope + args))
            require(checked==branch, 'Prepared branch identity changed during server-side preview')
        else:
            diff = checked_changes(previous, rendered, namespace, release, original['chart'], requested_chart, images,
                                   current_secret, next_secret, console, enable_pitr=enable_pitr)
        if kind=='catalog-only':
            require(next_secret!=current_secret and not diff['chartLabelChanges']
                    and all(w['previous']==w['candidate'] for w in diff['workloads'].values()),'Catalog-only exceeds one original API reference')
        again, _, live_values, _ = snapshot()
        require(again == original and live_values == values, 'Site changed during server-side preview')
        report = {'apiVersion': 'neon-control-upgrade-preview/v1', 'status': 'server-previewed',
                  'scope':kind,'foundations':foundation,'chartPackageInventorySHA256':digest((chart_package/'SHA256SUMS').read_bytes()),
                  'original': original, 'targetChart': requested_chart, 'targetRevision': int(proposed['version']),
                  'helmCommit': source['helmCommit'], 'controlPlaneCommit': source['controlPlaneCommit'],
                  'packageInventorySHA256': digest((package / 'SHA256SUMS').read_bytes()),
                  'candidateManifestDigest': manifest_digest(rendered, namespace),
                  'candidateValuesSHA256': digest(candidate_path.read_bytes()),
                  'candidateCatalog': {'name': next_secret, 'sha256': next_hash, 'changed': current_secret != next_secret},
                  'changes': diff, 'clusterChanged': False}
        migrations = migration_review(package, source, state, original, diff)
        if migrations is not None:
            report['migrationReview'] = migrations
        if sizing is not None:
            report['sizingReview'] = sizing
            report['sizingPool'] = current_pool(first_pool)
            require(authority() == first_site, 'Site authority changed during sizing preview')
            report['sizingSiteSHA256'] = first_site
        if console:
            report['consoleActivation'] = console
        if enable_pitr:
            report['pitrActivation'] = True
        if branch:
            report['branchActivation'] = branch
        atomic_json(out / 'preview.json', report)
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--package', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--site-operation', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--catalog-file', type=Path, help='已绑定到原站点的候选 Catalog；此动作只预演引用')
    parser.add_argument('--catalog-only-installed-package',type=Path,help='以原已部署包 Chart 单独切换 API Catalog')
    parser.add_argument('--sizing-source-lock-sha256', help='切换或保留普通页规格时使用经独立核准的目标发行来源锁摘要')
    parser.add_argument('--compute-sizing-sha256', help='打包时的独立逐档资格批准摘要')
    parser.add_argument('--foundation-receipts',type=Path,help='两项独立基础 Helm 操作的已结清私有收据目录')
    parser.add_argument('--console-certificate-state', type=Path, help='既有 Web Service 专用证书已就绪的原操作目录')
    parser.add_argument('--enable-pitr', action='store_true', help='在单独维护事务中启用历史分支恢复，沿用原 Chart、镜像和 Catalog')
    parser.add_argument('--branch-state', type=Path, help='原存量分支 TLS prepare 的私有状态目录')
    parser.add_argument('--branch-target', type=Path, help='该私有状态使用的原存量站点 target.json')
    args = parser.parse_args()
    result = preview(args.package, args.site_operation, args.out, args.catalog_file,
                     args.catalog_only_installed_package, args.foundation_receipts, args.console_certificate_state,
                     enable_pitr=args.enable_pitr, branch_state=args.branch_state, branch_target=args.branch_target,
                     sizing=sizing_review(args.sizing_source_lock_sha256, args.compute_sizing_sha256))
    print(json.dumps({'status': result['status'], 'originalRevision': result['original']['revision'],
                      'targetRevision': result['targetRevision'], 'objects': result['changes']['objects'],
                      'clusterChanged': False}))


if __name__ == '__main__':
    main()
