"""Local POSIX journal for one gateway release, shared by all its operators.

The caller independently approves each step, verifies live state while holding
the lock, and retains the approved digests outside this directory. A receipt is
the exact result of a transition verifier. Never infer success from an exit code.
"""
from contextlib import contextmanager
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
import re
import stat

import standard_gateway_transition as gw


def _need(ok, message):
    if not ok:
        raise ValueError(message)


def _hex(value, length=64):
    return (type(value) is str and len(value) == length and
            re.fullmatch('[0-9a-f]+', value) and int(value, 16) != 0)


def _positive(value):
    return type(value) is int and value > 0


def _wire(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _scope(cluster_uid, namespace, release):
    for text in (cluster_uid, namespace, release):
        _need(type(text) is str and re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,252}', text),
              'Invalid gateway release identity')
    return dict(clusterUID=cluster_uid, namespace=namespace, release=release)


def _route(route):
    _need(type(route) is dict and set(route) == {'generation', 'rollout', 'traffic', 'pods', 'containers'}
          and _positive(route['generation']) and _positive(route['rollout']) and _hex(route['traffic']),
          'Invalid gateway route')
    for key in ('pods', 'containers'):
        items = route[key]
        _need(type(items) is list and items and all(_hex(item) for item in items)
              and items == sorted(set(items)), 'Invalid gateway runtime identifiers')
    _need(len(route['pods']) == len(route['containers']), 'Incomplete gateway rollout')


def _original(scope, plan):
    # Persist only the public plan produced by prepare(), never the input values,
    # manifest, full live objects, environment, chart bytes or credential data.
    _need(set(plan) == {'original', 'originalRoute', 'originalRouteSHA256', 'chartSHA256',
                        'deploymentSpecSHA256', 'manifestSHA256', 'selector'}, 'Unexpected plan fields')
    lock = plan['original']
    _need(set(lock) == set(scope) | {'revision', 'namespaceUID', 'uids', 'image', 'valuesSHA256',
          'historySHA256', 'chartSHA256', 'manifestSHA256', 'deploymentSpecSHA256', 'serviceSpecSHA256'}
          and scope.items() <= lock.items() and _positive(lock['revision'])
          and set(lock['uids']) == {'Deployment', 'Service'}
          and lock['uids']['Deployment'] != lock['uids']['Service']
          and all(type(v) is str and re.fullmatch('[A-Za-z0-9._-]{1,253}', v)
                  for v in (lock['namespaceUID'], *lock['uids'].values()))
          and re.fullmatch(r'[a-zA-Z0-9._:/-]+@sha256:[0-9a-f]{64}', lock['image'])
          and set(plan['selector']) == {'chartSHA256', 'manifestSHA256', 'serviceSpecSHA256'},
          'Gateway plan does not bind this release')
    for part in (plan, lock, plan['selector']):
        _need(all(_hex(v) for k, v in part.items() if k.endswith('SHA256')), 'Invalid plan hash')
    _route(plan['originalRoute'])
    _need(plan['originalRouteSHA256'] == plan['originalRoute']['traffic'], 'Original traffic differs')
    return gw._point(plan, lock['revision'], 0, plan['originalRoute'], lock['historySHA256'])


def _target(state, action):
    plan, before = state['plan'], state['confirmed']
    status = state['status']
    _need(status in ('READY', 'ACTIVE', 'REVERSING'), 'Resolve the original gateway operation')
    stage = before['stage']
    base = plan['original']['revision']
    if status == 'ACTIVE' and stage == 3:
        # 已切换的网关沿用同一计划与同一选择器。只允许原位更新，或撤回最近的一次更新。
        _need(before['bindingSHA256'] == state['binarySHA256'], 'Lost active gateway binding')
        if action == 'binary':
            return stage, None
        if action == 'rollback' and 'previousBinary' in state:
            previous = state['previousBinary']
            _need(previous['stage'] == stage and previous['revision'] + 1 == before['revision'],
                  'Non-adjacent gateway binary')
            return stage, previous['revision']
    if action == 'rollback':
        _need(1 <= stage <= 3 and before['revision'] - base in range(stage, 7 - stage, 2),
              'Gateway rollback would skip a stage')
        return stage - 1, base + stage - 1
    _need(status == 'READY' and stage < 3 and before['revision'] == base + stage
          and action == ('labels', 'selector', 'binary')[stage], 'Unexpected gateway phase')
    return stage + 1, None


