"""Archive contract tests for CI. No Helm rendering, subprocess or cluster calls."""
from copy import deepcopy
from hashlib import sha256
import base64
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import standard_gateway_archive as archive
import standard_gateway_journal as journal
import standard_gateway_journal_test as ledger
import standard_gateway_transition as gw


def _source():
    # The historical label and Service selector anchors are intentionally separate.
    return {'Chart.yaml': b'apiVersion: v2\nname: example\nversion: 1.0.0\n',
            'values.yaml': b'replicaCount: 2\n',
            'values.schema.json': b'{}\n',
            gw.TEMPLATE: (b'      labels: {app.kubernetes.io/name: {{ $name }}}\n'
                          b'  selector: {app.kubernetes.io/name: {{ $name }}}\n')}


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _digest(files):
    return sha256(_canonical({name: sha256(raw).hexdigest() for name, raw in files.items()})).hexdigest()


class GatewayArchiveCodec(unittest.TestCase):
    def test_exact_bytes_and_deterministic_member_order(self):
        files = dict(_source(), **{'README.md': '说明\r\n'.encode(), 'files/raw.bin': b'\x00\xff\n'})
        expected = _digest(files)
        payload = dict(schema=1, chartSHA256=expected,
                       files={k: base64.b64encode(v).decode('ascii') for k, v in files.items()})
        raw = archive.encode(dict(reversed(list(files.items()))))
        self.assertEqual(raw, _canonical(payload) + b'\n')
        self.assertEqual(archive.decode(raw, expected), files)
        self.assertEqual(expected, gw.chart_digest(files))

    def test_hash_is_checked_against_contents_and_external_pin(self):
        original = _source()
        pin = _digest(original)
        changed = dict(original, **{'values.yaml': b'replicaCount: 3\n'})
        alternate = archive.encode(changed)
        self.assertRaises(ValueError, archive.decode, alternate, pin)
        forged = dict(json.loads(alternate), chartSHA256=pin)
        self.assertRaises(ValueError, archive.decode, _canonical(forged)+b'\n', pin)
        for bad in ('', '0'*64, pin.upper(), pin[:-1], '../'+pin):
            self.assertRaises(ValueError, archive.decode, archive.encode(original), bad)

    def test_ambiguous_json_and_malformed_base64(self):
        files = _source()
        raw, pin = archive.encode(files), _digest(files)
        doc = json.loads(raw)
        for candidate in (raw[:-1], raw+b'\n', raw.replace(b'"schema":1', b'"schema":1,"schema":1'),
                          _canonical(dict(doc, schema=True))+b'\n', _canonical(dict(doc, schema=2))+b'\n',
                          _canonical(dict(doc, clientValues={}))+b'\n'):
            self.assertRaises(ValueError, archive.decode, candidate, pin)
        for value in ('*invalid*', 'YQ==\n', None, 9, []):
            changed = deepcopy(doc)
            changed['files']['values.yaml'] = value
            self.assertRaises((ValueError, TypeError), archive.decode, _canonical(changed)+b'\n', pin)

    def test_member_paths_must_materialize_as_regular_files(self):
        files = _source()
        for name in ('', '/', '/template', '..', '../other', 'a//b', 'a/./b', 'a/../b',
                     'templates/', 'a\\b', 'a\x00b', 'a'*513, 'templates', 'Chart.yaml/child',
                     'templates/gateway.yaml/deeper/child'):
            for entries in ({name: b'x', **files}, {**files, name: b'x'}):
                with self.subTest(name=name):
                    self.assertRaises(ValueError, archive.encode, entries)
        for required in ('Chart.yaml', 'values.yaml', gw.TEMPLATE):
            self.assertRaises(ValueError, archive.encode, {k: v for k, v in files.items() if k != required})
        self.assertRaises(ValueError, archive.encode, dict(files, text='not bytes'))

    def test_resource_limits_before_materialization(self):
        files = _source()
        block = b'x' * (2 << 20)
        self.assertRaises(ValueError, archive.encode, dict(files, large=block+b'x'))
        self.assertRaises(ValueError, archive.encode, dict(files, a=block, b=block, c=block, d=block))
        self.assertRaises(ValueError, archive.encode, {**files, **{str(n): b'x' for n in range(509)}})
        self.assertRaises(ValueError, archive.decode, b'x' * (16 << 20), _digest(files))


