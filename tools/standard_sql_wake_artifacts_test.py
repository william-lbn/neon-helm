"""Synthetic receipts in memory only. No chart render, registry or filesystem."""
from copy import deepcopy
from hashlib import sha256
import json
import unittest

from standard_release_profile import encode
from standard_sql_wake_artifacts import APPROVAL, _verify, sql_wake_artifacts


def sha(data):
    return sha256(data).hexdigest()


def fixture():
    cp, cp_tree, neon, neon_tree, chart, site, helm = (c * 40 for c in 'abcdef1')
    refs, commits, raw = {}, {}, {}
    for role, key, repo in (('api', 'apiWorker', 'dsga403-control-api'),
                            ('adapter', 'adapter', 'neon-candidate-control-adapter'),
                            ('proxy', 'proxy', 'neon-proxy')):
        commit, tree = (neon, neon_tree) if role == 'proxy' else (cp, cp_tree)
        config = 'sha256:' + sha(role.encode())
        manifest = encode(dict(schemaVersion=2, config=dict(digest=config),
                               layers=[dict(digest='sha256:' + sha(b'layer'))]))
        pin = 'sha256:' + sha(manifest)
        tests = sha((role + ' tests').encode())
        build = encode(dict(status='BUILT_VERIFIED', commit=commit, integration_tests_sha256=tests,
                            source=dict(tree=tree, control_chart_tree=chart),
                            images={role: dict(config_id=config)}))
        suffix = '/neon/' + repo + '@' + pin
        row = dict(source_commit=commit, staging_and_harbor_identical=True, digest=pin,
                   reference='release.example' + suffix, config=config, blobs_verified=2)
        harbor = encode(dict(status='PUBLISHED_VERIFIED', commit=commit, tree=tree, chart_tree=chart,
                             opt_in_helm_commit=site, integration_tests_sha256=tests,
                             build_sha256=sha(build), images={role: row}))
        refs[key], commits[key] = 'registry.invalid' + suffix, commit
        for name, body in (('build', build), ('manifest', manifest), ('harbor', harbor)):
            raw[role + '/' + name + '.json'] = body
    source = dict(controlPlaneCommit=cp, controlPlaneTree=cp_tree, neonCommit=neon, neonTree=neon_tree,
                  workloadCommits=commits, auditedControlChartTree=chart)
    release = dict(source=source, workloadImages=refs)
    desc = dict(controlPlaneCommit=cp, controlInputs=dict(controlTree=cp_tree), controlChartTree=chart,
                siteToolSource=site, helmCommit=helm, workloadImages=refs.copy())
    lock = dict(helmCommit=helm, controlPlaneCommit=cp, dualFlavorRelease=release, controlRelease=desc)
    relocated = {k: v.replace('registry.invalid', 'site.example:5000') for k, v in refs.items()}
    values = {'control': {'api': {'image': {'reference': relocated['apiWorker']}}},
              'adapter': {'image': relocated['adapter']},
              'core': {'global': {'componentImages': {'proxy': relocated['proxy']}}}}
    return lock, values, raw


class SQLWakeArtifactsTest(unittest.TestCase):
    def setUp(self):
        self.lock, self.values, self.raw = fixture()
        proof = encode(sql_wake_artifacts(self.lock, self.raw))
        prefix = 'docs/standard/evidence/site-control-' + self.lock['controlPlaneCommit'][:12] + '/'
        records = {**self.raw, APPROVAL: proof}
        self.files = {prefix + k: v for k, v in records.items()}
        self.lock['controlRelease']['evidenceSHA256'] = {k: sha(v) for k, v in records.items()}
        self.lock['dualFlavorRelease']['evidenceSHA256'] = {k: sha(v) for k, v in self.files.items()}
        self.pin = sha(proof)

    def verify(self):
        return _verify(self.lock, 'site.example:5000', self.values, self.files.__getitem__)

    def test_relocation_only_and_read_only(self):
        before = deepcopy((self.lock, self.values, self.files))
        self.assertEqual(self.verify(), self.pin)
        self.assertEqual((self.lock, self.values, self.files), before)

    def test_relocation_respects_the_selected_project(self):
        values = json.loads(json.dumps(self.values).replace('/neon/', '/team/platform/'))
        self.assertEqual(_verify(self.lock, 'site.example:5000', values, self.files.__getitem__,
                                 image_project='team/platform'), self.pin)
        for project in ('other', '../team/platform', '', 'team//platform'):
            with self.subTest(project=project), self.assertRaises(ValueError):
                _verify(self.lock, 'site.example:5000', values, self.files.__getitem__, image_project=project)

    def test_no_boolean_or_partial_approval(self):
        self.lock['sqlWake'] = {'enabled': True}
        self.lock['controlRelease']['evidenceSHA256'].pop(APPROVAL)
        with self.assertRaises(ValueError):
            self.verify()

    def test_each_original_and_both_inventories_are_required(self):
        index = self.lock['dualFlavorRelease']['evidenceSHA256']
        for path, body in self.files.items():
            with self.subTest(path=path):
                self.files[path] = body + b' '
                with self.assertRaises(ValueError):
                    self.verify()
                self.files[path] = body
                index[path] = sha(b'changed')
                with self.assertRaises(ValueError):
                    self.verify()
                index[path] = sha(body)

    def test_no_individual_image_override(self):
        for section, field in ((self.values['control']['api']['image'], 'reference'),
                               (self.values['adapter'], 'image'),
                               (self.values['core']['global']['componentImages'], 'proxy')):
            original = section[field]
            for replaced in (original.replace('/neon/', '/other/'), original[:-64] + sha(b'other'),
                             original.replace('site.example', 'elsewhere.example')):
                section[field] = replaced
                with self.assertRaises(ValueError):
                    self.verify()
            section[field] = original

    def test_mixed_sources_and_partial_harbor_readback(self):
        for role in ('api', 'adapter', 'proxy'):
            for field, value in (('source_commit', '9' * 40), ('blobs_verified', 1),
                                 ('staging_and_harbor_identical', False)):
                with self.subTest(role=role, field=field):
                    path = role + '/harbor.json'
                    body = json.loads(self.raw[path])
                    body['images'][role][field] = value
                    with self.assertRaises(ValueError):
                        sql_wake_artifacts(self.lock, {**self.raw, path: encode(body)})

    def test_wrong_control_tree_or_neon_source(self):
        source = self.lock['dualFlavorRelease']['source']
        for key in ('controlPlaneTree', 'neonTree', 'neonCommit'):
            old, source[key] = source[key], '9' * 40
            with self.assertRaises(ValueError):
                self.verify()
            source[key] = old


if __name__ == '__main__':
    unittest.main()
