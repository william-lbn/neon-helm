"""External POSIX witness for a gateway release, used under the site and journal locks.

The site supplies a stable, independently retained operations filesystem. Its
private root must support exclusive create, directory flock and durable fsync.
The local sibling directory stores only sequence commitments, so removing a
complete claim or return record on one side cannot authorize another submission.
Never reset both stores. Retention against coordinated rollback belongs to the site.
"""
from contextlib import contextmanager
from copy import deepcopy
import fcntl
import os
from pathlib import Path
import secrets
import stat

import standard_gateway_journal as journal
import standard_gateway_transition as gw


def _require(ok):
    if not ok:
        raise ValueError('Gateway witness mismatch. Inspect the original request and both records.')


def _same(left, right):
    _require(journal._wire(left) == journal._wire(right))


def _separate(local, external):
    # A device number alone cannot prove storage independence. Also compare
    # directory identities along both paths to reject aliases of either root.
    for path in (local, external):
        _require(path.is_absolute() and path.resolve(strict=True) == path)
        metadata = path.lstat()
        _require(stat.S_ISDIR(metadata.st_mode) and stat.S_IMODE(metadata.st_mode) == 0o700
                 and metadata.st_uid == os.geteuid())
    for base, path in ((local, external), (external, local)):
        identity = base.lstat()
        _require(not any(os.path.samestat(identity, p.lstat()) for p in (path, *path.parents)))


