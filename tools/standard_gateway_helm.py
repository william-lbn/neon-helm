"""Site-scoped I/O for the gateway transition. Never send a follow-up write on recovery.

The coordinator holds the existing site lock and the gateway journal lock.
Supply an independent, immutable chart archive and an out-of-cluster evidence
store. Shared release writers must use one coordinator and the same state root.
"""
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import re
import stat
import subprocess

import standard_gateway_transition as gw


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _unique(items):
    data = dict(items)
    _require(len(data) == len(items), 'Duplicate key in gateway observation')
    return data


def _decode(raw):
    data = json.loads(raw, object_pairs_hook=_unique)
    gw.digest(data)  # Reject NaN and infinity before comparing a server response.
    return data


def _wire(values):
    data = json.dumps(values, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    _require(type(values) is dict and len(data) < 1 << 20, 'Unexpected gateway values')
    return data


def _name(value):
    _require(type(value) is str and re.fullmatch('[a-z0-9]([-a-z0-9]*[a-z0-9])?', value)
             and len(value) <= 63, 'Invalid gateway release identity')
    return value


def _inventory(data, api, kind, namespace):
    # Typed lists may omit TypeMeta on their children. Do not infer any other fields.
    _require(data['apiVersion'] == api and data['kind'] == kind + 'List'
             and data['metadata'].get('remainingItemCount') in (None, 0)
             and not data['metadata'].get('continue') and data['metadata'].get('resourceVersion')
             and type(data['items']) is list, 'Partial gateway inventory')
    for item in data['items']:
        _require(item.setdefault('apiVersion', api) == api and item.setdefault('kind', kind) == kind
                 and item['metadata']['namespace'] == namespace, 'Foreign inventory item')
    return data


def _revision(rows, first):
    _require(type(rows) is list and type(first) is int and first > 0 and first <= len(rows) <= first + 6,
             'Gateway history incomplete or outside approved transitions')
    gw._history({'history': rows}, len(rows))
    return len(rows)


def _history_limits(first, state):
    current = state['confirmed']
    if current and current['stage'] == 3:
        last = state['pending']['revision'] if state['pending'] else current['revision']
        _require(current['revision'] >= first and last in (current['revision'], current['revision'] + 1),
                 'Gateway request advanced beyond one operation')
        return current['revision'], last
    return first, first + 6


def _digest_file(path):
    info = path.lstat()
    _require(path.is_absolute() and path.resolve(strict=True) == path and stat.S_ISREG(info.st_mode)
             and not info.st_mode & 0o022, 'Untrusted gateway tool')
    with path.open('rb') as stream:
        return sha256(stream.read()).hexdigest()


@contextmanager
def _chart(files, expected, root):
    _require(type(files) is dict and files and 'Chart.yaml' in files and gw.TEMPLATE in files
             and gw.chart_digest(files) == expected, 'Changed gateway package')
    with TemporaryDirectory(dir=root) as directory:
        dest = Path(directory)
        for key, raw in files.items():
            _require(type(key) is str and not set(key.split('/')) & {'', '.', '..'} and '\\' not in key
                     and type(raw) is bytes, 'Invalid chart member')
            path = dest / key
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with path.open('xb') as out:
                out.write(raw)
        copied = {p.relative_to(dest).as_posix(): p.read_bytes() for p in dest.rglob('*') if p.is_file()}
        _require(copied == files and gw.chart_digest(copied) == expected, 'Gateway chart materialization failed')
        yield str(dest)


class GatewayHelm:
    """Operate on a single locked installation, never an automatic install or uninstall."""

    write_timeout = None
    rollout_contract_sha256 = None

    def __init__(self, site, lock, *, tools, archives, evidence, work, timeout,
                 write_timeout=None, rollout_contract_sha256=None):
        self.lock = lock
        self.ns = _name(lock['namespace'])
        self.name = _name(lock['release'])
        self.first = lock['revision']
        self.work = Path(work)
        mode = self.work.lstat()
        _require(self.work.resolve(strict=True) == self.work and stat.S_ISDIR(mode.st_mode)
                 and stat.S_IMODE(mode.st_mode) == 0o700 and mode.st_uid == os.getuid(),
                 'Private local gateway workspace required')
        _require(type(timeout) is int and timeout > 0 and not site.lock.closed
                 and site.report['status'] == 'installed'
                 and site.entries['gateway']['namespace'] == self.ns
                 and site.entries['gateway']['release'] == self.name, 'Wrong site or unlocked gateway')
        _require((write_timeout is None and rollout_contract_sha256 is None)
                 or (type(write_timeout) is int and write_timeout > 0
                     and type(rollout_contract_sha256) is str
                     and re.fullmatch('[0-9a-f]{64}', rollout_contract_sha256)
                     and int(rollout_contract_sha256, 16)), 'Unbound gateway write budget')
        self.timeout = timeout
        self.write_timeout = write_timeout
        self.rollout_contract_sha256 = rollout_contract_sha256
        self.tools = tools
        self.site = site
        self.archives = archives
        self.evidence = evidence
        self._prepared = None
        self._pending = None

    def _run(self, tool, args, body=None, *, write=False):
        spec = self.tools[tool]
        executable = Path(spec['path'])
        cfg = Path(self.site.kubeconfig)
        _require(not self.site.lock.closed and _digest_file(executable) == spec['sha256']
                 and _digest_file(cfg) == self.tools['kubeconfigSHA256'], 'Site tool or kubeconfig changed')
        if write:
            _require(not self.site.readonly, 'Read-only site')
        # The normal site command stores stdout and stderr on errors. Never do that
        # here because Helm and Kubernetes can include values or credential data.
        env = dict(KUBECONFIG=str(cfg), HOME=str(self.work), LANG='C', LC_ALL='C',
                   HELM_NO_PLUGINS='1', PATH=os.defpath)
        command = [str(executable), *args]
        result = subprocess.run(command, input=body if body is not None else b'', env=env, shell=False,
                                stdout=subprocess.DEVNULL if write else subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=self._duration(write) + 30, check=False)
        _require(result.returncode == 0, 'Gateway command unsuccessful. Inspect the original request.')
        if not write:
            _require(0 < len(result.stdout) <= 64 << 20, 'Empty or excessive gateway response')
            return result.stdout

    def _helm(self, *args, body=None, write=False):
        return self._run('helm', ['-n', self.ns, *args], body, write=write)

    def _list(self, path):
        return _decode(self._run('kubectl', ['--request-timeout=' + str(self.timeout) + 's',
                                             '--cache-dir=/dev/null', 'get', '--raw=' + path]))

    def _identity(self):
        uids = {}
        for field, ns in (('clusterUID', 'kube-system'), ('namespaceUID', self.ns)):
            row = self._list('/api/v1/namespaces/' + ns)
            meta = row['metadata']
            _require(row['kind'] == 'Namespace' and row['apiVersion'] == 'v1' and meta['name'] == ns
                     and meta['uid'] == self.lock[field] and not meta.get('deletionTimestamp'),
                     'Cluster or namespace changed')
            uids[field] = meta['uid']
        return uids

    def _history(self):
        # 初次切换保留原六步边界。后续更新按已验日志的当前修订与唯一待决操作取完整历史。
        first, last = _history_limits(self.first, self.archives.log.state())
        rows = _decode(self._helm('history', self.name, '--max', str(last + 1), '-o', 'json'))
        _require(_revision(rows, first) <= last, 'Unapproved gateway revision')
        return rows

    def _live(self, rows):
        result = dict(self._identity(), history=rows)
        for key, api, kind in (
            ('services', 'v1', 'Service'), ('deployments', 'apps/v1', 'Deployment'),
            ('replicaSets', 'apps/v1', 'ReplicaSet'), ('pods', 'v1', 'Pod'),
            ('endpointSlices', 'discovery.k8s.io/v1', 'EndpointSlice'),
        ):
            prefix = '/api/v1/' if api == 'v1' else '/apis/' + api + '/'
            path = prefix + 'namespaces/' + self.ns + '/' + key.lower()
            if key == 'endpointSlices':
                path += '?labelSelector=kubernetes.io%2Fservice-name%3D' + self.name
            result[key] = _inventory(self._list(path), api, kind, self.ns)
        return result

    def inspect(self, revision=None):
        self._identity()
        rows = self._history()
        number = len(rows) if revision is None else revision
        _require(type(number) is int and self.first <= number <= len(rows), 'Invalid historical revision')
        args = [self.name, '--revision', str(number)]
        values = _decode(self._helm('get', 'values', *args, '-o', 'json'))
        manifest = self._helm('get', 'manifest', *args)
        # Historical chart bytes come from approved archives, never from
        # cluster Secrets or a reserialization of values. Do not execute a
        # template until its source hash has been established independently.
        chart = self.archives.read(self.lock, number)
        if number == self.first:
            _require(gw.chart_digest(chart) == self.lock['chartSHA256'] in gw.ORIGINALS, 'Unproven original chart')
        out = dict(values=values, manifest=manifest, revision=number, chart=chart)
        if revision is None:
            out['live'] = self._live(rows)
            if number == self.first:
                with _chart(chart, self.lock['chartSHA256'], self.work) as chart_dir:
                    out['rendered'] = self._helm('template', self.name, chart_dir, '--is-upgrade',
                                                 '-f', '-', body=_wire(values))
        _require(gw.digest(rows) == gw.digest(self._history()), 'History changed during gateway observation')
        return out

    def _duration(self, write):
        if write and self.write_timeout is not None:
            return self.write_timeout
        return self.timeout

    def _options(self, *, write=False):
        return ['--no-hooks', '--wait', '--timeout', str(self._duration(write)) + 's',
                '--history-max', '0']

    def _upgrade(self, chart, values, *, preview, expected_revision=None):
        _require(type(preview) is bool and (
            type(expected_revision) is int and expected_revision > 0 if preview else expected_revision is None
        ), 'Invalid gateway preview revision')
        data = _wire(values)
        with _chart(chart, gw.chart_digest(chart), self.work) as path:
            args = ['upgrade', self.name, path, '--reset-values', '-f', '-', *self._options(write=not preview)]
            if preview:
                out = _decode(self._helm(*args, '--dry-run=server', '-o', 'json', body=data))
                # Helm supplies the next revision and its actual user configuration.
                # Canonical bytes distinguish booleans, integers and floats in nested values.
                _require(type(out) is dict and out.get('name') == self.name and out.get('namespace') == self.ns
                         and type(out.get('version')) is int and out['version'] == expected_revision
                         and type(out.get('config')) is dict and _wire(out['config']) == data
                         and not out.get('hooks') and type(out.get('manifest')) is str, 'Unexpected Helm preview')
                return out['manifest'].encode()
            self._helm(*args, body=data, write=True)

    def preview(self, action, chart, values, *, target_revision=None):
        self._prepared = None
        self._identity()
        rows = self._history()
        if action == 'rollback':
            target = self.inspect(target_revision)
            _require(type(target_revision) is int and target_revision < len(rows)
                     and gw.digest(values) == gw.digest(target['values']), 'Gateway rollback values changed')
            self._helm('rollback', self.name, str(target_revision), '--dry-run', *self._options())
            # Rollback consumes an existing revision. The CLI prints a status
            # message, not a newly rendered release. Inspect that exact target.
            manifest = target['manifest']
            chart_sha = gw.chart_digest(target['chart'])
            _require(gw.chart_digest(chart) == chart_sha, 'Rollback archive changed')
        else:
            _require(action in ('labels', 'selector', 'binary') and target_revision is None,
                     'Unexpected gateway operation')
            chart_sha = gw.chart_digest(chart)
            manifest = self._upgrade(chart, values, preview=True, expected_revision=len(rows)+1)
        proof = dict(action=action, historySHA256=gw.digest(rows), revision=len(rows)+1,
                     chartSHA256=chart_sha, valuesSHA256=gw.digest(values), targetRevision=target_revision,
                     manifestSHA256=gw.manifest_digest(manifest, self.ns), clusterUID=self.lock['clusterUID'],
                     namespaceUID=self.lock['namespaceUID'], release=self.name, helmSHA256=self.tools['helm']['sha256'])
        _require(gw.digest(self._history()) == proof['historySHA256'], 'Gateway changed during preview')
        self._prepared = proof
        return dict(manifest=manifest, evidenceSHA256=gw.digest(proof))

    def checkpoint(self, state):
        # The independent witness must fail closed on forks and missing heads.
        _require(self.evidence.checkpoint(state) == state['head'], 'Unconfirmed external gateway checkpoint')
        self._pending = state['pending']

    def _consume(self, request, action, chart, values, target):
        pending, self._pending = self._pending, None
        proof, self._prepared = self._prepared, None
        _require(pending and proof and pending['requestID'] == request
                 and pending['action'] == proof['action'] == action and pending['revision'] == proof['revision']
                 and pending['targetRevision'] == proof['targetRevision'] == target
                 and pending['previewSHA256'] == gw.digest(proof), 'Gateway intent differs from preview')
        if action != 'rollback':
            _require(gw.chart_digest(chart) == proof['chartSHA256']
                     and gw.digest(values) == proof['valuesSHA256'], 'Gateway payload changed')
        self._identity()
        _require(gw.digest(self._history()) == proof['historySHA256'], 'Gateway changed after approval')
        # Claim must be a durable create-if-absent operation. Restarting the
        # process cannot turn a missing response into permission to resend.
        _require(self.evidence.claim(request, pending, proof) is True, 'Gateway submission already claimed')

    def apply(self, request_id, action, chart, values):
        _require(action in ('labels', 'selector', 'binary'), 'Not a gateway upgrade')
        self._consume(request_id, action, chart, values, None)
        self._upgrade(chart, values, preview=False)
        self.evidence.returned(request_id)

    def rollback(self, request_id, target_revision):
        self._consume(request_id, 'rollback', None, None, target_revision)
        self._helm('rollback', self.name, str(target_revision), *self._options(write=True), write=True)
        self.evidence.returned(request_id)

    def readback(self, request_id):
        # The transition verifier re-reads and reconciles running workloads.
        # The external return receipt on its own is never a rollout verdict.
        return self.evidence.readback(request_id)