def rollback_intent(state):
    """Recover the exact prepare_rollback() result for verify_rollback()."""
    item = state['pending']
    _need(item and item['action'] == 'rollback', 'No pending gateway rollback')
    return dict(fromReceipt=deepcopy(state['confirmed']), targetRevision=item['targetRevision'],
                targetSHA256=item['bindingSHA256'])


def _intent(state, request_id, action, approval, preview, binding, artifact=None):
    stage, target = _target(state, action)
    plan, before = state['plan'], state['confirmed']
    _need(_hex(request_id, 32) and _hex(approval) and _hex(preview) and approval != preview
          and _hex(binding), 'Invalid operation identity or approval')
    if stage != 3:
        _need(binding == gw.digest(gw._binding(plan, stage)), 'Incorrect chart or rollback binding')
    elif action == 'rollback':
        _need(binding == state['previousBinary']['bindingSHA256'], 'Incorrect previous binary')
    elif before['stage'] == stage:
        _need(binding != before['bindingSHA256'], 'Repeated gateway binding')
    extra = {}
    if action == 'binary' and before['stage'] == 3:
        _need(_hex(artifact), 'Missing approved gateway artifact')
        extra['artifactSHA256'] = artifact
    return dict(requestID=request_id, action=action, planSHA256=gw.digest(plan),
                fromReceiptSHA256=gw.digest(before), revision=before['revision'] + 1,
                stage=stage, targetRevision=target, bindingSHA256=binding,
                approvalSHA256=approval, previewSHA256=preview, **extra)


def _verify_point(state, receipt):
    intent, before = state['pending'], state['confirmed']
    route = receipt['route']
    _route(route)
    history = receipt['historySHA256']
    _need(_hex(history) and history != before['historySHA256'], 'Missing new release history')
    expected = dict(planSHA256=intent['planSHA256'], revision=intent['revision'],
                    stage=intent['stage'], historySHA256=history, route=route,
                    routeSHA256=route['traffic'], bindingSHA256=intent['bindingSHA256'])
    _need(_wire(expected) == _wire(receipt), 'Gateway receipt differs from its intent')
    if {before['stage'], intent['stage']} == {1, 2}:
        _need(_wire(route) == _wire(before['route']), 'Backends changed during selector operation')
    else:
        gw._turnover(before['route'], route)


