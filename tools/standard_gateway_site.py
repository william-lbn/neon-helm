"""Coordinate one approved gateway transition in a previously installed site.

Use the original installation directory and its original tools as the baseline.
Run this entry from the reviewed successor. Contract and authorization digests
come from the operator's independent release control. A preview never issues a
change. The only retry path after an intent is recovery of that exact ID.
"""
import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace

import standard_contract as standard
import standard_gateway_archive as archive
import standard_gateway_flow as flow
import standard_gateway_helm as helm
import standard_gateway_journal as journal
import standard_gateway_transition as gw
import standard_gateway_witness as witness


def _need(value):
    if not value:
        raise ValueError('Gateway site or operation could not be verified')


def _path(text):
    _need(type(text) is str and Path(text).is_absolute())
    path = standard.safe_path(text)
    _need(str(path) == text)
    return path


def _read(path):
    info = path.lstat()
    _need(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o022
          and info.st_uid in (os.geteuid(), 0) and 0 < info.st_size <= 8 << 20)
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        _need(os.path.samestat(info, os.fstat(fd)))
        data = stream.read(info.st_size + 1)
        end = path.lstat()
        _need(len(data) == info.st_size and os.path.samestat(info, end)
              and info.st_ctime_ns == end.st_ctime_ns)
    return data


def _document(path, pin):
    raw = _read(path)
    _need(journal._hex(pin) and sha256(raw).hexdigest() == pin)
    doc = helm._decode(raw)
    _need(type(doc) is dict)
    return doc


def _rollout_pin(document):
    # The externally reviewed file uses compact JSON, sorted keys and one LF.
    _need(type(document) is dict and document.get('schema') == 'standard-gateway-site/v2')
    pins = {'previousContractSHA256', 'planSHA256', 'planApprovalSHA256',
            'planHeadSHA256', 'witnessSHA256'}
    _need(set(document) == pins | {'schema', 'previousContract', 'readTimeoutSeconds', 'writeTimeoutSeconds'}
          and all(journal._hex(document[k]) for k in pins)
          and type(document['previousContract']) is str and document['previousContract']
          and journal._positive(document['readTimeoutSeconds'])
          and journal._positive(document['writeTimeoutSeconds']))
    return sha256(journal._wire(document) + b'\n').hexdigest()


def _intent_lineage(scope, events, pin=None):
    # 校验每一份原陈述，包括后续 binary 的目标制品。不得更换原合同或降级。
    for event in events:
        if event['kind'] == 'intent':
            statement = dict(event['body'])
            approval = statement.pop('approvalSHA256')
            statement.update(scope=scope, previous=event['previous'])
            if pin is not None:
                statement['rolloutContractSHA256'] = pin
            _need(gw.digest(statement) == approval)


def _lineage(rollout, lock, cursor, events, rows):
    """Read an already replayed journal and witness under both original locks."""
    pin = _rollout_pin(rollout)
    state = cursor['state']
    plan = state['plan']
    _need(plan and journal._wire(plan['original']) == journal._wire(lock)
          and gw.digest(plan) == rollout['planSHA256'])
    latest = next((e for e in reversed(events) if e['kind'] == 'plan'), None)
    _need(latest and gw.digest(latest) == rollout['planHeadSHA256']
          and latest['body']['approvalSHA256'] == rollout['planApprovalSHA256']
          and gw.digest(dict(scope=state['scope'], action='plan', previous=latest['previous'],
                             planSHA256=rollout['planSHA256'])) == rollout['planApprovalSHA256'])
    checkpoints = [row for row in rows if row['kind'] == 'checkpoint' and row['body'] == latest]
    _need(len(checkpoints) == 1 and gw.digest(checkpoints[0]) == rollout['witnessSHA256'])
    # Activation must start at the confirmed plan. Every later intent must
    # already bind this same successor contract. Never re-sign a v1 request.
    _intent_lineage(state['scope'], events[latest['sequence']:], pin)


def _recovery_reference(cursor, request=None, original=None):
    """Correlate original-command evidence. Live Helm state cannot replace it."""
    ref = dict(requestID=cursor['request'], intentSHA256=cursor['intent'],
               claimSHA256=cursor['claim'], returnedSHA256=cursor['returned'])
    if request is None:
        return ref
    _need(cursor['state']['status'] in ('PENDING', 'CHECK_ORIGINAL')
          and request['previous'] == cursor['state']['head'] and request['requestID'] == ref['requestID']
          and journal._hex(ref['intentSHA256']) and journal._hex(ref['claimSHA256']))
    seen = cursor['observation']
    observed = seen['body']['status'] if seen else None
    if original is None:
        # A process may have stopped after obtaining the original result but
        # before both full live reads converged. Only repeat those reads.
        _need(journal._hex(ref['returnedSHA256']) or observed in ('SUCCEEDED', 'FAILED'))
    else:
        _need(not ref['returnedSHA256'] and observed in (None, 'UNKNOWN'))
        witness._observation(ref['requestID'], ref['intentSHA256'], ref['claimSHA256'], None, original)
    return ref


