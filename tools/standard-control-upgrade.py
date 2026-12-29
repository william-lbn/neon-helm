#!/usr/bin/env python3
"""Apply one server-previewed control release and inspect its original transaction."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import time

import yaml

from standard_contract import atomic_json, lock_state, private_state, safe_path, verify_images
from standard_branch_activation import branch_binding, checked_branch_changes, packaged_branch_images, relay_values, verify_original_order
from standard_control_carrier_recovery import check_resume, check_suspension, recovery_inputs, resume_query, suspension_query
from standard_control_migrations import check_baseline, check_contract, migration_review
from standard_console_activation import activation_values, certificate_binding, checked_changes, login_binding, verify_session
from standard_control_upgrade import (
    candidate_values,
    catalog_ref,
    check_pool_progress,
    container_for,
    foundation_bindings,
    installed_images,
    manifest_digest,
    objects,
    pitr_env,
    require,
    require_pool_guards,
    site_images,
    sizing_pool,
)
from standard_existing_bindings import check_site_wiring, confirm_held, retained_hosts, validate_catalog


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read(path):
    return json.loads(safe_path(path).read_bytes())


def run(args, payload=None, env=None, timeout=40, cwd=None):
    proc = subprocess.run(args, input=payload, capture_output=True, env=env, timeout=timeout, cwd=cwd)
    if proc.returncode:
        raise RuntimeError(f'{Path(args[0]).name} exited {proc.returncode}')
    return proc.stdout


def obj_uid(obj):
    return obj['metadata']['uid']


def controller(obj, kind):
    refs = [
        r['uid']
        for r in obj['metadata'].get('ownerReferences', [])
        if r.get('controller') and r['kind'] == kind
    ]
    return refs[0] if len(refs) == 1 else None


def ready_pods(deployment, rows):
    uid = obj_uid(deployment)
    replicas = deployment['spec']['replicas']
    status = deployment['status']
    require(
        replicas > 0
        and status.get('observedGeneration') == deployment['metadata']['generation']
        and all(status.get(k) == replicas for k in ('readyReplicas', 'updatedReplicas', 'availableReplicas')),
        'Deployment has not reached its requested generation and replicas',
    )
    owned = {obj_uid(r) for r in rows if r['kind'] == 'ReplicaSet' and controller(r, 'Deployment') == uid}
    pods = [
        r
        for r in rows
        if r['kind'] == 'Pod'
        and not r['metadata'].get('deletionTimestamp')
        and controller(r, 'ReplicaSet') in owned
    ]
    require(
        len(pods) == replicas
        and all(
            p['status']['phase'] == 'Running'
            and any(c['type'] == 'Ready' and c['status'] == 'True' for c in p['status'].get('conditions', []))
            for p in pods
        ),
        'Missing original ready ReplicaSet-owned Pods',
    )
    return pods


def check_workloads(changes, rows, field, catalog, *, pitr_enabled=None):
    result = {}
    for role, expected in changes['workloads'].items():
        (deploy,) = [
            r for r in rows if r['kind'] == 'Deployment' and r['metadata']['name'] == expected['name']
        ]
        cont = container_for(deploy, role)
        image = expected[field]
        require(
            re.fullmatch(r'[^@\s]+@sha256:[a-f0-9]{64}', image) and cont['image'] == image,
            'Deployment image drift',
        )
        if role == 'api':
            require(
                catalog_ref(cont) == {'name': catalog, 'key': 'catalog.json'},
                'Live API Catalog reference drift',
            )
        verify_pitr = pitr_enabled is not None and role in ('api', 'worker')
        if verify_pitr:
            pitr_env(cont, pitr_enabled)
        for pod in ready_pods(deploy, rows):
            (spec,) = [c for c in pod['spec']['containers'] if c['name'] == role]
            if verify_pitr:
                pitr_env(spec, pitr_enabled)
            (live,) = [c for c in pod['status']['containerStatuses'] if c['name'] == role]
            actual = live['imageID'].removeprefix('docker-pullable://').rsplit('@', 1)[-1]
            require(
                spec['image'] == image and live['ready'] and actual == image.rsplit('@', 1)[1],
                'Running Pod image manifest is unconfirmed',
            )
        result[role] = {'uid': obj_uid(deploy), 'manifest': image}
    return result


def migration_check(before, after, additions):
    for versions in [before, after, additions]:
        require(
            isinstance(versions, list)
            and all(type(v) is int and v > 0 for v in versions)
            and versions == sorted(set(versions)),
            'Expected ordered distinct native migration versions',
        )
    require(
        not set(before).intersection(additions) and set(after) == set(before).union(additions),
        'Observed metadata migration set differs from the reviewed forward change',
    )


def protected_names(manifest, ns):
    names = set()
    for (_, kind, namespace, name), obj in objects(manifest, ns).items():
        if kind in ('Service', 'Secret', 'PersistentVolumeClaim'):
            names.add((kind.lower(), namespace, name))

        def visit(v):
            if isinstance(v, list):
                for item in v:
                    visit(item)
            if isinstance(v, dict):
                for key, item in v.items():
                    if key in ('secretKeyRef', 'secretRef') and isinstance(item, dict) and item.get('name'):
                        names.add(('secret', namespace, item['name']))
                    if key == 'secretName' and isinstance(item, str) and item:
                        names.add(('secret', namespace, item))
                    if key == 'imagePullSecrets':
                        names.update(('secret', namespace, s['name']) for s in item)
                    visit(item)

        visit(obj.get('spec', {}))
    return names


def sql_env(connection):
    # Ignore inherited libpq options, services, credentials and client startup files.
    env = {k: v for k, v in os.environ.items() if not k.startswith('PG')}
    ca, password = [safe_path(connection[k]) for k in ('caFile', 'passfile')]
    require(
        all(Path(connection[k]).is_absolute() for k in ('caFile', 'passfile'))
        and ca.is_file()
        and password.is_file()
        and password.stat().st_uid == os.getuid()
        and password.stat().st_mode & 0o077 == 0,
        'Explicit private libpq password file and public CA required',
    )
    for key in ('host', 'database', 'user'):
        require(
            isinstance(connection[key], str) and connection[key] and '\x00' not in connection[key],
            'Invalid SQL identity',
        )
    require(
        '/' not in connection['host']
        and ',' not in connection['host']
        and type(connection['port']) is int
        and 0 < connection['port'] < 65536,
        'Expected one TCP SQL entry',
    )
    env.update(
        PGHOST=connection['host'],
        PGPORT=str(connection['port']),
        PGDATABASE=connection['database'],
        PGUSER=connection['user'],
        PGSSLMODE='verify-full',
        PGSSLROOTCERT=str(ca),
        PGPASSFILE=str(password),
        PGGSSENCMODE='disable',
        PGCONNECT_TIMEOUT='5',
        PGAPPNAME='neon-control-upgrade-readback',
    )
    if connection.get('hostaddr'):
        import ipaddress

        env['PGHOSTADDR'] = str(ipaddress.ip_address(connection['hostaddr']))
    return env


def dedicated_pgpass(path, env):
    targets = [env[k].encode() for k in ('PGHOST', 'PGPORT', 'PGDATABASE', 'PGUSER')]
    for line in safe_path(path).read_bytes().splitlines():
        if not line or line.startswith(b'#'):
            continue
        fields = re.findall(rb'(?:\\.|[^:\\])*:', line)
        if len(fields) < 4:
            continue
        patterns = [re.sub(rb'\\(.)', rb'\1', field[:-1]) for field in fields[:4]]
        if all(p == b'*' or p == value for p, value in zip(patterns, targets)):
            return line + b'\n'
    raise ValueError('No matching entry in the original libpq passfile')


POD_PSQL = """set -eu
umask 077
d=$(mktemp -d /dev/shm/neon-control-sql.XXXXXXXX)
trap 'rm -f "$d/ca" "$d/pass"; rmdir "$d"' EXIT
IFS= read -r cert
IFS= read -r pass
printf '%s' "$cert" | base64 -d > "$d/ca"
printf '%s' "$pass" | base64 -d > "$d/pass"
unset cert pass
export HOME="$d" PGHOST="$1" PGHOSTADDR="$2" PGPORT="$3" PGUSER="$4" PGDATABASE="$5" PGOPTIONS="$6"
export PGSSLROOTCERT="$d/ca" PGPASSFILE="$d/pass" PGSSLMODE=verify-full PGGSSENCMODE=disable PGCONNECT_TIMEOUT=5
export PGAPPNAME=neon-control-upgrade-readback
psql -XqAtw --set=ON_ERROR_STOP=1 -f -
"""


def pod_sql(target, env, sql, output):
    args = [
        'kubectl',
        '--request-timeout=60s',
        '-n',
        target['namespace'],
        'exec',
        '-i',
        target['pod'],
        '-c',
        'postgres',
        '--',
        'env',
        '-i',
        'PATH=/usr/local/bin:/usr/bin:/bin',
        'sh',
        '-ec',
        POD_PSQL,
        'sh',
        env['PGHOST'],
        env.get('PGHOSTADDR', ''),
        env['PGPORT'],
        env['PGUSER'],
        env['PGDATABASE'],
        env['PGOPTIONS'],
    ]
    ca = safe_path(env['PGSSLROOTCERT']).read_bytes()
    account = dedicated_pgpass(env['PGPASSFILE'], env)
    data = base64.b64encode(ca) + b'\n' + base64.b64encode(account) + b'\n' + sql
    return subprocess.run(
        args, input=data, env=target['kubeEnv'], stdout=output, stderr=subprocess.DEVNULL, timeout=65
    )


def original_sql(checks, client=None):
    require(isinstance(checks, list) and checks, 'Original business SQL scope is empty')
    result = {}
    for c in checks:
        endpoint = c['endpoint']
        require(
            re.fullmatch(r'ep_[A-Za-z0-9_-]+', endpoint) and endpoint not in result,
            'Duplicate or invalid SQL endpoint',
        )
        require(
            all(
                isinstance(c[k], str) and re.fullmatch(r'[a-zA-Z_][a-zA-Z0-9_]{0,62}', c[k])
                for k in ('schema', 'table')
            ),
            'Expected basic qualified SQL relation identifiers',
        )
        rows = c['expectedRows']
        require(
            type(rows) is int and 0 <= rows < 2**63 - 1 and type(c['recovery']) is bool,
            'Invalid original dataset size or role',
        )
        env = sql_env(c)
        env['PGOPTIONS'] = 'endpoint=ep-' + endpoint.removeprefix('ep_')
        # Hash the fixed-length row digests in order; PostgreSQL may spill the sort to disk.
        sql = f"""BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='20s';