def replay(scope, events):
    """Validate all sequence numbers, bindings and original outcomes without I/O."""
    scope = _scope(scope['clusterUID'], scope['namespace'], scope['release'])
    state = dict(scope=scope, status='EMPTY', sequence=0, head=gw.digest(dict(schema=1, scope=scope)),
                 plan=None, confirmed=None, pending=None, lastResult=None, binarySHA256=None)
    approvals, requests, evidence = set(), set(), set()
    intent_hash = None
    for seq, row in enumerate(events, 1):
        _need(set(row) == {'sequence', 'previous', 'kind', 'body'} and type(row['sequence']) is int
              and row['sequence'] == seq and row['previous'] == state['head'], 'Gateway chain mismatch')
        body, kind = row['body'], row['kind']
        if kind in ('plan', 'intent'):
            approval = body['approvalSHA256']
            _need(_hex(approval) and approval not in approvals, 'Missing or reused approval')
            approvals.add(approval)
        if kind == 'plan':
            _need(state['status'] in ('EMPTY', 'ROLLED_BACK') and
                  set(body) == {'plan', 'approvalSHA256'}, 'Unfinished gateway plan')
            point = _original(scope, body['plan'])
            if state['plan'] is not None:
                # A new attempt after a complete reversal needs its own approval.
                a, b = state['plan']['original'], body['plan']['original']
                _need(dict(a, revision=b['revision'], historySHA256=b['historySHA256']) == b and
                      all(state['confirmed'][k] == point[k] for k in ('revision', 'route', 'historySHA256')),
                      'Restart differs from verified rollback')
            state.update(status='READY', plan=body['plan'], confirmed=point,
                         pending=None, lastResult=None, binarySHA256=None)
        elif kind == 'intent':
            expected = _intent(state, body['requestID'], body['action'], approval,
                               body['previewSHA256'], body['bindingSHA256'], body.get('artifactSHA256'))
            _need(body['requestID'] not in requests and _wire(body) == _wire(expected),
                  'Duplicate request or changed intent')
            requests.add(body['requestID'])
            intent_hash = gw.digest(row)
            state.update(status='PENDING', pending=body, lastResult=None)
            if body['stage'] == 3:
                state['binarySHA256'] = body['bindingSHA256']
        elif kind == 'result':
            pending = state['pending']
            _need(state['status'] in ('PENDING', 'CHECK_ORIGINAL') and
                  set(body) == {'requestID', 'intentSHA256', 'status', 'evidenceSHA256', 'receipt'}
                  and body['requestID'] == pending['requestID'] and body['intentSHA256'] == intent_hash
                  and _hex(body['evidenceSHA256']) and body['evidenceSHA256'] not in evidence,
                  'Unbound gateway result')
            evidence.add(body['evidenceSHA256'])
            status, receipt = body['status'], body['receipt']
            if status == 'VERIFIED':
                _verify_point(state, receipt)
                if receipt['stage'] == 3 and state['confirmed']['stage'] == 3:
                    if pending['action'] == 'binary':
                        state['previousBinary'] = state['confirmed']
                    else:
                        state.pop('previousBinary')
                    status = 'ACTIVE'
                elif pending['action'] == 'rollback':
                    status = 'REVERSING' if receipt['stage'] else 'ROLLED_BACK'
                else:
                    status = 'ACTIVE' if receipt['stage'] == 3 else 'READY'
                state.update(confirmed=receipt, pending=None)
            else:
                _need(receipt is None and (status == 'FAILED' or
                      status == 'CHECK_ORIGINAL' and state['status'] == 'PENDING'),
                      'Invalid failure or duplicate unresolved result')
            state.update(lastResult=body, status=status)
        else:
            raise ValueError('Unknown gateway record')
        state.update(sequence=seq, head=gw.digest(row))
    return deepcopy(state)


class _Journal:
    def __init__(self, scope, store):
        self._scope = scope
        self._store = store

    def state(self):
        return replay(self._scope, self._store.read())

    def _append(self, kind, body, previous):
        rows = self._store.read()
        row = dict(sequence=len(rows) + 1, previous=previous, kind=kind, body=deepcopy(body))
        expected = replay(self._scope, rows + [row])
        self._store.append(row)
        _need(_wire(self.state()) == _wire(expected), 'Gateway journal readback failed')
        return expected

    def start(self, plan, approval_sha256, *, previous):
        """After prepare and verify_original. A plan never authorizes an operation."""
        return self._append('plan', dict(plan=plan, approvalSHA256=approval_sha256), previous)

    def intent(self, request_id, action, *, previous, approval_sha256, preview_sha256,
               binary=None, rollback=None):
        """Only a fresh successful return may precede the caller's single submission."""
        state = self.state()
        stage, target = _target(state, action)
        _need((binary is not None) == (stage == 3) and (rollback is not None) == (target is not None),
              'Unexpected prepared arguments')
        if stage == 3:
            if action == 'binary':
                key = 'selector' if state['confirmed']['stage'] == 2 else 'previousBinary'
                _need(_wire(binary.get(key)) == _wire(state['confirmed']),
                      'Binary does not match the accepted source')
            _need(all(_hex(binary[k]) for k in ('elfSHA256', 'chartSHA256', 'manifestSHA256',
                                               'deploymentSpecSHA256', 'valuesSHA256')),
                  'Invalid gateway binary binding')
        binding = gw.digest(gw._binding(state['plan'], stage, binary))
        artifact = (gw.digest(gw.binary_artifact(binary))
                    if action == 'binary' and state['confirmed']['stage'] == 3 else None)
        body = _intent(state, request_id, action, approval_sha256, preview_sha256, binding, artifact)
        if target is not None:
            _need(_wire(rollback) == _wire(rollback_intent(dict(state, pending=body))),
                  'Unconfirmed rollback target')
        return self._append('intent', body, previous)

    def result(self, request_id, *, previous, evidence_sha256, receipt=None, failed=False):
        """Record original evidence. An unknown result leaves the same intent pending."""
        state = self.state()
        _need(type(failed) is bool and not (failed and receipt is not None)
              and state['status'] in ('PENDING', 'CHECK_ORIGINAL'), 'No unresolved gateway request')
        source = state['lastResult']['intentSHA256'] if state['lastResult'] else state['head']
        status = 'FAILED' if failed else 'CHECK_ORIGINAL' if receipt is None else 'VERIFIED'
        body = dict(requestID=request_id, intentSHA256=source, status=status,
                    evidenceSHA256=evidence_sha256, receipt=receipt)
        return self._append('result', body, previous)