class GatewayArchiveFiles(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.parent = Path(temp.name).resolve()
        self.root = self.parent / 'archive'
        self.root.mkdir(mode=0o700)
        self.files = _source()
        self.pin = _digest(self.files)
        self.path = self.root / (self.pin + '.json')
        self.path.write_bytes(archive.encode(self.files))
        self.path.chmod(0o600)
        self.artifact = dict(chartSHA256=self.pin, image='example.invalid/gateway@sha256:'+gw.digest('image'),
                             elfSHA256=gw.digest('executable'))
        self.reader = archive.GatewayArchives(self.root, None, self.artifact)

    def test_repository_chart_round_trip_matches_the_package_digest(self):
        root = Path(__file__).resolve().parents[1] / 'charts/compute-management-gateway'
        members = list(root.rglob('*'))
        self.assertFalse(any(p.is_symlink() for p in members))
        files = {p.relative_to(root).as_posix(): p.read_bytes() for p in members if p.is_file()}
        pin = _digest(files)
        self.assertEqual(pin, gw.chart_digest(files))
        path = self.root / (pin + '.json')
        path.write_bytes(archive.encode(files))
        path.chmod(0o600)
        reader = archive.GatewayArchives(self.root, None, dict(self.artifact, chartSHA256=pin))
        self.assertEqual(reader.target(), files)

    def test_mutating_input_or_returned_files_cannot_change_the_reviewed_target(self):
        original = self.reader.target()
        original['values.yaml'] = b'changed'
        other = dict(self.files, **{'values.yaml': b'replicaCount: 3\n'})
        path = self.root / (_digest(other)+'.json')
        path.write_bytes(archive.encode(other))
        path.chmod(0o600)
        self.artifact['chartSHA256'] = _digest(other)
        self.assertEqual(self.reader.target(), self.files)

    def test_reopen_detects_drift_and_missing_archive(self):
        self.assertEqual(self.reader.target(), self.files)
        self.path.write_bytes(archive.encode(dict(self.files, extra=b'new')))
        self.assertRaises(ValueError, self.reader.target)
        self.path.write_bytes(b'')
        self.assertRaises(ValueError, self.reader.target)
        self.path.unlink()
        self.assertRaises((ValueError, OSError), self.reader.target)

    def test_reject_file_links_and_insecure_permissions(self):
        self.path.chmod(0o620)
        self.assertRaises(ValueError, self.reader.target)
        self.path.chmod(0o600)
        alternative = self.parent / 'alternate'
        os.link(self.path, alternative)
        self.assertRaises(ValueError, self.reader.target)
        self.path.unlink()
        self.path.symlink_to(alternative)
        self.assertRaises((ValueError, OSError), self.reader.target)

    def test_retained_root_identity_and_permissions_are_validated_on_every_read(self):
        self.assertEqual(self.reader.target(), self.files)
        self.root.chmod(0o777)
        self.assertRaises(ValueError, self.reader.target)
        self.root.chmod(0o700)
        self.assertEqual(self.reader.target(), self.files)
        displaced = self.parent / 'displaced'
        self.root.rename(displaced)
        self.root.mkdir(mode=0o700)
        self.path.write_bytes(archive.encode(self.files))
        self.path.chmod(0o600)
        self.assertRaises(ValueError, self.reader.target)
        alias = self.parent / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        self.assertRaises(ValueError, archive.GatewayArchives, alias, None, self.artifact)

    def test_packaged_digest_does_not_authorize_an_original(self):
        self.assertNotIn(self.pin, gw.ORIGINALS)
        fixture = ledger.GatewayJournal()
        fixture.setUp()
        log = journal._Journal(fixture.scope, ledger._Memory())
        reader = archive.GatewayArchives(self.root, log, self.artifact)
        lock = dict(fixture.plan['original'], chartSHA256=self.pin)
        self.assertRaises(ValueError, reader.read, lock, lock['revision'])

    def test_reject_unexpected_artifact_shape_or_unusable_digest(self):
        for bad in (dict(self.artifact, values={}), dict(self.artifact, image=[]),
                    {'chartSHA256': self.pin}, dict(self.artifact, chartSHA256='../'+self.pin)):
            with self.assertRaises(ValueError):
                archive.GatewayArchives(self.root, None, bad).target()


class GatewayArchiveRevisions(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.trace = ledger.GatewayJournal()
        self.trace.setUp()
        self.plan = self.trace.plan
        self.lock = self.plan['original']
        self.first = self.lock['revision']
        source = _source()
        pin = self.lock['chartSHA256'] = _digest(source)
        # Synthetic pin is scoped to these fixtures. Production pins stay untouched.
        original = patch.dict(gw.ORIGINALS, {pin: 'fixture'}, clear=True)
        original.start()
        self.addCleanup(original.stop)
        dual = gw._chart(source, pin)
        selected = gw._selector_chart(dual)
        target = {**selected, gw.TEMPLATE: selected[gw.TEMPLATE] + b'# candidate\n'}
        self.charts = (source, dual, selected, target)
        self.plan['chartSHA256'] = _digest(dual)
        self.plan['selector']['chartSHA256'] = _digest(selected)
        self.artifact = dict(chartSHA256=_digest(target), image='example.invalid/gateway@sha256:'+gw.digest('new'),
                             elfSHA256=gw.digest('program'))
        for files in (source, target):
            path = self.root / (_digest(files) + '.json')
            path.write_bytes(archive.encode(files))
            path.chmod(0o600)
        self._reset()

    def _reset(self):
        self.trace.store = ledger._Memory()
        self.trace.log = journal._Journal(self.trace.scope, self.trace.store)
        self.reader = archive.GatewayArchives(self.root, self.trace.log, self.artifact)

    def _start(self):
        log = self.trace.log
        log.start(self.plan, gw.digest('plan approval'), previous=log.state()['head'])

    def test_scope_history_and_only_the_outstanding_revision(self):
        self.assertEqual(self.reader.read(self.lock, self.first), self.charts[0])
        for n in (True, self.first-1, self.first+1, float(self.first)):
            self.assertRaises(ValueError, self.reader.read, self.lock, n)
        for key in self.trace.scope:
            self.assertRaises(ValueError, self.reader.read, dict(self.lock, **{key: 'different'}), self.first)
        self._start()
        for key in ('historySHA256', 'valuesSHA256', 'chartSHA256', 'namespaceUID'):
            changed = dict(self.lock, **{key: gw.digest('drift')})
            self.assertRaises(ValueError, self.reader.read, changed, self.first)
        self.trace.begin('labels')
        self.assertEqual(self.trace.record(None)['status'], 'CHECK_ORIGINAL')
        before = self.trace.store.read()
        for i in (0, 1):
            self.assertEqual(self.reader.read(self.lock, self.first+i), self.charts[i])
        self.assertRaises(ValueError, self.reader.read, self.lock, self.first+2)
        self.assertEqual(self.trace.store.read(), before)
        self.assertEqual(self.trace.record(None, failed=True)['status'], 'FAILED')
        for i in (0, 1):
            self.assertRaises(ValueError, self.reader.read, self.lock, self.first+i)

    def test_intermediates_use_only_the_original_even_if_a_derived_archive_exists(self):
        self._start()
        self.trace.selector()
        self.assertEqual(self.reader.read(self.lock, self.first+2), self.charts[2])
        self.assertEqual(self.reader.read(self.lock, self.first+1), self.charts[1])
        for n in (self.first, self.first+3):
            self.assertRaises(ValueError, self.reader.read, self.lock, n)
        self.assertEqual({p.stem for p in self.root.iterdir()}, {_digest(self.charts[i]) for i in (0, 3)})
        cached = self.root / (_digest(self.charts[2])+'.json')
        cached.write_bytes(archive.encode(self.charts[2]))
        cached.chmod(0o600)
        original = self.root / (self.lock['chartSHA256']+'.json')
        original.write_bytes(archive.encode(self.charts[3]))
        for i in (1, 2):
            self.assertRaises(ValueError, self.reader.read, self.lock, self.first+i)

    def test_both_derivative_digests_are_required_for_selected_chart(self):
        for part in (self.plan, self.plan['selector']):
            with patch.dict(part, chartSHA256=gw.digest('other chart')):
                self._reset()
                self._start()
                self.trace.selector()
                self.assertRaises(ValueError, self.reader.read, self.lock, self.first+2)

    def test_reverse_revisions_follow_the_journal_not_a_forward_offset(self):
        self._start()
        selected = self.trace.selector()
        binary = dict(self.artifact, selector=selected['confirmed'], planSHA256=gw.digest(self.plan),
                      manifestSHA256=gw.digest('new manifest'), valuesSHA256=gw.digest('new values'),
                      deploymentSpecSHA256=gw.digest('new deployment'))
        self.trace.begin('binary', binary=binary)
        self.assertEqual(self.reader.read(self.lock, self.first+3), self.charts[3])
        result = self.trace.record(self.trace.point(3, binary))
        for stage, route in ((2, 4), (1, 4), (0, 5)):
            current = result['confirmed']['revision']
            earlier = self.first + stage
            self.assertEqual(self.reader.read(self.lock, earlier), self.charts[stage])
            self.trace.begin('rollback', rollback=self.trace.rollback())
            self.assertEqual(self.reader.read(self.lock, current), self.charts[stage+1])
            for number in (earlier, current+1):
                self.assertEqual(self.reader.read(self.lock, number), self.charts[stage])
            if stage:
                self.assertRaises(ValueError, self.reader.read, self.lock, earlier-1)
            result = self.trace.record(self.trace.point(route))
            self.assertEqual(self.reader.read(self.lock, current+1), self.charts[stage])
        self.assertEqual(result['status'], 'ROLLED_BACK')
        restored = dict(self.lock, revision=self.first+6, historySHA256=result['confirmed']['historySHA256'])
        self.assertEqual(self.reader.read(restored, self.first+6), self.charts[0])
        stale = dict(restored, historySHA256=self.lock['historySHA256'])
        self.assertRaises(ValueError, self.reader.read, stale, self.first+6)
        self.assertRaises(ValueError, self.reader.read, restored, self.first)