def _contract(doc):
    _need(set(doc) == {'schema', 'site', 'state', 'originalTools', 'receiptSHA256',
                      'lock', 'artifact', 'tools', 'archives', 'witness', 'timeoutSeconds'}
          and doc['schema'] == 'standard-gateway-site/v1' and journal._hex(doc['receiptSHA256'])
          and type(doc['timeoutSeconds']) is int and doc['timeoutSeconds'] > 0)
    for field in ('site', 'state', 'originalTools', 'archives', 'witness'):
        _path(doc[field])
    tools = doc['tools']
    _need(set(tools) == {'helm', 'kubectl', 'kubeconfigSHA256'} and journal._hex(tools['kubeconfigSHA256']))
    for name in ('helm', 'kubectl'):
        tool = tools[name]
        _need(set(tool) == {'path', 'sha256'} and journal._hex(tool['sha256'])
              and helm._digest_file(_path(tool['path'])) == tool['sha256'])
    artifact = doc['artifact']
    _need(set(artifact) == {'chartSHA256', 'elfSHA256', 'image'} and
          all(journal._hex(artifact[k]) for k in ('chartSHA256', 'elfSHA256')))
    lock = doc['lock']
    scope = journal._scope(lock['clusterUID'], lock['namespace'], lock['release'])
    _need(journal._positive(lock['revision']) and lock['chartSHA256'] in gw.ORIGINALS)
    return scope


def _same_lock(state, held):
    before = os.fstat(held.fileno())
    _need(os.path.samestat(before, (state/'lock').lstat()) and before.st_nlink == 1 and
          stat.S_ISREG(before.st_mode) and stat.S_IMODE(before.st_mode) == 0o600 and
          before.st_uid == os.getuid())


@contextmanager
def _site_lock(state, *, initialize):
    # Early installations persist the receipt but do not retain the lock.
    # Only first planning may initialize it, using the standard installer lock.
    path = state / 'lock'
    if os.path.lexists(path):
        info = path.lstat()
        _need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    else:
        _need(initialize)
    with standard.lock_state(state) as held:
        _same_lock(state, held)
        yield held
        _same_lock(state, held)


@contextmanager
def _installed(doc, *, initialize=False):
    state = standard.private_state(_path(doc['state']), readonly=True)
    # No creation on an unrelated directory or on an incomplete installation.
    receipt = state / 'receipt.json'
    pin = doc['receiptSHA256']
    report = _document(receipt, pin)
    tools = _path(doc['originalTools'])
    _need(tools.parent.name == 'tools' and tools.is_file() and
          report.get('inputSet', {}).get('files', {}).get('tools/' + tools.name) ==
          sha256(_read(tools)).hexdigest())
    _need(report.get('status') == 'installed' and report.get('clusterUID') == doc['lock']['clusterUID']
          and report.get('inputSHA256') == sha256(_read(_path(doc['site']))).hexdigest())
    with _site_lock(state, initialize=initialize) as held:
        receipt = state/'receipt.json'
        report = _document(receipt, doc['receiptSHA256'])
        site_file = _path(doc['site'])
        raw = _read(site_file)
        config = helm._decode(raw)
        uid = doc['lock']['clusterUID']
        _need(config['apiVersion'] == 'neon-standard-site/v1' and
              report['apiVersion'] == 'neon-standard-site-receipt/v1' and
              report['status'] == 'installed' and report['site'] == config['name'] and
              report['inputSHA256'] == sha256(raw).hexdigest() and report['clusterUID'] == uid)
        source = standard.OperationContract(site_file, config, report, tools=tools)
        release = config['releases']['gateway']['release']
        ns = config['namespaces']['workload']
        _need(release == doc['lock']['release'] and ns == doc['lock']['namespace'])
        config_path = _path(config['kubeconfig'])
        _need(helm._digest_file(config_path) == doc['tools']['kubeconfigSHA256'])
        site = SimpleNamespace(lock=held, report=report, state=state, readonly=True,
                               entries={'gateway': dict(namespace=ns, release=release)},
                               kubeconfig=config_path)
        def check():
            _same_lock(state, held)
            _need(_document(receipt, pin) == report)
            source.check(uid)
        check()
        yield site, check
        check()