def _private(fd, directory):
    st = os.fstat(fd)
    _need(st.st_uid == os.geteuid() and (
        stat.S_ISDIR(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o700 if directory else
        stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600 and st.st_nlink == 1),
        'Unsafe gateway journal owner, type or permissions')
    return st


class _Store:
    """Never overwrite, unlink, truncate or repair an existing journal record."""
    def __init__(self, root, parent, name, fd):
        self.root, self.parent, self.name, self.fd = root, parent, name, fd
        self.pid = os.getpid()

    def check(self):
        _need(self.fd is not None and self.pid == os.getpid() and
              self.root.resolve(strict=True) == self.root and
              os.path.samestat(_private(self.parent, True), self.root.lstat()) and
              os.path.samestat(_private(self.fd, True), os.stat(
                  self.name, dir_fd=self.parent, follow_symlinks=False)), 'Gateway journal lock lost')

    def _file(self, name, raw=None):
        self.check()
        mode = os.O_RDONLY if raw is None else os.O_WRONLY | os.O_CREAT | os.O_EXCL
        fd = os.open(name, mode | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600, dir_fd=self.fd)
        try:
            st = _private(fd, False)
            _need(st.st_dev == os.fstat(self.fd).st_dev, 'Unexpected journal mount')
            if raw is None:
                _need(0 < st.st_size <= 1 << 20, 'Invalid record size')
                data = os.read(fd, st.st_size + 1)
                _need(len(data) == st.st_size, 'Partial gateway record')
            else:
                _need(os.write(fd, raw) == len(raw), 'Partial journal write')
                os.fsync(fd)
                data = raw
            _need(os.path.samestat(st, os.stat(name, dir_fd=self.fd, follow_symlinks=False))
                  and _private(fd, False).st_size == len(data), 'Changed gateway record')
            return data
        finally:
            os.close(fd)

    def read(self):
        self.check()
        names = set(os.listdir(self.fd))
        rows = []
        while names:
            prefix = '%08d' % (len(rows) + 1)
            pair = {prefix + '.json', prefix + '.sha256'}
            _need(pair <= names, 'Incomplete or unexpected gateway journal files')
            raw = self._file(prefix + '.json')
            row = json.loads(raw.decode('ascii'))
            _need(raw == _wire(row) + b'\n' and self._file(prefix + '.sha256') ==
                  (gw.digest(row) + '\n').encode(), 'Gateway journal checksum mismatch')
            rows.append(row)
            names -= pair
        self.check()
        return rows

    def append(self, row):
        prefix = '%08d' % row['sequence']
        raw = _wire(row) + b'\n'
        _need(len(raw) <= 1 << 20, 'Gateway record too large')
        self._file(prefix + '.json', raw)
        self._file(prefix + '.sha256', (gw.digest(row) + '\n').encode())
        os.fsync(self.fd)
        self.check()


@contextmanager
def locked(root, cluster_uid, namespace, release):
    """Use one fixed, pre-existing private state directory on the coordinating host."""
    scope = _scope(cluster_uid, namespace, release)
    path = Path(root)
    _need(path.is_absolute() and path.resolve(strict=True) == path, 'Unsafe journal directory')
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    parent = os.open(path, flags)
    try:
        _private(parent, True)
        name = 'gateway-' + gw.digest(scope)
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        os.fsync(parent)
        fd = os.open(name, flags, dir_fd=parent)
        store = _Store(path, parent, name, fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            store.check()
            log = _Journal(scope, store)
            log.state()
            yield log
            store.check()
        finally:
            store.fd = None
            os.close(fd)
    finally:
        os.close(parent)