SET LOCAL lock_timeout='2s';
SELECT json_build_object('database',current_database(),'user',current_user,'version',current_setting('server_version_num')::int,
 'readOnly',current_setting('transaction_read_only'),'recovery',pg_is_in_recovery(),
 'tenant',current_setting('neon.tenant_id',true),'timeline',current_setting('neon.timeline_id',true));
SELECT h FROM (SELECT encode(sha256(convert_to(to_jsonb(t)::text,'UTF8')),'hex') AS h
 FROM "{c['schema']}"."{c['table']}" AS t LIMIT {rows+1}) observed ORDER BY h COLLATE "C";
COMMIT;
"""
        with tempfile.TemporaryFile() as output:
            proc = (
                pod_sql(client, env, sql.encode(), output)
                if client
                else subprocess.run(
                    ['psql', '-XqAtw', '--set=ON_ERROR_STOP=1', '-f', '-'],
                    input=sql.encode(),
                    env=env,
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    timeout=55,
                )
            )
            require(proc.returncode == 0, 'Original verify-full SQL probe failed')
            output.seek(0)
            row = json.loads(output.readline())
            data_hash = hashlib.sha256()
            count = 0
            for line in output:
                item = line.rstrip(b'\r\n')
                require(re.fullmatch(rb'[0-9a-f]{64}', item), 'Invalid SQL row digest')
                data_hash.update(item)
                count += 1
            row.update(rows=count, dataSHA256=data_hash.hexdigest())
        require(
            row['readOnly'] == 'on'
            and row['database'] == c['database']
            and row['user'] == c['user']
            and row['recovery'] is c['recovery']
            and row['rows'] == rows
            and all(re.fullmatch(r'[0-9a-f]{32}', c[k]) and row[k] == c[k] for k in ('tenant', 'timeline'))
            and re.fullmatch(r'[0-9a-f]{64}', row['dataSHA256']),
            'Original tenant, branch, role or business rows differ',
        )
        if c.get('expectedDataSHA256') is not None:
            require(
                row['dataSHA256'] == c['expectedDataSHA256'], 'Business rows differ from original receipt'
            )
        result[endpoint] = {
            'selector': env['PGOPTIONS'].removeprefix('endpoint='),
            'rows': rows,
            'dataSHA256': row['dataSHA256'],
            'identitySHA256': digest(
                json.dumps(
                    [row[k] for k in ('database', 'user', 'version', 'recovery', 'tenant', 'timeline')]
                ).encode()
            ),
            'tls': 'verify-full',
            'caSHA256': digest(safe_path(c['caFile']).read_bytes()),
        }
    return result


class Site:
    console = None
    branch = None
    recovery = None

    def __init__(self, package, site, preview_dir, contract_file):
        self.package = safe_path(package)
        self.site = private_state(site, readonly=True)
        self.install = private_state(self.site / 'install', readonly=True)
        config_file = safe_path(self.site / 'config/site.json')
        self.config = read(config_file)
        self.install_receipt = read(self.install / 'receipt.json')
        require(
            self.install_receipt['status'] == 'installed'
            and self.install_receipt['site'] == self.config['name']
            and self.install_receipt['inputSHA256'] == digest(config_file.read_bytes()),
            'Original install receipt changed',
        )
        self.contract = read(contract_file)
        self.preview_dir = private_state(preview_dir, readonly=True)
        preview_file = safe_path(self.preview_dir / 'preview.json')
        self.preview = p = read(preview_file)
        self.binding = {
            'previewSHA256': digest(preview_file.read_bytes()),
            'contractSHA256': digest(safe_path(contract_file).read_bytes()),
        }
        require(
            p['apiVersion'] == 'neon-control-upgrade-preview/v1'
            and p['status'] == 'server-previewed'
            and not p['clusterChanged']
            and self.contract['previewSHA256'] == self.binding['previewSHA256'],
            'Review and exact preview disagree',
        )
        self.original = o = p['original']
        self.ns, self.name = o['namespace'], o['release']
        control = self.config['releases']['control']
        require(
            self.ns == control['namespace']
            and self.name == control['release']
            and self.install_receipt['clusterUID'] == o['clusterUID']
            and p['targetRevision'] == o['revision'] + 1,
            'Wrong original release or revision',
        )
        self.values_file = safe_path(self.preview_dir / 'candidate-values.private.json')
        require(
            digest(self.values_file.read_bytes()) == p['candidateValuesSHA256'], 'Candidate values changed'
        )
        self.values = read(self.values_file)
        self.catalog = p['candidateCatalog']
        self.chart = self.package / 'control-plane-chart/neon-control-plane'
        self.helm = str(self.package / 'bin/helm')
        self.env = dict(os.environ, KUBECONFIG=str(safe_path(self.config['kubeconfig'])))
        inventory = self.package / 'SHA256SUMS'
        require(
            digest(inventory.read_bytes()) == p['packageInventorySHA256'],
            'Package digest differs from preview',
        )
        run(['sha256sum', '--check', '--strict', '--status', 'SHA256SUMS'], cwd=self.package, timeout=180)
        source = read(self.package / 'standard-source-lock.json')
        require(
            all(source[k] == p[k] for k in ('helmCommit', 'controlPlaneCommit')), 'Candidate source changed'
        )
        self.source = source
        self.images = site_images(source, self.config['registry'], self.config['toolsImage'])
        self.scope = p.get('scope', 'control-release')
        self.console = p.get('consoleActivation')
        self.branch = p.get('branchActivation')
        self.pitr = p.get('pitrActivation', False)
        require(type(self.pitr) is bool and self.contract.get('enablePitr', False) is self.pitr,
                'Historical restore activation differs from the maintenance contract')
        if self.pitr:
            require(self.scope == 'control-release' and not self.catalog['changed'] and not self.console
                    and not self.contract['forwardMigrations'] and o['chart'] == p['targetChart'],
                    'Historical restore requires a separate change with original Chart, Catalog and metadata')
        require(bool(self.console) == bool(self.contract.get('consoleCertificateState'))
                and (not self.console or (self.scope == 'control-release' and not self.catalog['changed'])),
                'Console activation contract or proposed Catalog scope differs')
        require(all(bool(self.branch)==bool(self.contract.get(key)) for key in ('branchState','branchTarget'))
                and (not self.branch or (self.scope=='control-release' and not self.catalog['changed']
                     and not self.console and not self.pitr and not self.contract['forwardMigrations']
                     and o['chart']==p['targetChart']
                     and bool(re.fullmatch(r'[a-f0-9]{64}',self.contract.get('branchOrderFixtureSHA256',''))))),
                'Prepared branch activation requires a separate original Chart, Catalog and metadata transaction')
        require(self.scope in ('catalog-only', 'control-release'), 'Unknown preview scope')
        if 'sizingReview' in p or 'sizingReview' in self.contract:
            retained = (self.scope == 'control-release' and self.catalog['changed'] is False
                        and self.catalog['sha256'] == o['catalogSHA256'] and p.get('foundations') is None
                        and not self.console and not self.branch and not self.pitr)
            require((self.scope == 'catalog-only' or retained) and 'carrierRecovery' not in self.contract
                    and p.get('sizingPool') and re.fullmatch(r'[a-f0-9]{64}', p.get('sizingSiteSHA256', ''))
                    and p.get('sizingReview') and p['sizingReview'] == self.contract.get('sizingReview'),
                    'Separate sizing review must match the maintenance contract')
        if self.scope == 'catalog-only':
            installed = safe_path(self.contract['originalPackage'])
            require(
                digest((installed / 'SHA256SUMS').read_bytes()) == p['chartPackageInventorySHA256']
                and p['foundations']
                and self.catalog['changed']
                and not self.contract['forwardMigrations'],
                'Installed Chart package or Catalog-only scope changed',
            )
            run(['sha256sum', '--check', '--strict', '--status', 'SHA256SUMS'], cwd=installed, timeout=180)
            self.chart = installed / 'control-plane-chart/neon-control-plane'
            self.images = installed_images(self.values)
        self.op = safe_path(
            self.site / 'control-upgrades' / f"{self.name}-r{o['revision']}-r{p['targetRevision']}"
        )
        if 'carrierRecovery' in self.contract:
            require('guestRelease' in self.source and not self.console and not getattr(self, 'branch', None)
                    and not self.pitr and self.contract['metadata']['mode'] == 'installed-postgres',
                    'Carrier recovery requires the released Guest successor and original metadata')
            prev = self.op.parent / f"{self.name}-r{o['revision']-1}-r{o['revision']}" / 'receipt.json'
            self.recovery = recovery_inputs(self.contract, self.preview, safe_path(prev).read_bytes())

    def kube(self, *args, payload=None):
        return json.loads(run(['kubectl', '--request-timeout=12s', '-n', self.ns, *args], payload, self.env))

    def helm_read(self, *args):
        return run([self.helm, *args, '-n', self.ns], env=self.env)

    def snap(self):
        o = self.original
        for name, uid in [('kube-system', o['clusterUID']), (self.ns, o['namespaceUID'])]:
            require(
                obj_uid(self.kube('get', 'ns', name, '-o', 'json')) == uid, 'Namespace or cluster UID changed'
            )
        history = json.loads(self.helm_read('history', self.name, '-o', 'json'))[-1]
        values = json.loads(self.helm_read('get', 'values', self.name, '-o', 'json'))
        manifest = self.helm_read('get', 'manifest', self.name)
        return history, values, manifest

    def get_catalog(self, name):
        return self.kube('get', 'secret', name, '-o', 'json')

    def verify_original_catalog(self, state):
        secret = self.get_catalog(state['originalCatalog'])
        require(
            obj_uid(secret) == self.original['catalogUID']
            and not secret['metadata'].get('deletionTimestamp')
            and secret['metadata']['namespace'] == self.ns
            and secret['metadata']['name'] == state['originalCatalog']
            and secret['metadata']['resourceVersion'] == self.original['catalogResourceVersion']
            and digest(base64.b64decode(secret['data']['catalog.json'], validate=True))
            == self.original['catalogSHA256'],
            'Original Catalog UID, resource version or bytes changed',
        )
        return base64.b64decode(secret['data']['catalog.json'], validate=True)

    def uid_for(self, kind, ns, name):
        require(
            all(isinstance(v, str) and re.fullmatch(r'[a-z0-9][a-z0-9.-]*', v) for v in (ns, name)),
            'Invalid protected Kubernetes name',
        )
        cmd = ['kubectl', '--request-timeout=10s']
        if kind != 'node':
            cmd += ['-n', ns]
        return run(cmd + ['get', kind, name, '-o', 'jsonpath={.metadata.uid}'], env=self.env).decode()

    def guarded_uids(self, resources):
        require(
            isinstance(resources, list) and resources,
            'Protected original service and storage resources are required',
        )
        original = self.helm_read('get', 'manifest', self.name, '--revision', str(self.original['revision']))
        require(
            manifest_digest(original, self.ns) == self.original['manifestDigest'],
            'Original revision manifest changed',
        )
        names = protected_names(original, self.ns)
        expected = {}
        for r in resources:
            require(
                r['kind']
                in (
                    'service',
                    'secret',
                    'persistentvolumeclaim',
                    'statefulset',
                    'deployment',
                    'lease',
                    'node',
                )
                and re.fullmatch(r'[a-z0-9][a-z0-9.-]*', r['name']),
                'Unexpected protected object',
            )
            ns = r.get('namespace', self.ns)
            key = (r['kind'], ns, r['name'])
            require(key not in expected and r['uid'], 'Duplicate or empty protected identity')
            names.add(key)
            expected[key] = r['uid']
        if 'sizingReview' in self.preview:
            require_pool_guards(self.preview['sizingPool'], expected)
        result = {}
        for key in sorted(names):
            uid = self.uid_for(*key)
            require(uid and uid == expected.get(key, uid), 'Original protected object changed')
            result['/'.join(key)] = uid
        return result

    def package_info(self, path):
        raw = safe_path(path / 'standard-source-lock.json').read_bytes()
        source = json.loads(raw)
        return {
            'helmCommit': source['helmCommit'],
            'controlPlaneCommit': source['controlPlaneCommit'],
            'sourceLockSHA256': digest(raw),
            'inventorySHA256': digest(safe_path(path / 'SHA256SUMS').read_bytes()),
        }

    def packages(self):
        rev = self.original['revision']
        candidate = self.package_info(self.package)
        previous = self.op.parent / f'{self.name}-r{rev-1}-r{rev}' / 'receipt.json'
        rolled = self.op.parent / f'{self.name}-r{rev-2}-r{rev-1}' / 'receipt.json'
        rollback = read(rolled) if not previous.exists() and rolled.exists() else {}
        if previous.exists():
            prev = read(previous)
            require(
                prev['stage'] == 'maintenance-exit-recorded'
                and prev['targetRevision'] == rev
                and prev['verified']['manifestDigest'] == self.original['manifestDigest']
                and prev['catalogs']['candidate']['uid'] == self.original['catalogUID']
                and prev['original']['clusterUID'] == self.original['clusterUID']
                and prev['original']['namespaceUID'] == self.original['namespaceUID']
                and prev['original']['release'] == self.name,
                'Previous control transaction is unresolved or belongs to another release',
            )
            original = prev['packages'].get('effectiveControl', prev['packages']['candidate'])
        elif rollback.get('stage','').startswith('rollback-'):
            require(
                rollback['stage']=='rollback-exit-recorded'
                and rollback['targetRevision']==rev-1
                and rollback['rollback']['revision']==rev
                and rollback['original']['manifestDigest']==self.original['manifestDigest']
                and rollback['catalogs']['original']['uid']==self.original['catalogUID']
                and all(rollback['original'][key]==self.original[key] for key in ('clusterUID','namespaceUID','release')),
                'Previous branch rollback has not settled or belongs to another release',
            )
            original=rollback['packages']['original']
        else:
            # Works for initial installs and for earlier native upgrades outside this journal.
            p = safe_path(self.contract['originalPackage'])
            run(['sha256sum', '--check', '--strict', '--status', 'SHA256SUMS'], cwd=p, timeout=180)
            original = self.package_info(p)
            if rev == 1:
                files = self.install_receipt['inputSet']['files']
                require(
                    files['release/standard-source-lock.json'] == original['sourceLockSHA256']
                    and files['release/SHA256SUMS'] == original['inventorySHA256'],
                    'Original installation package differs',
                )
            hist, values, manifest = self.snap()
            require(int(hist['revision']) == rev, 'Original Helm revision changed')
            rendered = run(
                [
                    str(self.package / 'bin/helm'),
                    'template',
                    self.name,
                    str(p / 'control-plane-chart/neon-control-plane'),
                    '-n',
                    self.ns,
                    '--is-upgrade',
                    '-f',
                    '-',
                ],
                json.dumps(values).encode(),
                self.env,
                timeout=120,
            )
            require(
                manifest_digest(rendered, self.ns)
                == manifest_digest(manifest, self.ns)
                == self.original['manifestDigest'],
                'Original package Chart does not reproduce the live Helm release',
            )
            lock = read(p / 'standard-source-lock.json')
            if 'c1Release' not in lock and 'dualFlavorRelease' not in lock:
                # An initial standard-site package predates release profiles; its owned inputs still pin these images.
                profile = read(p / 'profiles/standard-site/values/control.json')
                lock = {
                    'c1Release': {
                        'workloadImages': {
                            'apiWorker': profile['api']['image']['reference'],
                            'web': profile['web']['image']['reference'],
                        }
                    }
                }
            pins = site_images(lock, self.config['registry'], self.config['toolsImage'])
            require(
                all(pins[k] == v['previous'] for k, v in self.preview['changes']['workloads'].items()),
                'Original package image pins differ from the running release',
            )
        result = {'original': original, 'candidate': candidate}
        if self.preview.get('scope') == 'catalog-only':
            require(
                original['inventorySHA256'] == self.preview['chartPackageInventorySHA256'],
                'Live original control package differs from Catalog-only Chart package',
            )
            result['effectiveControl'] = original
        return result

    def foundations(self, old, live_name=None, *, sizing_hosts=None):
        if self.preview.get('scope') != 'catalog-only':
            return None

        def h(action, cfg, *args):
            return run(
                [self.helm, *action.split(), cfg['release'], '-n', cfg['namespace'], *args], env=self.env
            )

        def deployed(role):
            name = self.preview['changes']['workloads'][role]['name']
            return self.kube('get', 'deployment', name, '-o', 'json')

        proof = foundation_bindings(
            private_state(self.contract['foundationReceipts'], readonly=True),
            self.config,
            self.source,
            self.original,
            old,
            h,
            deployed,
            live_name,
            sizing_hosts=sizing_hosts,
        )
        require(
            proof == self.preview['foundations'],
            'Original foundation receipts or held consumer identities changed',
        )
        return proof['held']

    def confirm_sizing_site(self, raw):
        def read_live(*args):
            return run(['kubectl', '--request-timeout=10s', *args], env=self.env)

        identity = check_site_wiring(self.install, self.install_receipt, self.config, self.original,
                                     json.loads(raw), read_live)
        require(identity == self.preview['sizingSiteSHA256'], 'Original sizing site changed since preview')

    def confirm_sizing_pool(self, state, catalog_file):
        if 'sizingReview' not in self.preview:
            return
        held = self.verify_original_catalog(state)
        old = state['originalCatalog']
        if self.scope == 'catalog-only':
            raw = safe_path(catalog_file).read_bytes()
            dsga = {}
            self.foundations(old, sizing_hosts=dsga)
        else:
            require(catalog_file is None and old == self.catalog['name'], 'Retention cannot replace the Catalog')
            raw = held
            dsga = retained_hosts(self.install, self.config,
                                  lambda *args: run([self.helm, *args], env=self.env))
        confirm_held(self.install, self.install_receipt, self.config, self.original, old, held,
                     self.get_catalog(old), self.helm_read)
        require(digest(raw) == self.catalog['sha256'], 'Sizing Catalog changed before activation')
        self.confirm_sizing_site(raw)

        def read_pool(*args):
            return run(['kubectl', '--request-timeout=10s', *args, '-o', 'json'], env=self.env)

        prior = self.preview['sizingPool']
        if state['stage'] != 'prepared':
            check_pool_progress(prior, state.get('sizingPool', {}))
            prior = state['sizingPool']
        state['sizingPool'] = sizing_pool(self.config, self.install, self.install_receipt, dsga,
                                          json.loads(raw), read_pool, prior)
        self.window()

    def installed_client(self, m):
        require(m['mode'] == 'installed-postgres', 'Unknown installed PostgreSQL client mode')
        metadata = self.config['releases']['metadata']
        ns = metadata['namespace']

        def metadata_get(kind, *extra):
            return json.loads(
                run(
                    ['kubectl', '--request-timeout=12s', '-n', ns, 'get', kind, *extra, '-o', 'json'],
                    env=self.env,
                )
            )

        rows = metadata_get('deployment,replicaset,pod')['items']
        (dep,) = [
            r
            for r in rows
            if r['kind'] == 'Deployment'
            and r['metadata']['name'] == m['workload']
            and obj_uid(r) == m['workloadUID']
        ]
        require(
            dep['metadata']['annotations'].get('meta.helm.sh/release-name')
            == self.config['releases']['metadata']['release'],
            'Metadata Deployment does not belong to the installed metadata release',
        )
        (pod,) = ready_pods(dep, rows)
        require(
            any(
                v.get('persistentVolumeClaim', {}).get('claimName') == m['pvc']
                for v in pod['spec']['volumes']
            )
            and obj_uid(metadata_get('pvc', m['pvc'])) == m['pvcUID'],
            'Metadata PVC provenance changed',
        )
        require(
            any(c['name'] == 'postgres' for c in pod['spec']['containers']),
            'Original PostgreSQL client container absent',
        )
        return {'namespace': ns, 'pod': pod['metadata']['name'], 'uid': obj_uid(pod), 'kubeEnv': self.env}

    def business_read(self, endpoints=None):
        checks = self.contract['businessSQL']
        if endpoints is not None:
            checks = [check for check in checks if check['endpoint'] in endpoints]
            if not checks:
                return {}
        config = self.contract.get('businessSQLClient')
        if config is None:
            return original_sql(checks)
        require(
            config['mode'] == 'installed-postgres'
            and self.contract['metadata']['mode'] == 'installed-postgres',
            'Business SQL client must be the original installed PostgreSQL workload',
        )
        target = self.installed_client(self.contract['metadata'])
        require(target['uid'] == config['podUID'], 'Original business SQL client Pod UID changed')
        probes = original_sql(checks, target)
        checked = self.installed_client(self.contract['metadata'])
        require(checked['uid'] == target['uid'], 'Business SQL client changed during readback')
        for proof in probes.values():
            proof['client'] = {k: target[k] for k in ('namespace', 'pod', 'uid')}
        return probes

    def recovery_metadata(self, query):
        target = self.installed_client(self.contract['metadata'])
        client = 'export PGPASSWORD="$POSTGRES_PASSWORD"; exec psql -XqAtw --set=ON_ERROR_STOP=1 -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f -'
        payload = ("BEGIN READ ONLY;\nSET LOCAL statement_timeout='5s';\n" + query + '\nCOMMIT;\n').encode()
        output = run(['kubectl', '--request-timeout=10s', '-n', target['namespace'], 'exec', '-i', target['pod'],
                      '-c', 'postgres', '--', 'sh', '-ec', client], payload, self.env)
        require(self.installed_client(self.contract['metadata'])['uid'] == target['uid'],
                'Original metadata client changed during carrier proof')
        return json.loads(output) if output.strip() else None

    def suspended_sources(self):
        _, selected = self.recovery
        checks = {c['endpoint']: c for c in self.contract['businessSQL']}
        result = {}
        for ep, item in selected.items():
            row = check_suspension(item, self.recovery_metadata(suspension_query(item)), checks[ep])
            for kind, field in [('virtualmachines.vm.neon.tech', 'vmName'), ('pod', 'runnerName')]:
                require(not run(['kubectl', '--request-timeout=10s', '-n', row['namespace'], 'get', kind, row[field],
                                 '--ignore-not-found', '-o', 'name'], env=self.env).strip(),
                        'Original suspended VM or Runner remains present')
            result[ep] = row
        return result

    def recovery_baseline(self):
        baseline, selected = self.recovery
        original = self.suspended_sources()
        healthy = {ep: row for ep, row in baseline.items() if ep not in selected}
        require(self.business_read(healthy) == healthy, 'A protected endpoint outside the carrier repair changed')
        require(self.suspended_sources() == original, 'Original suspended workload changed during SQL readback')
        return baseline, original

    def recovered_successors(self, state):
        catalog = self.get_catalog(self.catalog['name'])
        self.next_catalog(state, catalog)
        catalog_body = json.loads(base64.b64decode(catalog['data']['catalog.json'], validate=True))
        result = {}
        for ep, item in self.recovery[1].items():
            row = check_resume(item, self.recovery_metadata(resume_query(item)), state['suspendedSources'][ep], catalog_body)
            prefix = ['kubectl', '--request-timeout=10s', '-n', row['namespace'], 'get']
            vm = json.loads(run(prefix + ['virtualmachines.vm.neon.tech', row['vmName'], '-o', 'json'], env=self.env))
            require(obj_uid(vm) == row['vmUID'] and vm['status']['phase'] == 'Running'
                    and vm['spec'].get('runnerImage') == row['runner'] and vm['spec']['guest']['rootDisk']['image'] == row['disk']
                    and not vm['metadata'].get('deletionTimestamp'), 'The current successor VM does not match its frozen release')
            runner = json.loads(run(prefix + ['pod', vm['status']['podName'], '-o', 'json'], env=self.env))
            containers = [c for c in runner['status'].get('containerStatuses', []) if c['name'] == 'neonvm-runner']
            require(controller(runner, 'VirtualMachine') == row['vmUID'] and len(containers) == 1
                    and containers[0]['ready'] and containers[0]['imageID'].endswith('@'+row['runner'].split('@', 1)[1])
                    and not runner['metadata'].get('deletionTimestamp'), 'The original successor Runner image is not ready')
            row['runnerUID'] = obj_uid(runner)
            result[ep] = row
        return result

    def metadata_read(self):
        m = self.contract['metadata']
        query = b"""BEGIN READ ONLY;