def _binding(root, pin, data=None):
    # The selector receipt and runtime binding are private. The journal and
    # the public status contain their digest only. Recovery cannot invent one.
    _need(journal._hex(pin))
    path = root / ('gateway-binary-' + pin + '.json')
    if data is not None:
        _need(type(data) is dict and gw.digest(data) == pin)
        if not os.path.lexists(path):
            with path.open('xb') as out:
                os.fchmod(out.fileno(), 0o600)
                out.write(journal._wire(data))
                out.flush()
                os.fsync(out.fileno())
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    info = path.lstat()
    _need(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1)
    return _document(path, pin)


def _inputs(root, state, action, archives, artifact, request, *, preview):
    if 'artifact' in request:
        _need(preview and action == 'binary' and state['status'] == 'ACTIVE')
    if action == 'binary':
        if state['status'] == 'ACTIVE':
            # 新目标仅来自独立预演。正式请求只准重读审批摘要所指的私有绑定。
            current = _binding(root, state['binarySHA256'])
            if preview:
                _need('artifact' in request)
                target = request['artifact']
            else:
                saved = _binding(root, request['bindingSHA256'])
                target = gw.binary_artifact(saved)
            _need(artifact['chartSHA256'] == current['chartSHA256'] == target['chartSHA256'])
            return dict(binary=current, artifact=target, chart=archives.target())
        return dict(artifact=artifact, chart=archives.target())
    if action == 'rollback' and state['confirmed']['stage'] == 3:
        args = dict(binary=_binding(root, state['binarySHA256']))
        if 'previousBinary' in state:
            args['target_binary'] = _binding(root, state['previousBinary']['bindingSHA256'])
        return args
    return {}


def _request(operation, request, authorization):
    _need(type(request) is dict)
    if operation == 'authorize':
        _need(journal._hex(authorization) and gw.digest(request) == authorization)
        _need(request['action'] in ('plan', 'labels', 'selector', 'binary', 'rollback'))
        return
    _need(authorization is None)
    if operation in ('status', 'plan'):
        _need(not request)
    elif operation == 'checkpoint':
        _need(set(request) == {'previous'} and journal._hex(request['previous']))
    elif operation == 'preview':
        expected = {'action', 'requestID'}
        if 'artifact' in request:
            item = request['artifact']
            _need(request.get('action') == 'binary' and type(item) is dict
                  and set(item) == {'image', 'elfSHA256', 'chartSHA256'}
                  and type(item['image']) is str and journal._hex(item['elfSHA256'])
                  and journal._hex(item['chartSHA256']))
            expected.add('artifact')
        _need(set(request) == expected and journal._hex(request['requestID'], 32)
              and request['action'] in ('labels', 'selector', 'binary', 'rollback'))
    else:
        _need(operation == 'recover' and set(request) == {'previous', 'requestID'}
              and journal._hex(request['previous']) and journal._hex(request['requestID'], 32))


def _status(state):
    pending = state['pending']
    confirmed = state['confirmed']
    return dict(status=state['status'], head=state['head'], sequence=state['sequence'],
                revision=confirmed['revision'] if confirmed else None,
                stage=confirmed['stage'] if confirmed else None,
                unresolvedRequest=pending['requestID'] if pending else None)


class _SiteHelm(helm.GatewayHelm):
    def _run(self, tool, args, body=None, *, write=False):
        if write:
            self.site.recheck()
        return super()._run(tool, args, body, write=write)


def _dispatch(site, log, io, doc, operation, request, authorization):
    _request(operation, request, authorization)
    state = log.state()
    if operation == 'status':
        return _status(state)
    if operation == 'recover':
        pending = state['pending']
        _need(pending and pending['requestID'] == request['requestID'] and state['head'] == request['previous'])
        binary = _binding(site.state, pending['bindingSHA256']) if pending['stage'] == 3 else None
        result = flow.recover(log, io, previous=request['previous'], request_id=request['requestID'], binary=binary)
        return _status(result)
    _need(state['pending'] is None)
    if operation == 'plan':
        return dict(unsigned=flow.prepare_plan(log, io, lock=doc['lock']))
    action = request['action']
    if action == 'plan':
        return _status(flow.start(log, io, lock=doc['lock'], approval=request, approval_sha256=authorization))
    _need(state['plan']['original'] == doc['lock'])
    arguments = _inputs(site.state, state, action, io.archives, doc['artifact'], request,
                        preview=operation == 'preview')
    if operation == 'preview':
        statement, binary = flow.prepare_step(log, io, request_id=request['requestID'], action=action, **arguments)
        if binary is not None:
            _binding(site.state, statement['bindingSHA256'], binary)
        return dict(unsigned=statement)
    if action == 'binary':
        _binding(site.state, request['bindingSHA256'])
    site.readonly = False
    try:
        return _status(flow.step(log, io, approval=request, approval_sha256=authorization, **arguments))
    finally:
        site.readonly = True


