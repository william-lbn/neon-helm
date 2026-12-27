"""Read a release archive only by an independently locked chart digest.

The original and final artifacts are externally retained. The two intermediate
charts are deterministic single-field derivatives verified against the approved
plan. A revision number alone does not identify a chart after a rollback.
"""
import base64
import json
import os
from pathlib import Path
import re
import stat

import standard_gateway_transition as gw
import standard_gateway_journal as journal


def _need(ok):
    if not ok:
        raise ValueError('Unverified gateway archive or revision')


def _entry(name):
    _need(type(name) is str and len(name) <= 512 and
          all(part not in ('', '.', '..') and re.fullmatch('[A-Za-z0-9_.-]+', part)
              for part in name.split('/')))


def encode(files):
    """Pack a reviewed source chart without putting client values in the archive."""
    _need(type(files) is dict and 0 < len(files) <= 512 and
          {'Chart.yaml', 'values.yaml', gw.TEMPLATE} <= files.keys())
    for name, data in files.items():
        _entry(name)
        # An archive entry cannot also be a directory in the staged chart.
        parts = name.split('/')
        _need(not any('/'.join(parts[:i]) in files for i in range(1, len(parts))))
        _need(type(data) is bytes and len(data) <= 2 << 20)
    _need(sum(map(len, files.values())) <= 8 << 20)
    doc = dict(schema=1, chartSHA256=gw.chart_digest(files),
               files={name: base64.b64encode(data).decode('ascii') for name, data in files.items()})
    return journal._wire(doc) + b'\n'


def decode(raw, expected):
    _need(journal._hex(expected) and type(raw) is bytes and 0 < len(raw) < 16 << 20)
    doc = json.loads(raw)
    _need(type(doc) is dict and doc.get('chartSHA256') == expected and type(doc.get('files')) is dict
          and 0 < len(doc['files']) <= 512
          and all(type(text) is str for text in doc['files'].values()))
    data = {name: base64.b64decode(text, validate=True) for name, text in doc['files'].items()}
    _need(encode(data) == raw)
    return data


def _stage(lock, state, number):
    first = lock['revision']
    _need(journal._positive(first) and journal._positive(number) and number >= first
          and state['scope'].items() <= lock.items())
    if state['status'] == 'EMPTY':
        _need(number == first)
        return 0
    plan = state['plan']
    if state['status'] == 'ROLLED_BACK' and number == first == state['confirmed']['revision']:
        # A new plan may start only at the independently approved, restored revision.
        _need(lock == dict(plan['original'], revision=first,
                           historySHA256=state['confirmed']['historySHA256']))
        return 0
    _need(plan['original'] == lock and state['status'] != 'FAILED')
    for point in (state['confirmed'], state['pending']):
        if point and point['revision'] == number:
            return point['stage']
    # Earlier forward revisions can only be read as the immediate undo target.
    back = state['pending']
    if back:
        _need(back['action'] == 'rollback' and back['targetRevision'] == number)
        return back['stage']
    stage, target = journal._target(state, 'rollback')
    _need(target == number)
    return stage


class GatewayArchives:
    def __init__(self, root, log, artifact):
        _need(type(artifact) is dict and
              set(artifact) == {'chartSHA256', 'image', 'elfSHA256'}
              and all(type(v) is str for v in artifact.values()))
        self.root, self.log, self.artifact = Path(root), log, artifact.copy()
        _need(self.root.is_absolute() and self.root.resolve(strict=True) == self.root)
        self.identity = self.root.stat()
        _need(stat.S_ISDIR(self.identity.st_mode) and self.identity.st_uid in (0, os.geteuid())
              and not self.identity.st_mode & 0o022)

    def _verify_root(self, fd):
        current = os.fstat(fd)
        _need(os.path.samestat(self.identity, current)
              and self.root.resolve(strict=True) == self.root
              and os.path.samestat(current, self.root.lstat())
              and current.st_uid in (0, os.geteuid()) and not current.st_mode & 0o022)

    def _load(self, pin):
        _need(journal._hex(pin))
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            self._verify_root(fd)
            name = pin + '.json'
            flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(name, flags, dir_fd=fd), 'rb') as stream:
                entry = os.fstat(stream.fileno())
                _need(stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1
                      and entry.st_uid in (0, os.geteuid()) and not entry.st_mode & 0o022
                      and 0 < entry.st_size < 16 << 20)
                data = stream.read(entry.st_size + 1)
                end = os.stat(name, dir_fd=fd, follow_symlinks=False)
                _need(os.path.samestat(entry, end) and entry.st_ctime_ns == end.st_ctime_ns
                      and entry.st_size == len(data) == end.st_size)
            files = decode(data, pin)
            self._verify_root(fd)
            return files
        finally:
            os.close(fd)

    def target(self):
        _need(type(self.artifact) is dict and
              set(self.artifact) == {'chartSHA256', 'image', 'elfSHA256'})
        return self._load(self.artifact['chartSHA256'])

    def read(self, lock, number):
        state = self.log.state()
        stage = _stage(lock, state, number)
        _need(stage in (0, 1, 2, 3))
        if stage == 3:
            return self.target()
        pin = lock['chartSHA256']
        _need(pin in gw.ORIGINALS)
        files = self._load(pin)
        if stage:
            files = gw._chart(files, pin)
            _need(gw.chart_digest(files) == state['plan']['chartSHA256'])
        if stage == 2:
            files = gw._selector_chart(files)
            _need(gw.chart_digest(files) == state['plan']['selector']['chartSHA256'])
        return files
