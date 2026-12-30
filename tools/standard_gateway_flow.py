"""One approved gateway operation per call under journal.locked().

The coordinator authenticates each external approval independently and pins its
canonical SHA-256. Discovery and preview produce unsigned facts only. Never use
their digest as the approval pin. The coordinator also authenticates the original
release lock and the site binary artifact, and retains the exact approved binary
binding privately for recovery. It must not persist input values or certificates.

The adapter owns a single release and serializes every writer. inspect() returns
revision, chart (relative paths to bytes), values (dict), manifest (bytes), live,
and rendered (bytes) only to reproduce the original revision. inspect(revision=n)
needs just the first four fields. preview(action, chart, values, target_revision=...)
returns manifest bytes and a stable evidenceSHA256 from a real preview.
apply(request_id, action, chart, values) and rollback(request_id, target_revision)
submit once. Values stay in memory and travel via stdin only. No automatic retry,
installation, rollback, or history truncation is permitted.

checkpoint(state) durably verifies or appends that exact public head outside the
journal, rejects forks, and raises on failure. If it fails after recording a final
result, reconcile that same journal head with the independent witness. Do not
submit the step again. readback(request_id) independently
checks the original result against the checkpointed intent and returns requestID,
status and evidenceSHA256. No output or exception from the adapter is forwarded.
"""
from copy import deepcopy
from functools import wraps

import standard_gateway_journal as journal
import standard_gateway_transition as gw