SET LOCAL statement_timeout='5s';
SELECT json_build_object('database',current_database(),'oid',(SELECT oid::text FROM pg_database WHERE datname=current_database()),
 'migrations',coalesce(json_agg(version ORDER BY version),'[]'::json)) FROM public.schema_migrations;
COMMIT;
"""
        if m['mode'] == 'verify-full':
            output = run(['psql', '-XqAtw', '--set=ON_ERROR_STOP=1', '-f', '-'], query, sql_env(m))
        else:
            target = self.installed_client(m)
            client = 'export PGPASSWORD="$POSTGRES_PASSWORD"; exec psql -XqAtw --set=ON_ERROR_STOP=1 -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f -'
            output = run(
                [
                    'kubectl',
                    '--request-timeout=10s',
                    '-n',
                    target['namespace'],
                    'exec',
                    '-i',
                    target['pod'],
                    '-c',
                    'postgres',
                    '--',
                    'sh',
                    '-ec',
                    client,
                ],
                query,
                self.env,
            )
        row = json.loads(output)
        require(
            row['database'] == m['database'] and row['oid'] == str(m['databaseOID']),
            'Original metadata DB identity changed',
        )
        return row['migrations']

    def workloads(self, field, catalog):
        return check_workloads(
            self.preview['changes'],
            self.kube('get', 'deployment,replicaset,pod', '-o', 'json')['items'],
            field,
            catalog,
            pitr_enabled=(field == 'candidate') if self.pitr else None,
        )

    def original_checks(self, catalog_file):
        hist, values, manifest = self.snap()
        o = self.original
        p = self.preview
        require(
            hist['status'] == 'deployed'
            and int(hist['revision']) == o['revision']
            and hist['chart'] == o['chart']
            and manifest_digest(manifest, self.ns) == o['manifestDigest'],
            'Live release differs from original preview',
        )
        if self.branch:
            require(digest(json.dumps(values,sort_keys=True,separators=(',',':')).encode())==o['valuesSHA256'],
                    'Original Helm values differ from the branch preview')
        old = values['dsga']['runtimeCatalogSecret']
        if self.pitr or self.branch:
            require(catalog_file is None and old == self.catalog['name'] and installed_images(values) == self.images,
                    'This activation must preserve the installed images and Catalog')
        require(
            relay_values(activation_values(candidate_values(values, self.images, self.catalog['name'], enable_pitr=self.pitr),
                              self.console),self.branch) == self.values,
            'Installed values changed since preview',
        )
        held = self.verify_original_catalog({'originalCatalog': old})
        if self.console:
            self.console_binding(values)
        if self.branch:
            self.branch_binding(values)
        candidate = safe_path(catalog_file).read_bytes() if catalog_file is not None else held
        require(digest(candidate) == self.catalog['sha256'], 'Reviewed private Catalog input differs')
        if self.scope=='catalog-only' and any(r['creation']['flavor_id'] not in ('standard','guest-hugetlb') for r in json.loads(candidate)['releases']):
            wanted_images=site_images(self.source,self.config['registry'],self.config['toolsImage'])
            require(all(self.images[k]==wanted_images[k] for k in ('api','worker')), 'Qualified shapes require the verified CP image')
        validate_catalog(self.source, held, candidate, self.uid_for, self.foundations(old),
                         sizing=p.get('sizingReview'), package=self.package, site=self.config, images=self.images,
                         scope=self.scope, catalog_file=catalog_file)
        if 'sizingReview' in p:
            self.confirm_sizing_site(candidate)
            if self.scope == 'control-release':
                require(old == self.catalog['name'], 'Original Catalog reference changed')
            confirm_held(self.install, self.install_receipt, self.config, o, old, held,
                         self.get_catalog(old), self.helm_read)
        args = [
            self.helm,
            'upgrade',
            self.name,
            str(self.chart),
            '-n',
            self.ns,
            '--reset-values',
            '-f',
            str(self.values_file),
            '--dry-run=server',
            '-o',
            'json',
        ]
        fresh = json.loads(run(args, env=self.env, timeout=120))
        require(
            not fresh.get('hooks')
            and not any(yaml.safe_load_all(self.helm_read('get', 'hooks', self.name)))
            and fresh['name'] == self.name
            and fresh['namespace'] == self.ns
            and int(fresh['version']) == p['targetRevision']
            and manifest_digest(fresh['manifest'], self.ns) == p['candidateManifestDigest'],
            'Server dry-run no longer matches',
        )
        changes = checked_branch_changes(manifest,fresh['manifest'],self.ns,self.name,o['chart'],self.images,old,
                                         self.branch,self.values) if self.branch else checked_changes(
            manifest,
            fresh['manifest'],
            self.ns,
            self.name,
            o['chart'],
            p['targetChart'],
            self.images,
            old,
            self.catalog['name'],
            self.console,
            enable_pitr=self.pitr,
        )
        require(changes == p['changes'], 'Reviewed workload changes differ')
        review = migration_review(self.package, self.source, self.site, o, changes)
        check_contract(review, p, self.contract)
        if self.preview.get('scope') == 'catalog-only':
            require(
                installed_images(values) == self.images
                and p['targetChart'] == o['chart']
                and not changes['chartLabelChanges']
                and all(w['candidate'] == w['previous'] for w in changes['workloads'].values()),
                'Catalog-only would change a workload image or chart',
            )
        return old

    def next_catalog(self, state, secret):
        require(
            secret['metadata']['namespace'] == self.ns
            and secret['metadata']['name'] == self.catalog['name']
            and secret.get('immutable') is True
            and secret['type'] == 'Opaque'
            and secret['metadata']['annotations'].get('neon.tech/control-upgrade-operation') == state['id']
            and set(secret['data']) == {'catalog.json'}
            and digest(base64.b64decode(secret['data']['catalog.json'], validate=True))
            == self.catalog['sha256']
            and obj_uid(secret),
            'Candidate Catalog identity or bytes differ',
        )
        if state.get('candidateCatalogUID'):
            require(obj_uid(secret) == state['candidateCatalogUID'], 'Candidate Catalog was replaced')
        return obj_uid(secret)

    def catalog_payload(self, state, path):
        require(path is not None, 'Changed Catalog requires its reviewed private input file')
        raw = safe_path(path).read_bytes()
        require(
            digest(raw) == self.catalog['sha256']
            and json.loads(raw)['protocol_version'] == 3
            and self.catalog['name'] == 'neon-c1-runtime-' + digest(raw)[:24],
            'Candidate Catalog does not match the reviewed input',
        )
        return json.dumps(
            {
                'apiVersion': 'v1',
                'kind': 'Secret',
                'type': 'Opaque',
                'immutable': True,
                'metadata': {
                    'name': self.catalog['name'],
                    'namespace': self.ns,
                    'labels': {'neon.tech/site-bootstrap': self.config['name']},
                    'annotations': {'neon.tech/control-upgrade-operation': state['id']},
                },
                'stringData': {'catalog.json': raw.decode()},
            }
        ).encode()

    def persist(self, state, stage, **fields):
        state.update(fields, stage=stage)
        state.setdefault('events', []).append({'stage': stage, 'unix': time.time()})
        atomic_json(self.op / 'receipt.json', state)

    def window(self):
        w = self.contract['maintenance']
        require(
            isinstance(w['reference'], str)
            and w['reference']
            and w['startUnix'] <= time.time() < w['endUnix'],
            'Maintenance window is not active',
        )
        if self.contract['forwardMigrations']:
            require(
                isinstance(w.get('backupReference'), str) and w['backupReference'].strip(),
                'Reviewed forward metadata migrations require an identified recovery point',
            )

    def verify_candidate(self, state, sealed=False, recovery_pending=False):
        p = self.preview
        hist, values, manifest = self.snap()
        require(
            int(hist['revision']) == p['targetRevision']
            and hist['status'] == 'deployed'
            and hist['chart'] == p['targetChart']
            and hist.get('description') == 'neon-control-upgrade ' + state['id'],
            'Target revision belongs to a different operation or is incomplete',
        )
        require(
            manifest_digest(manifest, self.ns) == p['candidateManifestDigest'] and values == self.values,
            'Deployed manifest or complete Helm values differ',
        )
        held = self.verify_original_catalog(state)
        if self.console:
            self.console_binding(values)
        if self.branch:
            self.branch_binding(values)
        self.foundations(state['originalCatalog'], live_name=self.catalog['name'])
        if self.catalog['changed']:
            secret = self.get_catalog(self.catalog['name'])
            self.next_catalog(state, secret)
            held = base64.b64decode(secret['data']['catalog.json'], validate=True)
        if 'sizingReview' in p:
            self.confirm_sizing_site(held)
        require(
            self.guarded_uids(self.contract['protectedResources']) == state['guardedUIDs'],
            'Protected resource changed',
        )
        live = self.workloads('candidate', self.catalog['name'])
        require(
            {k: v['uid'] for k, v in live.items()} == state['deploymentUIDs'],
            'Original Deployment UID changed',
        )
        migrations = self.metadata_read()
        migration_check(state['originalMigrations'], migrations, self.contract['forwardMigrations'])
        expected = state['originalSQL']
        if recovery_pending:
            require(self.recovery and not sealed, 'Current operation has no pending carrier repair')
            expected = {ep: row for ep, row in expected.items() if ep not in self.recovery[1]}
        probes = state['verified']['sql'] if sealed else (
            self.business_read(expected) if recovery_pending else self.business_read())
        require(probes == expected, 'Original endpoint identity or business data changed')
        # SQL may outlast a rollout sample. Close the receipt on the same deployed revision.
        ending, _, _ = self.snap()
        require(ending == hist, 'Release changed during business readback')
        return {
            'revision': p['targetRevision'],
            'manifestDigest': p['candidateManifestDigest'],
            'workloads': live,
            'migrations': migrations,
            'sql': probes,
            'observedUnix': time.time(),
            'valuesSHA256': p['candidateValuesSHA256'],
        }

    def verify_recovery(self, state):
        require(self.recovery and state['stage'] in ('catalog-deployed-recovery-pending', 'verified-ready-to-exit'),
                'Original carrier recovery has no verified Catalog to settle')
        self.window()
        successors = self.recovered_successors(state)
        verified = self.verify_candidate(state)
        require(successors == self.recovered_successors(state), 'Successor changed during full SQL readback')
        self.persist(state, 'verified-ready-to-exit', verified=verified, resumedSuccessors=successors)
        return self.inspect(state)

    def inspect(self, state):
        require(state['binding'] == self.binding, 'Another reviewed operation owns this revision')
        hist, values, manifest = self.snap()
        report = {
            'operation': state['id'],
            'stage': state['stage'],
            'observedRevision': int(hist['revision']),
            'helmStatus': hist['status'],
            'maintenanceExitReady': False,
            'clusterChangedByInspect': False,
        }
        if state['stage'] in ('rollback-verified','rollback-exit-recorded'):
            self.verify_original_catalog(state)
            require(int(hist['revision'])==state['rollback']['revision'] and hist['status']=='deployed'
                    and manifest_digest(manifest,self.ns)==self.original['manifestDigest']
                    and digest(json.dumps(values,sort_keys=True,separators=(',',':')).encode())==self.original['valuesSHA256']
                    and self.guarded_uids(self.contract['protectedResources'])==state['guardedUIDs']
                    and self.metadata_read()==state['originalMigrations'],
                    'Verified rollback revision changed')
            report.update(rollback=state['rollback'],maintenanceExitReady=state['stage']=='rollback-verified')
            if state.get('exit'):
                report['maintenanceExit']=state['exit']
        elif state['stage'] == 'maintenance-exit-recorded':
            report.update(verified=state['verified'], maintenanceExit=state['exit'])
            if self.console:
                receipt = safe_path(self.op / 'console' / 'receipt.json')
                report['consoleReceipt'] = str(receipt) if receipt.is_file() else None
                report['consoleReceiptPending'] = not receipt.is_file()
        elif self.recovery and state['stage'] == 'catalog-deployed-recovery-pending':
            self.verify_candidate(state, recovery_pending=True)
            report.update(carrierRecoveryPending=state['catalogVerified'], suspendedEndpoints=sorted(state['suspendedSources']))
        elif (
            int(hist['revision']) == self.preview['targetRevision']
            and hist['status'] == 'deployed'
            and state['stage'] in ('helm-submitted', 'helm-returned', 'verified-ready-to-exit')
        ):
            if self.recovery and state['stage'] in ('helm-submitted', 'helm-returned'):
                require(state['suspendedSources'] == self.suspended_sources(), 'Original carrier scope changed before Catalog settlement')
                checked = self.verify_candidate(state, recovery_pending=True)
                require(state['suspendedSources'] == self.suspended_sources(), 'Original suspension changed during Catalog settlement')
                report.update(carrierRecoveryPending=checked)
            else:
                sealed = bool((self.console or self.branch) and state['stage'] == 'verified-ready-to-exit')
                report.update(maintenanceExitReady=(not self.console or bool(state.get('consoleVerified'))) and
                                                   (not self.branch or bool(state.get('branchVerified'))),
                              verified=self.verify_candidate(state, sealed=sealed))
            if self.console:
                report['consoleVerificationRequired'] = not bool(state.get('consoleVerified'))
                if state.get('consoleAttempts') and not state.get('consoleVerified'):
                    report['lastConsoleAttempt'] = state['consoleAttempts'][-1]['id']
            if self.branch:
                report['branchVerificationRequired'] = not bool(state.get('branchVerified'))
        else:
            self.verify_original_catalog(state)
        return report

    def apply(self, catalog_file):
        receipt = self.op / 'receipt.json'
        if self.op.exists():
            state = read(receipt)
            require(state['binding'] == self.binding, 'An original transaction owns this revision')
            if state['stage'] in (
                'helm-submitted',
                'helm-returned',
                'catalog-deployed-recovery-pending',
                'verified-ready-to-exit',
                'maintenance-exit-recorded',
                'rollback-submitted',
                'rollback-returned',
                'rollback-verified',
                'rollback-exit-recorded',
            ):
                return self.observe_apply(state)
        else:
            self.window()
            old = self.original_checks(catalog_file)
            packages = self.packages()
            expected_images = set(self.images.values()) | packaged_branch_images(self.branch)
            require(set(verify_images(self.config, expected_images))==expected_images, 'Unverified candidate registry image')
            guarded = self.guarded_uids(self.contract['protectedResources'])
            old_workloads = self.workloads('previous', old)
            before = self.metadata_read()
            check_baseline(self.preview.get('migrationReview'), packages, before)
            additions = self.contract['forwardMigrations']
            migration_check(before, sorted(set(before).union(additions)), additions)
            probes, suspended = self.recovery_baseline() if self.recovery else (self.business_read(), None)
            state = {
                'apiVersion': 'neon-control-upgrade/v1',
                'scope': self.preview.get('scope', 'control-release'),
                'foundations': self.preview.get('foundations'),
                'id': secrets.token_hex(16),
                'binding': self.binding,
                'original': self.original,
                'originalCatalog': old,
                'originalMigrations': before,
                'guardedUIDs': guarded,
                'packages': packages,
                'previousRevision': self.original['revision'],
                'targetRevision': self.preview['targetRevision'],
                'catalogs': {
                    'original': {
                        'name': old,
                        'uid': self.original['catalogUID'],
                        'sha256': self.original['catalogSHA256'],
                    },
                    'candidate': {
                        'name': self.catalog['name'],
                        'uid': None if self.catalog['changed'] else self.original['catalogUID'],
                        'sha256': self.catalog['sha256'],
                    },
                },
                'deploymentUIDs': {k: v['uid'] for k, v in old_workloads.items()},
                'originalSQL': probes,
                'maintenance': self.contract['maintenance']['reference'],
            }
            if self.recovery:
                state['suspendedSources'] = suspended
            if self.catalog['changed']:
                payload = self.catalog_payload(state, catalog_file)
                simulated = self.kube('create', '--dry-run=server', '-f', '-', '-o', 'json', payload=payload)
                # Kubernetes may omit a UID in the dry-run object.
                simulated['metadata']['uid'] = simulated['metadata'].get('uid') or 'simulation'
                self.next_catalog(state, simulated)
            self.op.mkdir(mode=0o700, parents=True, exist_ok=False)
            self.persist(state, 'prepared')
        self.window()
        self.original_checks(catalog_file)
        review = self.preview.get('migrationReview')
        check_baseline(review, state['packages'], state['originalMigrations'])
        if self.catalog['changed']:
            if state['stage'] == 'prepared':
                payload = self.catalog_payload(state, catalog_file)
                self.confirm_sizing_pool(state, catalog_file)
                if review is not None:
                    check_baseline(review, state['packages'], self.metadata_read())
                self.persist(state, 'catalog-submitted')
                created = self.kube('create', '-f', '-', '-o', 'json', payload=payload)
                uid = self.next_catalog(state, created)
                state['catalogs']['candidate']['uid'] = uid
                self.persist(state, 'catalog-ready', candidateCatalogUID=uid)
            elif state['stage'] == 'catalog-submitted':
                # Identity-bound readback recovers a lost create response. Missing or foreign Secret stops the operation.
                uid = self.next_catalog(state, self.get_catalog(self.catalog['name']))
                state['catalogs']['candidate']['uid'] = uid
                self.persist(state, 'catalog-ready', candidateCatalogUID=uid)
            else:
                require(state['stage'] == 'catalog-ready', 'Unexpected phase before Helm')
            self.next_catalog(state, self.get_catalog(self.catalog['name']))
        else:
            require(state['stage'] == 'prepared', 'Unexpected phase for unchanged Catalog')
        self.original_checks(catalog_file)
        if self.recovery:
            require(self.recovery_baseline() == (state['originalSQL'], state['suspendedSources']),
                    'Original carrier recovery baseline changed before Helm')
        else:
            require(self.business_read() == state['originalSQL'], 'Original business data changed before Helm')
        require(
            self.guarded_uids(self.contract['protectedResources']) == state['guardedUIDs']
            and {k: v['uid'] for k, v in self.workloads('previous', state['originalCatalog']).items()}
            == state['deploymentUIDs']
            and self.metadata_read() == state['originalMigrations'],
            'Original workload, storage or migration changed before Helm',
        )
        if review is not None:
            check_contract(migration_review(self.package, self.source, self.site, self.original,
                                            self.preview['changes']), self.preview, self.contract)
        self.window()
        args = [
            self.helm,
            'upgrade',
            self.name,
            str(self.chart),
            '-n',
            self.ns,
            '--reset-values',
            '-f',
            str(self.values_file),
            '--wait',
            '--timeout',
            '8m',
            '--history-max',
            '0',
            '--description',
            'neon-control-upgrade ' + state['id'],
        ]
        self.confirm_sizing_pool(state, catalog_file)
        self.persist(state, 'helm-submitted')
        with (self.op / 'helm.private.log').open('xb') as log:
            rc = subprocess.run(
                args, env=self.env, stdout=log, stderr=subprocess.STDOUT, timeout=540
            ).returncode
        self.persist(state, 'helm-returned', helmExit=rc)
        return self.observe_apply(state)

    def observe_apply(self, state):
        report = self.inspect(state)
        if state['stage'] in ('helm-submitted', 'helm-returned'):
            if 'carrierRecoveryPending' in report:
                self.persist(state, 'catalog-deployed-recovery-pending', catalogVerified=report['carrierRecoveryPending'])
            elif 'verified' in report:
                self.persist(state, 'verified-ready-to-exit', verified=report['verified'])
            report['stage'] = state['stage']
        return report

    def console_get(self, args):
        return run(['kubectl', '--request-timeout=12s', '-n', self.ns, *args], env=self.env)

    def console_binding(self, values):
        binding, ca = certificate_binding(safe_path(self.contract['consoleCertificateState']), self.config['name'],
                                          self.original, values, self.console_get)
        binding['login'] = login_binding(values, self.ns, self.install_receipt, self.console_get)
        require(binding == self.console, 'Prepared Console identity or original credential source changed')
        return ca

    def branch_binding(self, values):
        proof, ca = branch_binding(self.contract['branchState'],self.contract['branchTarget'],self.package,self.config,
                                   self.original,self.install_receipt,values,self.console_get)
        require(proof==self.branch,'Prepared branch, Console or original Proxy identity changed')
        return ca

    def verify_console(self, state, retry_id=None, mfa_file=None):
        identity = self.console or self.branch
        require(identity and state['stage'] == 'verified-ready-to-exit', 'Verify the deployed candidate and original SQL first')
        self.verify_candidate(state, sealed=True)
        ca = self.console_binding(self.values) if self.console else self.branch_binding(self.values)
        if state.get('consoleVerified'):
            return self.inspect(state)
        attempts = state.setdefault('consoleAttempts', [])
        require((not attempts and retry_id is None) or (attempts and retry_id == attempts[-1]['id']),
                'Inspect the original Console attempt before explicitly starting a new login session')
        login = identity['login']
        projection = 'jsonpath={.metadata.uid}{"\\n"}{.data.admin-password}'
        uid, encoded = self.console_get(['get', 'secret', login['secret'], '-o', projection]).decode().split('\n')
        require(uid == login['uid'], 'Original Console credential identity changed')
        body = {'username':login['username'], 'password':base64.b64decode(encoded, validate=True).decode().strip()}
        require(body['password'], 'Missing original Console credential')
        if mfa_file:
            f = safe_path(mfa_file)
            require(f.is_file() and f.stat().st_uid == os.getuid() and not f.stat().st_mode & 0o077,
                    'MFA proof must come from the current operator private file')
            body['mfa_code'] = f.read_text().strip()
            require(re.fullmatch(r'[0-9]{6}', body['mfa_code']), 'Invalid current authenticator code')
        attempt = {'id':secrets.token_hex(16), 'startedUnix':time.time()}
        attempts.append(attempt)
        self.persist(state, state['stage'])
        proof = verify_session(identity, ca, body)
        proof.update(attempt=attempt['id'], observedUnix=time.time(), credentialUID=uid)
        self.verify_candidate(state, sealed=True)
        self.persist(state, state['stage'], consoleVerified=proof)
        return self.inspect(state)

    def verify_branch(self, state, fixture, retry_id=None, mfa_file=None):
        require(self.branch and fixture and state['stage']=='verified-ready-to-exit',
                'Verified release and original private order fixture required')
        self.window()
        require(digest(safe_path(fixture).read_bytes())==self.contract.get('branchOrderFixtureSHA256'),
                'Order fixture differs from the reviewed activation contract')
        if state.get('branchVerified'):
            return self.inspect(state)
        self.verify_console(state,retry_id,mfa_file)
        ca=self.branch_binding(self.values)
        proof=verify_original_order(self.branch,ca,fixture,self.contract['branchOrderFixtureSHA256'])
        self.verify_candidate(state,sealed=True)
        self.persist(state,state['stage'],branchVerified=proof)
        return self.inspect(state)

    def rollback_branch(self, state):
        require(self.branch and state['stage'] in ('helm-submitted','helm-returned','verified-ready-to-exit',
                                                  'rollback-submitted','rollback-returned','rollback-verified','rollback-exit-recorded'),
                'No unsettled branch activation owns this rollback')
        if state['stage'] in ('rollback-verified','rollback-exit-recorded'):
            return self.inspect(state)
        self.window()
        history, values, manifest=self.snap()
        revision=int(history['revision'])
        previous,target=state['previousRevision'],state['targetRevision']
        original_values=self.preview['original']['valuesSHA256']
        def value_digest(record):
            return digest(json.dumps(record,sort_keys=True,separators=(',',':')).encode())
        def check_original(inputs,rendered):
            require(value_digest(inputs)==original_values and manifest_digest(rendered,self.ns)==self.original['manifestDigest'],
                    'Original Helm values or manifest changed')
        def protected():
            self.verify_original_catalog(state)
            require(self.guarded_uids(self.contract['protectedResources'])==state['guardedUIDs'] and
                    self.metadata_read()==state['originalMigrations'],'Original protected identities or metadata changed')
        protected()
        if state['stage'] not in ('rollback-submitted','rollback-returned'):
            require(revision==target and history['status'] in ('deployed','failed') and history['chart']==self.preview['targetChart'],
                    'Resolve the original Helm revision to a terminal owned state before rollback')
            if history['status']=='deployed':
                require(history.get('description')=='neon-control-upgrade '+state['id'],'Target release is not owned by this operation')
            args=['--revision',str(target)]
            require(json.loads(self.helm_read('get','values',self.name,*args,'-o','json'))==self.values and
                    manifest_digest(self.helm_read('get','manifest',self.name,*args),self.ns)==self.preview['candidateManifestDigest'],
                    'Target rollback revision differs from the reviewed activation')
            args=['--revision',str(previous)]
            check_original(json.loads(self.helm_read('get','values',self.name,*args,'-o','json')),
                           self.helm_read('get','manifest',self.name,*args))
            self.persist(state,'rollback-submitted')
            command=[self.helm,'rollback',self.name,str(previous),'-n',self.ns,'--wait','--timeout','8m','--no-hooks']
            with (self.op/'rollback.private.log').open('xb') as log:
                rc=subprocess.run(command,env=self.env,stdout=log,stderr=subprocess.STDOUT,timeout=540).returncode
            self.persist(state,'rollback-returned',rollbackExit=rc)
            history,values,manifest=self.snap()
        require(int(history['revision'])==target+1 and history['status']=='deployed' and
                history.get('description')==f'Rollback to {previous}' and history['chart']==self.original['chart'],
                'Original rollback result is unconfirmed')
        check_original(values,manifest)
        protected()
        workloads=self.workloads('previous',state['originalCatalog'])
        require({key:row['uid'] for key,row in workloads.items()}==state['deploymentUIDs'] and
                self.business_read()==state['originalSQL'],'Original workloads or SQL did not recover')
        require(self.snap()[0]==history,'Rollback changed during original SQL verification')
        self.persist(state,'rollback-verified',rollback={'revision':target+1,'sql':state['originalSQL'],'observedUnix':time.time()})
        return self.inspect(state)

    def publish_console(self, state):
        if not self.console:
            return
        require(state['stage'] == 'maintenance-exit-recorded' and state['consoleVerified'],
                'Console migration is not settled')
        directory = private_state(self.op / 'console')
        ca = self.console_binding(self.values)
        dest = safe_path(private_state(directory / 'pki') / 'console-root.crt')
        if not dest.exists():
            with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as tmp:
                tmp.write(ca)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, dest)
        require(dest.read_bytes() == ca, 'Settled public Console CA differs')
        output = {'apiVersion':'neon-console-migration/v1', 'status':'activated', 'site':self.config['name'],
                  'clusterUID':self.original['clusterUID'], 'namespaceUID':self.original['namespaceUID'],
                  'release':self.name, 'revision':state['targetRevision'], 'operation':state['id'],
                  'previousRevision':state['previousRevision'], 'certificateOperation':self.console['certificateOperation'],
                  'certificateReceiptSHA256':self.console['certificateReceiptSHA256'], 'service':self.console['service'],
                  'consoleAccess':self.console['consoleAccess'], 'createdResources':self.console['createdResources'],
                  'verifiedLogin':state['consoleVerified'], 'manifestDigest':state['verified']['manifestDigest'],
                  'packages':state['packages'], 'maintenanceExit':state['exit']}
        path = safe_path(directory / 'receipt.json')
        if path.exists():
            require(read(path) == output, 'Previously published Console migration receipt differs')
        else:
            atomic_json(path, output)

    def finish(self, state, path):
        if state['stage']=='rollback-exit-recorded':
            require(state['exit']['sha256']==digest(safe_path(path).read_bytes()),'Rollback maintenance evidence changed')
            return self.inspect(state)
        if state['stage'] == 'maintenance-exit-recorded':
            require(
                state['exit']['sha256'] == digest(safe_path(path).read_bytes()),
                'Maintenance exit evidence changed',
            )
            self.publish_console(state)
            return self.inspect(state)
        restored=state['stage']=='rollback-verified'
        if restored:
            require(self.inspect(state)['maintenanceExitReady'],'Original rollback must be settled before maintenance exit')
            final_revision,checked=state['rollback']['revision'],state['rollback']['observedUnix']
        else:
            require(state['stage']=='verified-ready-to-exit','The deployed revision and original business data are not verified')
            if self.recovery:
                require(self.recovered_successors(state) == state['resumedSuccessors'],
                        'Original resumed carriers changed before exit')
            self.verify_candidate(state, sealed=not self.recovery)
            require(not self.console or state.get('consoleVerified'),'Console login and CSRF settlement must complete first')
            require(not self.branch or state.get('branchVerified'),'The original branch business read must settle first')
            final_revision,checked=self.preview['targetRevision'],state['verified']['observedUnix']
        witness = read(path)
        for k, v in {
            'operation': state['id'],
            'clusterUID': self.original['clusterUID'],
            'namespaceUID': self.original['namespaceUID'],
            'release': self.name,
            'revision': final_revision,
            'maintenance': state['maintenance'],
        }.items():
            require(witness[k] == v, 'Maintenance release witness belongs to a different operation')
        require(
            witness['status'] == 'released'
            and checked <= witness['observedUnix'] <= time.time()
            and isinstance(witness['reference'], str)
            and witness['reference'],
            'Invalid external maintenance release receipt',
        )
        self.persist(
            state,
            'rollback-exit-recorded' if restored else 'maintenance-exit-recorded',
            exit={
                'sha256': digest(safe_path(path).read_bytes()),
                'reference': witness['reference'],
                'observedUnix': witness['observedUnix'],
            },
        )
        if not restored:
            self.publish_console(state)
        return self.inspect(state)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('apply', 'inspect', 'verify-console', 'verify-branch', 'rollback-branch', 'verify-recovery', 'finish'))
    parser.add_argument('--site-operation', required=True, type=Path)
    parser.add_argument('--package', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--preview', required=True, type=Path)
    parser.add_argument('--contract', required=True, type=Path)
    parser.add_argument('--catalog-file', type=Path)
    parser.add_argument('--exit-receipt', type=Path)
    parser.add_argument('--retry-console-attempt', help='仅在上一登录回执未知时，引用该次原操作的 ID')
    parser.add_argument('--mfa-code-file', type=Path, help='已启用 MFA 的原账号本期验证码私有文件')
    parser.add_argument('--branch-order-fixture', type=Path, help='受审批的原分支订单私有读回输入')
    args = parser.parse_args()
    os.umask(0o077)
    site = Site(args.package, args.site_operation, args.preview, args.contract)
    with lock_state(site.install, readonly=args.action == 'inspect'):
        if args.action == 'apply':
            result = site.apply(args.catalog_file)
        else:
            state = read(site.op / 'receipt.json')
            require(state['binding'] == site.binding, 'Operation input identity changed')
            if args.action == 'inspect':
                result = site.inspect(state)
            elif args.action == 'verify-console':
                result = site.verify_console(state, args.retry_console_attempt, args.mfa_code_file)
            elif args.action == 'verify-branch':
                result = site.verify_branch(state,args.branch_order_fixture,args.retry_console_attempt,args.mfa_code_file)
            elif args.action == 'rollback-branch':
                result = site.rollback_branch(state)
            elif args.action == 'verify-recovery':
                result = site.verify_recovery(state)
            else:
                result = site.finish(state, args.exit_receipt)
    print(json.dumps(result, ensure_ascii=False))
    if args.action == 'apply' and not (result['maintenanceExitReady'] or result.get('maintenanceExit')
                                       or result.get('consoleVerificationRequired') or result.get('branchVerificationRequired')
                                       or result.get('carrierRecoveryPending')):
        raise SystemExit(2)


if __name__ == '__main__':
    main()