@contextmanager
def _store(root, name, create):
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    parent = os.open(root, flags)
    try:
        journal._private(parent, True)
        if create:
            os.mkdir(name, 0o700, dir_fd=parent)
            os.fsync(parent)
        fd = os.open(name, flags, dir_fd=parent)
        store = journal._Store(root, parent, name, fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            store.check()
            yield store
            store.check()
        finally:
            store.fd = None
            os.close(fd)
    finally:
        os.close(parent)


def _claim(state, pending, proof):
    _same(pending, state['pending'])
    plan = state['plan']
    lock = plan['original']
    keys = {'action', 'historySHA256', 'revision', 'chartSHA256', 'valuesSHA256', 'targetRevision',
            'manifestSHA256', 'clusterUID', 'namespaceUID', 'release', 'helmSHA256'}
    _require(type(proof) is dict and set(proof) == keys and
             all(journal._hex(proof[k]) for k in keys if k.endswith('SHA256')) and
             gw.digest(proof) == pending['previewSHA256'] and
             proof['historySHA256'] == state['confirmed']['historySHA256'])
    for k in ('action', 'revision', 'targetRevision'):
        _same(proof[k], pending[k])
    for k in ('clusterUID', 'namespaceUID', 'release'):
        _same(proof[k], lock[k])
    stage = pending['stage']
    if stage < 3:
        expected = (lock, plan, plan['selector'])[stage]
        _require(proof['chartSHA256'] == expected['chartSHA256'] and
                 proof['manifestSHA256'] == expected['manifestSHA256'] and
                 proof['valuesSHA256'] == lock['valuesSHA256'])
    # The separately reviewed binary binding is not persisted as plaintext.
    # Its preview hash, like every other phase, is pinned by the approved intent.
    return dict(requestID=pending['requestID'], intentSHA256=state['head'],
                previewSHA256=gw.digest(proof))


def _observation(request, intent, claim, returned, independent=None):
    # SUCCEEDED describes the command receipt only. The flow must still verify
    # the live release twice before it can append a VERIFIED journal event.
    status = 'SUCCEEDED' if returned else 'UNKNOWN'
    if independent is not None:
        _require(claim and not returned and type(independent) is dict and
                 independent['status'] in ('SUCCEEDED', 'FAILED') and
                 journal._hex(independent['evidenceSHA256']))
        status = independent['status']
        _same(independent, dict(requestID=request, intentSHA256=intent, claimSHA256=claim,
                                status=status, evidenceSHA256=independent['evidenceSHA256']))
    return dict(requestID=request, intentSHA256=intent, claimSHA256=claim,
                returnedSHA256=returned, independent=independent, status=status)


def _replay(scope, events, rows):
    """Check every public journal event and every intervening request in order."""
    state = journal.replay(scope, events)
    head = gw.digest(dict(schema='gateway-witness-v1', scope=scope))
    count = 0
    request = intent = claim = returned = observation = None
    for sequence, row in enumerate(rows, 1):
        _require(set(row) == {'sequence', 'previous', 'kind', 'body'} and
                 type(row['sequence']) is int and row['sequence'] == sequence and row['previous'] == head)
        kind, body = row['kind'], row['body']
        head = gw.digest(row)
        if sequence == 1:
            _require(kind == 'open' and journal._hex(body))
        elif kind == 'checkpoint':
            _require(count < len(events))
            event = events[count]
            _same(body, event)
            count += 1
            if event['kind'] == 'intent':
                request, intent = event['body']['requestID'], gw.digest(event)
                claim = returned = observation = None
            elif event['kind'] == 'result':
                outcome = event['body']
                _require(observation and outcome['requestID'] == request and
                         outcome['intentSHA256'] == intent and outcome['evidenceSHA256'] == gw.digest(observation)
                         and outcome['status'] == {'SUCCEEDED': 'VERIFIED', 'UNKNOWN': 'CHECK_ORIGINAL',
                                                   'FAILED': 'FAILED'}[observation['body']['status']])
                if outcome['status'] != 'CHECK_ORIGINAL':
                    request = intent = claim = returned = observation = None
            else:
                _require(event['kind'] == 'plan' and request is None)
        elif kind == 'claim':
            _require(intent and not claim and not observation and events[count-1]['kind'] == 'intent')
            _same(body, dict(requestID=request, intentSHA256=intent,
                             previewSHA256=events[count-1]['body']['previewSHA256']))
            claim = head
        elif kind == 'returned':
            _require(claim and not returned and not observation)
            _same(body, dict(requestID=request, claimSHA256=claim))
            returned = head
        else:
            _require(kind == 'readback' and intent and (not observation or
                     observation['body']['status'] == 'UNKNOWN' and body['independent'] is not None))
            _same(body, _observation(request, intent, claim, returned, body['independent']))
            observation = row
    # At most one new local event may be waiting for its external checkpoint.
    _require(rows and count <= len(events) <= count + 1)
    return dict(state=state, count=count, head=head, request=request, intent=intent,
                claim=claim, returned=returned, observation=observation)


def _commitment(row):
    return dict(sequence=row['sequence'], witnessSHA256=gw.digest(row))


class _Witness:
    def __init__(self, log, outside, receipts, *, nonce=None, lookup=None):
        self._log = log
        self._outside = outside
        self._receipts = receipts
        self._lookup = lookup
        self._scope = deepcopy(log._scope)
        self._opened = log.state()['sequence']
        self._eligible = self._inflight = None
        self._size = 0
        self._last = None
        if nonce is not None:
            _require(journal._hex(nonce) and not self._opened and not outside.read() and not receipts.read())
            first = dict(sequence=1, previous=gw.digest(dict(schema='gateway-witness-v1', scope=self._scope)),
                         kind='open', body=nonce)
            outside.append(first)
            receipts.append(_commitment(first))
        self._read()

    def _read(self):
        events = self._log._store.read()
        rows = self._outside.read()
        _same(self._receipts.read(), [_commitment(row) for row in rows])
        _require(len(rows) >= self._size and (not self._size or gw.digest(rows[self._size-1]) == self._last))
        cursor = _replay(self._scope, events, rows)
        _same(cursor['state'], self._log.state())
        self._size, self._last = len(rows), cursor['head']
        return cursor, events, rows

    def _append(self, before, kind, body):
        cursor, events, rows = self._read()
        _same(cursor, before)
        row = dict(sequence=len(rows)+1, previous=cursor['head'], kind=kind, body=deepcopy(body))
        expected = _replay(self._scope, events, rows + [row])
        self._outside.append(row)
        self._receipts.append(_commitment(row))
        observed, _, actual = self._read()
        _same(actual, rows + [row])
        _same(observed, expected)
        return row

    def checkpoint(self, state):
        cursor, events, _ = self._read()
        _same(state, cursor['state'])
        if cursor['count'] != len(events):
            self._eligible = self._inflight = None
            self._append(cursor, 'checkpoint', events[-1])
            if events[-1]['kind'] == 'intent' and len(events) > self._opened:
                self._eligible = state['head']
        return state['head']

    def needs_checkpoint(self):
        cursor, events, _ = self._read()
        return cursor['count'] != len(events)

    def _pending(self, request):
        cursor, events, _ = self._read()
        _require(cursor['count'] == len(events) and cursor['state']['status'] in ('PENDING', 'CHECK_ORIGINAL')
                 and journal._hex(request, 32) and request == cursor['request'])
        return cursor

    def claim(self, request, pending, proof):
        allowed, self._eligible = self._eligible, None
        cursor = self._pending(request)
        _require(allowed and allowed == cursor['intent'] == cursor['state']['head']
                 and cursor['claim'] is None and cursor['observation'] is None)
        row = self._append(cursor, 'claim', _claim(cursor['state'], pending, proof))
        self._inflight = gw.digest(row)
        return True

    def returned(self, request):
        claim, self._inflight = self._inflight, None
        cursor = self._pending(request)
        _require(claim and cursor['claim'] == claim)
        self._append(cursor, 'returned', dict(requestID=request, claimSHA256=claim))

    def readback(self, request):
        self._eligible = self._inflight = None
        cursor = self._pending(request)
        row = cursor['observation']
        if not row or row['body']['status'] == 'UNKNOWN':
            original = None
            if cursor['claim'] and not cursor['returned'] and self._lookup is not None:
                original = self._lookup(request, cursor['intent'], cursor['claim'])
            if not row or original is not None:
                body = _observation(request, cursor['intent'], cursor['claim'], cursor['returned'], original)
                row = self._append(cursor, 'readback', body)
        _same(self._pending(request)['observation'], row)
        return dict(requestID=request, status=row['body']['status'], evidenceSHA256=gw.digest(row))


@contextmanager
def locked(external_root, log, *, lookup=None, inspect_only=False, verify_existing=None):
    """Open after journal.locked and before the first change to that release.

    The optional lookup(request_id, intent_digest, claim_digest) may only read
    an independently authenticated *original* outcome. It returns None when
    unavailable. Never use a new preview or current live state as a substitute.
    """
    _require(isinstance(log, journal._Journal) and isinstance(log._store, journal._Store)
             and (lookup is None or callable(lookup)))
    log._store.check()
    external = Path(external_root)
    local = log._store.root
    _separate(local, external)
    initial = log.state()
    name = 'witness-' + gw.digest(initial['scope'])
    present = [os.path.lexists(root / name) for root in (local, external)]
    _require(present[0] == present[1] and (present[0] or initial['status'] == 'EMPTY'))
    create = not present[0]
    _require(type(inspect_only) is bool and not (inspect_only and create))
    if verify_existing is not None:
        _require(not create and callable(verify_existing))
    with _store(local, name, create) as receipts, _store(external, name, create) as outside:
        _separate(local, external)
        witness = _Witness(log, outside, receipts, nonce=secrets.token_hex(32) if create else None, lookup=lookup)
        if verify_existing is not None:
            # Bind a continuation before exposing any writer. These are
            # decoded snapshots. The callback receives no store handles.
            verify_existing(*witness._read())
        if inspect_only:
            # Never grant a caller observing a lagging checkpoint a writer.
            cursor, events, rows = witness._read()
            pending = cursor['count'] != len(events)
            yield _Inspection(pending)
            _same(witness._read(), (cursor, events, rows))
            log._store.check()
            return
        yield witness
        cursor, events, _ = witness._read()
        _require(cursor['count'] == len(events))
        log._store.check()


class _Inspection:
    def __init__(self, pending):
        self._pending = pending

    def needs_checkpoint(self):
        return self._pending