def _public(fn):
    @wraps(fn)
    def invoke(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            # Parser and client errors can contain raw documents and values.
            pass
        raise ValueError('Gateway ' + fn.__name__ + ' stopped. Check the original journal and request.')
    return invoke


def _require(ok):
    if not ok:
        raise ValueError('Inconsistent gateway evidence')


def _same(a, b):
    _require(journal._wire(a) == journal._wire(b))


def _checkpoint(log, io, state):
    if state['status'] != 'EMPTY':
        saved = io.checkpoint(deepcopy(state))
        _require(saved is None or saved is True)
    _same(log.state(), state)
    return state


def _approved(state, approval, pin):
    _require(type(approval) is dict and journal._hex(pin) and gw.digest(approval) == pin)
    _same(approval['scope'], state['scope'])
    _require(approval['previous'] == state['head'])


def _revision(row, number, expected):
    _require(type(row['revision']) is int and row['revision'] == number and
             type(row['values']) is dict and type(row['manifest']) is bytes and
             gw.chart_digest(row['chart']) == expected['chartSHA256'])


def _derive(lock, row):
    _revision(row, lock['revision'], lock)
    _require(type(row['rendered']) is bytes)
    return gw.prepare(lock['release'], lock['namespace'], row['revision'], row['values'],
                      row['manifest'], row['rendered'], row['chart'], row['live'], lock=lock)


def _common(state, action, plan):
    return dict(scope=deepcopy(state['scope']), previous=state['head'],
                action=action, planSHA256=gw.digest(plan))


def _plan(state, io, lock):
    _require(state['status'] in ('EMPTY', 'ROLLED_BACK') and state['scope'].items() <= lock.items())
    _, plan = _derive(lock, io.inspect())
    journal._original(state['scope'], plan)
    _same(plan['original'], lock)
    return _common(state, 'plan', plan), plan


@_public
def prepare_plan(log, io, *, lock):
    """Return only the unsigned plan statement for independent review."""
    return _plan(log.state(), io, lock)[0]


@_public
def start(log, io, *, lock, approval, approval_sha256):
    """Pin an approved plan. Does not submit a change."""
    state = log.state()
    approval = deepcopy(approval)
    _approved(state, approval, approval_sha256)
    _require(approval['action'] == 'plan')
    _checkpoint(log, io, state)
    statement, plan = _plan(state, io, lock)
    _same(statement, approval)
    _source(io.inspect(), plan, journal._original(state['scope'], plan), None)
    return _checkpoint(log, io, log.start(plan, approval_sha256, previous=state['head']))


def _chart(plan, stage, binary):
    return (plan['original'], plan, plan['selector'], binary)[stage]


def _source(row, plan, before, binary):
    stage = before['stage']
    _revision(row, before['revision'], _chart(plan, stage, binary))
    data = row['values'], row['manifest'], row['live']
    if stage == 0:
        gw.verify_original(plan, *data)
    else:
        gw._current(plan, stage, *data, before, binary)


def _historical(io, plan, stage, target, binary=None):
    row = io.inspect(revision=target)
    _revision(row, target, _chart(plan, stage, binary))
    gw._content(plan, stage, row['values'], row['manifest'], binary)
    return row


def _candidate(state, io, action, artifact, chart, binary, target_binary):
    plan, before = state['plan'], state['confirmed']
    stage, target = journal._target(state, action)
    if action == 'rollback' and stage == 3:
        _require(type(target_binary) is dict and
                 gw.digest(target_binary) == state['previousBinary']['bindingSHA256'])
    else:
        _require(target_binary is None)
    if action == 'binary':
        _require(type(artifact) is dict and type(chart) is dict)
    else:
        _require(artifact is None and chart is None)
    if before['stage'] == 3:
        _require(type(binary) is dict and gw.digest(binary) == state['binarySHA256'])
    else:
        _require(binary is None)
    current = io.inspect()
    _revision(current, before['revision'], _chart(plan, before['stage'], binary))
    values, manifest, live = current['values'], current['manifest'], current['live']
    prepared = rollback = None
    if action == 'labels':
        chart, derived = _derive(plan['original'], current)
        _same(derived, plan)
    elif action == 'selector':
        chart = gw.prepare_selector(plan, current['chart'], values, manifest, live, confirmed=before)
    elif action == 'binary':
        chart = deepcopy(chart)
        values, prepared = gw.prepare_binary(plan, values, manifest, live, confirmed=before,
                                             artifact=artifact, chart=chart, binary=binary)
    else:
        prepared = target_binary
        old = _historical(io, plan, stage, target, target_binary)
        rollback = gw.prepare_rollback(plan, values, manifest, live, confirmed=before, binary=binary,
                                       target_revision=target, target_values=old['values'],
                                       target_manifest=old['manifest'], target_binary=target_binary)
        values, chart = old['values'], old['chart']
    return deepcopy(chart), deepcopy(values), prepared, rollback


def _preview(state, io, action, request_id, artifact, chart, binary, target_binary):
    _require(journal._hex(request_id, 32))
    plan, before = state['plan'], state['confirmed']
    chart, values, prepared, rollback = _candidate(state, io, action, artifact, chart, binary, target_binary)
    stage, target = journal._target(state, action)
    proof = io.preview(action, deepcopy(chart), deepcopy(values), target_revision=target)
    _require(set(proof) == {'manifest', 'evidenceSHA256'} and type(proof['manifest']) is bytes
             and journal._hex(proof['evidenceSHA256']))
    rendered = proof['manifest']
    if action == 'labels':
        gw.verify_preview(plan, values, rendered, chart)
    elif action == 'selector':
        gw.verify_selector_preview(plan, values, rendered, chart)
    elif action == 'binary':
        gw.verify_binary_preview(plan, prepared, values, rendered, chart)
    else:
        gw._content(plan, stage, values, rendered, prepared)
    statement = dict(_common(state, action, plan), requestID=request_id, fromReceiptSHA256=gw.digest(before),
                     revision=before['revision'] + 1, stage=stage, targetRevision=target,
                     bindingSHA256=gw.digest(gw._binding(plan, stage, prepared)),
                     previewSHA256=proof['evidenceSHA256'])
    if action == 'binary' and before['stage'] == 3:
        statement['artifactSHA256'] = gw.digest(gw.binary_artifact(prepared))
    # Changes to the independently approved budgets require a new preview
    # and statement. The original plan, Helm proof and journal format stay fixed.
    pin = getattr(io, 'rollout_contract_sha256', None)
    if pin is not None:
        _require(journal._hex(pin))
        statement['rolloutContractSHA256'] = pin
    return statement, prepared, rollback, chart, values


@_public
def prepare_step(log, io, *, request_id, action, artifact=None, chart=None, binary=None, target_binary=None):
    """Return unsigned facts and the private binding for a binary target, including rollback."""
    return _preview(log.state(), io, action, request_id, artifact, chart, binary, target_binary)[:2]


def _receipt(state, row, binary):
    plan, pending = state['plan'], state['pending']
    stage, revision = pending['stage'], pending['revision']
    _revision(row, revision, _chart(plan, stage, binary))
    data = revision, row['values'], row['manifest'], row['live']
    action = pending['action']
    if action == 'labels':
        return gw.verify_transition(plan, *data)
    if action == 'selector':
        return gw.verify_selector(plan, *data, confirmed=state['confirmed'])
    if action == 'binary':
        return gw.verify_binary(plan, binary, *data)
    return gw.verify_rollback(plan, journal.rollback_intent(state), *data, binary=binary)


def _resolve(log, io, state, binary):
    pending = state['pending']
    request_id = pending['requestID']
    result = io.readback(request_id)
    _require(set(result) == {'requestID', 'status', 'evidenceSHA256'} and
             result['requestID'] == request_id and journal._hex(result['evidenceSHA256']))
    status = result['status']
    _require(status in ('SUCCEEDED', 'UNKNOWN', 'FAILED'))
    if status == 'UNKNOWN' and state['status'] == 'CHECK_ORIGINAL':
        return state
    receipt = None
    if status == 'SUCCEEDED':
        if pending['stage'] == 3:
            _require(type(binary) is dict and gw.digest(binary) == pending['bindingSHA256'])
        else:
            _require(binary is None)
        receipt = _receipt(state, io.inspect(), binary)
        _same(receipt, _receipt(state, io.inspect(), binary))
    updated = log.result(request_id, previous=state['head'], evidence_sha256=result['evidenceSHA256'],
                         receipt=receipt, failed=status == 'FAILED')
    return _checkpoint(log, io, updated)


@_public
def recover(log, io, *, previous, request_id, binary=None):
    """Read the original request only. Never issue, preview or retry a mutation."""
    state = log.state()
    _require(state['head'] == previous and state['status'] in ('PENDING', 'CHECK_ORIGINAL')
             and state['pending']['requestID'] == request_id)
    _checkpoint(log, io, state)
    return _resolve(log, io, state, binary)


@_public
def step(log, io, *, approval, approval_sha256, artifact=None, chart=None, binary=None, target_binary=None):
    """Submit at most once. Any exception after intent requires original-ID recovery."""
    state = log.state()
    approval = deepcopy(approval)
    _approved(state, approval, approval_sha256)
    request_id, action = approval['requestID'], approval['action']
    journal._target(state, action)
    _checkpoint(log, io, state)
    proposal, prepared, rollback, chart, values = _preview(
        state, io, action, request_id, artifact, chart, binary, target_binary)
    _same(proposal, approval)
    pending = log.intent(request_id, action, previous=state['head'], approval_sha256=approval_sha256,
                         preview_sha256=proposal['previewSHA256'], binary=prepared, rollback=rollback)
    _checkpoint(log, io, pending)
    if rollback is not None:
        _historical(io, state['plan'], proposal['stage'], proposal['targetRevision'], target_binary)
    _source(io.inspect(), state['plan'], state['confirmed'], binary)
    _same(log.state(), pending)
    if rollback is not None:
        io.rollback(request_id, proposal['targetRevision'])
    else:
        io.apply(request_id, action, chart, values)
    return _resolve(log, io, pending, prepared)