def _lookup(original, operation, request):
    """Bind a separately attested outcome to the exact intent and durable claim."""
    if original is None:
        return None
    _need(operation == 'recover' and original['requestID'] == request['requestID'])

    def lookup(rid, intent, claim):
        _need(original['requestID'] == rid and original['intentSHA256'] == intent
              and original['claimSHA256'] == claim)
        # The witness checks outcome shape, status and evidence pins again on replay.
        return original
    return lookup


def coordinate(doc, operation, request, authorization=None, *, original=None):
    """The hash of the entire contract must be verified before calling this."""
    _request(operation, request, authorization)
    verify = None
    reference = {}
    limits = {}
    if doc.get('schema') == 'standard-gateway-site/v2':
        rollout = doc
        pin = _rollout_pin(rollout)
        _need(operation != 'plan' and request.get('action') != 'plan')
        if operation == 'authorize':
            _need(request.get('rolloutContractSHA256') == pin)
        # Inherit the exact installation, original archive, tools, witness,
        # approved artifact and release lock. A v2 envelope cannot replace them.
        doc = _document(_path(rollout['previousContract']), rollout['previousContractSHA256'])
        limits = dict(timeout=rollout['readTimeoutSeconds'], write_timeout=rollout['writeTimeoutSeconds'],
                      rollout_contract_sha256=pin)

        def verify(cursor, events, rows):
            _lineage(rollout, doc['lock'], cursor, events, rows)
            if operation == 'recover':
                _recovery_reference(cursor, request, original)
            elif operation == 'status' and cursor['state']['pending']:
                reference.update(_recovery_reference(cursor))
    scope = _contract(doc)
    lookup = _lookup(original, operation, request)
    with _installed(doc, initialize=operation == 'plan') as (site, check):
        site.recheck = check
        if operation != 'plan':
            _need((site.state / ('gateway-' + gw.digest(scope))).is_dir())
        with journal.locked(site.state, scope['clusterUID'], scope['namespace'], scope['release']) as log:
            if verify is None and log.state()['status'] != 'EMPTY':
                # v2 已签操作不能在后续换回缺失 rollout 合同的 v1 调用。
                def verify(cursor, events, rows):
                    _intent_lineage(scope, events)
            with witness.locked(doc['witness'], log, lookup=lookup, inspect_only=operation == 'status',
                                verify_existing=verify) as external:
                if operation in ('status', 'checkpoint'):
                    state = log.state()
                    if operation == 'checkpoint':
                        _need(request['previous'] == state['head'])
                        external.checkpoint(state)
                    result = dict(_status(state), needsCheckpoint=external.needs_checkpoint())
                    if reference:
                        result['recoveryReference'] = reference
                    return result
                _need(operation == 'recover' or not external.needs_checkpoint())
                archives = archive.GatewayArchives(doc['archives'], log, doc['artifact'])
                io = _SiteHelm(site, doc['lock'], tools=doc['tools'], archives=archives,
                               evidence=external, work=site.state,
                               **(limits or dict(timeout=doc['timeoutSeconds'])))
                if operation != 'status':
                    _need(io._identity() == {k: doc['lock'][k] for k in ('clusterUID', 'namespaceUID')})
                check()
                return _dispatch(site, log, io, doc, operation, request, authorization)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['status', 'checkpoint', 'plan', 'preview', 'authorize', 'recover'])
    parser.add_argument('--contract', required=True)
    parser.add_argument('--contract-sha256', required=True)
    parser.add_argument('--request')
    parser.add_argument('--approval-sha256')
    parser.add_argument('--original', help='Independent original command receipt for recovery only')
    parser.add_argument('--original-sha256', help='Receipt digest from independent release control')
    args = parser.parse_args()
    try:
        doc = _document(_path(args.contract), args.contract_sha256)
        if doc.get('schema') == 'standard-gateway-site/v2':
            _need(_rollout_pin(doc) == args.contract_sha256)
        req = helm._decode(_read(_path(args.request))) if args.request else {}
        _need((args.original is None) == (args.original_sha256 is None))
        original = _document(_path(args.original), args.original_sha256) if args.original is not None else None
        answer = coordinate(doc, args.operation, req, args.approval_sha256, original=original)
    except Exception:
        # Neither process output nor private artifacts belong on the console.
        parser.exit(1, 'Gateway operation unconfirmed. Inspect the original journal and witness.\n')
    print(json.dumps(answer, allow_nan=False, sort_keys=True))


if __name__ == '__main__':
    main()
