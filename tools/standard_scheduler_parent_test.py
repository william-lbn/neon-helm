"""Pure carrier policy and parser checks. No site, registry, repository or rollout."""
from copy import deepcopy
from hashlib import sha1, sha256
import importlib.util
import io
from pathlib import Path
import tarfile
from types import SimpleNamespace
import unittest

from standard_scheduler_parent import _commit, _inventory, _parse, _same, verify_direct_parent


def archive(entries):
    """Minimal tar members for the parser only, never a release package."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:gz') as output:
        for name, data in entries:
            item = tarfile.TarInfo('neon-standard/' + name)
            if data is None:
                item.type = tarfile.SYMTYPE
                item.linkname = 'part'
                output.addfile(item)
            else:
                item.size = len(data)
                output.addfile(item, io.BytesIO(data))
    return stream.getvalue()


def digest(raw):
    return sha256(raw).hexdigest()


def headers(*parents):
    rows = ['tree ' + 'f' * 40] + ['parent ' + oid for oid in parents]
    raw = ('\n'.join(rows) + '\n\nunit input\n').encode()
    identity = sha1(b'commit %d\x00' % len(raw) + raw, usedforsecurity=False).hexdigest()
    return raw, identity


def fields(tool):
    """Compare two role bindings in isolation without creating publication receipts."""
    active = dict(parentArchiveSHA256='a' * 64, parentSourceLockSHA256='b' * 64,
                  parentHelm=tool.SCHEDULER_OLD_HELM, previousReleaseManifestSHA256='c' * 64)
    carrier = dict(parentArchiveSHA256=tool.SCHEDULER_BASE, packagedHelmBase=active['parentHelm'])
    link = dict(activeArchiveSHA256=active['parentArchiveSHA256'], activeSourceLockSHA256=active['parentSourceLockSHA256'],
                activeAPIWorker='previous-api', carrierAPIWorker='carrier-api', activeFiles=1,
                carrierArchiveSHA256=tool.SCHEDULER_BASE, carrierSourceLockSHA256=tool.SCHEDULER_LOCK,
                carrierInventorySHA256=tool.SCHEDULER_SUMS, carrierCommit=tool.SCHEDULER_OLD_CONTROL)
    binding = (dict(controlRelease=active, controlPlaneCommit=tool.SCHEDULER_OLD_CONTROL), link)
    descriptor = dict(active, schedulerParentProof=dict(link), controlInputs=dict(previousAPIImage='previous-api'),
                      schedulerPodProtectionRelease=dict(carrierRelease=carrier))
    return descriptor, binding


class SchedulerParentTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().with_name('package-qualified-site-successor.py')
        spec = importlib.util.spec_from_file_location('scheduler_parent_issuer', path)
        cls.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.tool)

    def test_archive_pins_before_parsing(self):
        args = dict(scheduler_base='a' * 64, scheduler_lock='b' * 64, scheduler_sums='c' * 64,
                    active_commit=b'', carrier_commit=b'', active_sql_tree='d' * 40, carrier_sql_tree='d' * 40)
        for key in ('scheduler_base', 'scheduler_lock', 'scheduler_sums'):
            with self.subTest(pin=key), self.assertRaisesRegex(ValueError, 'anchors'):
                verify_direct_parent(b'', b'', **dict(args, **{key: '0' * 64}))
        with self.assertRaisesRegex(ValueError, 'Unexpected standard package'):
            verify_direct_parent(b'active', b'not a tar', **args)

    def test_every_file_has_one_matching_checksum(self):
        part = ('part', b'sample')
        line = (digest(part[1]) + '  part\n').encode()
        valid = archive([part, ('SHA256SUMS', line)])
        files, _ = _inventory(valid, digest(valid))
        self.assertEqual(files, {'part': (digest(part[1]), 0o644)})
        for invalid in (line * 2, line.replace(b'part', b'other'), line + line.replace(b'part', b'other'),
                        ('a' * 64 + '  part\n').encode()):
            raw = archive([part, ('SHA256SUMS', invalid)])
            with self.assertRaises(ValueError):
                _inventory(raw, digest(raw))

    def test_paths_links_and_duplicates_rejected(self):
        for item in (('../escape', b''), ('dir//part', b''), ('link', None), ('part', b'again')):
            raw = archive([('part', b'one'), item])
            with self.subTest(member=item[0]), self.assertRaisesRegex(ValueError, 'member'):
                _inventory(raw, digest(raw))

    def test_exact_commit_bytes_tree_and_single_parent(self):
        parent = '1' * 40
        raw, oid = headers(parent)
        _commit(raw, oid, 'f' * 40, parent)
        for body, expected, tree in ((raw + b' ', oid, 'f' * 40), (raw, oid, '2' * 40),
                                     (*headers(), 'f' * 40), (*headers('3' * 40), 'f' * 40),
                                     (*headers(parent, '3' * 40), 'f' * 40)):
            with self.assertRaises(ValueError):
                _commit(body, expected, tree, parent)

    def test_lock_comparison_rejects_duplicates_and_type_changes(self):
        with self.assertRaises(ValueError):
            _parse(b'{"a":{"key":true,"key":1}}')
        self.assertFalse(_same(dict(feature=True), dict(feature=1)))
        self.assertFalse(_same(dict(roles=['one', 'two']), dict(roles=['two', 'one'])))
        self.assertTrue(_same(dict(a=1, b=2), dict(b=2, a=1)))

    def test_explicit_carrier_and_existing_scheduler_path(self):
        args = SimpleNamespace(base_sha256='a' * 64)
        self.assertFalse(self.tool._carrier_required(args))
        self.assertIsNone(self.tool._carrier_inputs(args, None, None))
        args.scheduler_carrier = Path('unused')
        self.assertTrue(self.tool._carrier_required(args))
        args.base_sha256 = self.tool.SCHEDULER_BASE
        with self.assertRaisesRegex(ValueError, 'redundant carrier'):
            self.tool._carrier_inputs(args, None, None)
        del args.scheduler_carrier
        self.assertTrue(self.tool._carrier_required(args))

    def test_no_proof_without_verified_carrier(self):
        self.tool._check_active_parent({}, None)
        for value in (None, {}, fields(self.tool)[1][1]):
            with self.assertRaises(ValueError):
                self.tool._check_active_parent(dict(schedulerParentProof=value), None)

    def test_prepare_and_reopen_preserve_distinct_roles(self):
        descriptor, binding = fields(self.tool)
        snapshot = deepcopy((descriptor, binding))
        recipe = dict(descriptor)
        del recipe['previousReleaseManifestSHA256']
        self.tool._check_active_parent(recipe, binding)
        self.tool._check_active_parent(descriptor, binding, dict(controlRelease=deepcopy(descriptor)))
        self.assertEqual((descriptor, binding), snapshot)

    def test_installed_lock_archive_and_api_must_not_use_carrier(self):
        descriptor, binding = fields(self.tool)
        for changes in (dict(parentArchiveSHA256=self.tool.SCHEDULER_BASE),
                        dict(parentSourceLockSHA256=self.tool.SCHEDULER_LOCK),
                        dict(controlInputs=dict(previousAPIImage='carrier-api')), dict(parentHelm='9' * 40)):
            with self.assertRaises(ValueError):
                self.tool._check_active_parent(dict(descriptor, **changes), binding)

    def test_scheduler_and_control_must_not_exchange_parents(self):
        descriptor, binding = fields(self.tool)
        descriptor['schedulerPodProtectionRelease']['carrierRelease']['parentArchiveSHA256'] = descriptor['parentArchiveSHA256']
        with self.assertRaises(ValueError):
            self.tool._check_active_parent(descriptor, binding)

    def test_proof_cannot_change_or_replace_independent_anchors(self):
        for key in ('carrierArchiveSHA256', 'carrierSourceLockSHA256', 'carrierInventorySHA256', 'carrierCommit'):
            descriptor, binding = fields(self.tool)
            descriptor['schedulerParentProof'][key] = binding[1][key] = '0' * len(binding[1][key])
            with self.assertRaises(ValueError):
                self.tool._check_active_parent(descriptor, binding)
        descriptor, binding = fields(self.tool)
        descriptor['schedulerParentProof']['activeFiles'] = True
        with self.assertRaises(ValueError):
            self.tool._check_active_parent(descriptor, binding)

    def test_reopen_checks_both_source_lock_and_previous_manifest(self):
        descriptor, binding = fields(self.tool)
        different = dict(descriptor, previousReleaseManifestSHA256='d' * 64)
        for output in (descriptor, different):
            with self.assertRaises(ValueError):
                self.tool._check_active_parent(output, binding, dict(controlRelease=different))
