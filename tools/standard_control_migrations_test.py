"""Pure SQL release rules. No credentials, deployment fixtures or database."""
from hashlib import sha256
import unittest

from standard_control_migrations import (
    check_baseline, check_contract, check_origin, migration_review, sql_index, versions,
)


def checksum(name):
    return sha256(name.encode()).hexdigest()


def file(number):
    name = f'{number:03d}_example.sql'
    return dict(version=number, path='api/internal/control/migrations/' + name, sha256=checksum(name))


class ControlMigrationRules(unittest.TestCase):
    def test_positive_distinct_native_versions(self):
        self.assertEqual(versions([1, 58, 900000059]), [1, 58, 900000059])
        for invalid in (None, (), [True], [1.0], ['1'], [0], [-1], [2**31], [2, 1], [1, 1]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                versions(invalid)

    def test_added_files_are_exactly_the_ordered_delta(self):
        data = dict(forwardMigrations=[7, 8], migrationFiles=[file(7), file(8)])
        self.assertEqual(sql_index(data), {'metadata/' + name: checksum(name)
                                           for name in ('007_example.sql', '008_example.sql')})
        for files in ([file(7)], [file(8), file(7)], [file(7), file(7)], [file(7), file(8), file(9)]):
            with self.assertRaises(ValueError):
                sql_index(dict(data, migrationFiles=files))

    def test_nested_paths_changed_numbers_and_unpinned_files_fail(self):
        original = file(1)
        for override in (dict(version=True), dict(path='001_example.sql'), dict(sha256='0' * 64),
                         dict(path=file(2)['path']), dict(path=original['path'].replace('001', '../001'))):
            with self.assertRaises(ValueError):
                sql_index(dict(forwardMigrations=[1], migrationFiles=[dict(original, **override)]))

    def test_empty_delta_requires_exclusive_unchanged_proof(self):
        data = dict(forwardMigrations=[], migrationFiles=[])
        with self.assertRaises(ValueError):
            sql_index(data)
        data['unchangedMigrationsSHA256'] = checksum('unchanged')
        self.assertEqual(sql_index(data), {'metadata/unchanged-migrations.json': checksum('unchanged')})
        with self.assertRaises(ValueError):
            sql_index(dict(data, forwardMigrations=[1], migrationFiles=[file(1)]))

    def test_different_parent_reapplied_version_or_wrong_inventory_fails(self):
        parent = checksum('parent')
        delta = dict(parentSourceLockSHA256=parent, forwardMigrations=[8])
        check_origin(parent, [1, 3], delta, None)
        with self.assertRaises(ValueError):
            check_origin(checksum('other'), [1, 3], delta, None)
        with self.assertRaises(ValueError):
            check_origin(parent, [1, 8], delta, None)
        empty = dict(delta, forwardMigrations=[])
        check_origin(parent, [1, 3], empty, [1, 3])
        with self.assertRaises(ValueError):
            check_origin(parent, [1, 3], empty, [1])

    def test_unchanged_images_never_reapply_publication_delta(self):
        changes = dict(workloads={role: dict(previous=role, candidate=role) for role in ('api', 'worker')})
        self.assertIsNone(migration_review(None, None, None, None, changes))
        check_contract(None, {}, dict(forwardMigrations=[]))
        with self.assertRaises(ValueError):
            check_contract(None, {}, dict(forwardMigrations=[1]))

    def test_contract_cannot_omit_delta_change_preview_or_skip_backup(self):
        review = dict(forwardMigrations=[1, 3], sourceLockSHA256=checksum('target'))
        preview = dict(migrationReview=review)
        approved = dict(forwardMigrations=[1, 3], maintenance=dict(backupReference='unit-input'))
        check_contract(review, preview, approved)
        for proposed in ([], [3], [True, 3], [1, 2], [1, 3, 4]):
            with self.assertRaises(ValueError):
                check_contract(review, preview, dict(approved, forwardMigrations=proposed))
        for proposed in (None, '', '  '):
            with self.assertRaises(ValueError):
                check_contract(review, preview, dict(approved, maintenance=dict(backupReference=proposed)))
        with self.assertRaises(ValueError):
            check_contract(dict(review, sourceLockSHA256=checksum('changed')), preview, approved)

    def test_effective_package_and_complete_live_baseline_required(self):
        parent, target = checksum('original'), checksum('target')
        review = dict(parentSourceLockSHA256=parent, sourceLockSHA256=target, originalMigrations=[1, 3])
        packages = dict(original=dict(sourceLockSHA256=parent), candidate=dict(sourceLockSHA256=target))
        check_baseline(review, packages, [1, 3])
        for current in ([1], [1, 2, 3], [True, 3], [3, 1]):
            with self.assertRaises(ValueError):
                check_baseline(review, packages, current)
        for key in ('original', 'candidate'):
            with self.assertRaises(ValueError):
                check_baseline(review, dict(packages, **{key: dict(sourceLockSHA256=checksum('other'))}), [1, 3])
