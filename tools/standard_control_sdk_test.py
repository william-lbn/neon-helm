"""Pure in-memory checks for 118. No filesystem, processes or network used in the cases."""
import io
import tarfile
import unittest

import standard_control_sdk as c


def tar(name, kind=tarfile.REGTYPE):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w') as archive:
        item = tarfile.TarInfo(name)
        item.type = kind
        item.mode = 0o755
        item.size = 96 if kind == tarfile.REGTYPE else 0
        archive.addfile(item, io.BytesIO(bytes(item.size)))
    return buf.getvalue()


class EvidenceTests(unittest.TestCase):
    def test_only_canonical_path_and_no_overlays(self):
        inventory = {}
        path = c.PREFIX+'control-api'
        self.assertEqual(list(c.layer_entries(tar('tmp/control-api'), inventory)), [])
        self.assertEqual(list(c.layer_entries(tar(path), inventory)), [('control-api', bytes(96))])
        for layer in (tar(path), tar('opt/.wh.neon-control'), tar('../'+path),
                      tar(c.PREFIX+'control-worker', tarfile.SYMTYPE), tar('opt')):
            with self.assertRaises(ValueError):
                list(c.layer_entries(layer, inventory.copy()))
        with self.assertRaises(ValueError):
            c.go_block(bytes(96))

    def test_diff_id_and_no_appended_tar(self):
        data = tar(c.PREFIX+'control-worker')
        media = c.OCI+'layer.v1.tar'
        self.assertEqual(c.layer_bytes(data, media, 'sha256:'+c.sha(data)), data)
        with self.assertRaises(ValueError):
            c.layer_bytes(data, media, 'sha256:'+c.sha(b'other'))
        with self.assertRaises(ValueError):
            list(c.layer_entries(data+data, {}))

    def test_embedded_replacement_is_unique_and_follows_required_module(self):
        sdk = dict(version='v1', sum='h1:unit')
        block = (f'path\t{c.CONTROL}/cmd/control-api\nmod\t{c.CONTROL}\t(devel)\n'
                 f'dep\t{c.MODULE}\tv0\n=>\t{c.FORK}\tv1\th1:unit\n'
                 'build\tGOARCH=amd64\nbuild\tGOOS=linux\nbuild\tCGO_ENABLED=0\nbuild\t-trimpath=true\n').encode()
        info = c.embedded(block, 'control-api', sdk, 'v0')
        self.assertEqual(info['replacementModule'], c.FORK)
        for changed in (block.replace(b'h1:unit', b'h1:other'), block.replace(b'control-api', b'control-worker'),
                        block+f'dep\t{c.MODULE}\tv0\n'.encode(), block+b'build\tCGO_ENABLED=1\n'):
            with self.assertRaises(ValueError):
                c.embedded(changed, 'control-api', sdk, 'v0')

    def test_lock_delta_rejects_extra_dependency(self):
        def row(key):
            return dict(module=c.MODULE, replacementModule=c.FORK, version='v0.0.0-20260101000000-'+key[:12],
                        git_commit=key[:40], tree=c.sha(key.encode())[:40], zipSHA256=key,
                        sum='h1:'+'A'*43+'=', goModSum='h1:'+'B'*43+'=')
        before, after = row(c.sha(b'old')), row(c.sha(b'new'))
        def mod(record):
            return (f'module {c.CONTROL}\nrequire (\n\t{c.MODULE} v0.0.0-20251010101010-0123456789ab\n)\n'
                    f"replace {c.MODULE} => {c.FORK} {record['version']}\n").encode()
        def sums(record):
            return (f"{c.FORK} {record['version']} {record['sum']}\n"
                    f"{c.FORK} {record['version']}/go.mod {record['goModSum']}\n").encode()
        args = (before, after, mod(before), sums(before))
        result = sums(before)+sums(after)
        self.assertEqual(c.locks(*args, mod(after), result), 'v0.0.0-20251010101010-0123456789ab')
        with self.assertRaises(ValueError):
            c.locks(*args, mod(after)+b'require other v1.0.0\n', result)
        with self.assertRaises(ValueError):
            c.locks(*args, mod(after), sums(after))

    def test_duplicate_manifest_key(self):
        with self.assertRaises(ValueError):
            c.document(b'{"layers":[],"layers":[]}')


class PublicationBindingTests(unittest.TestCase):
    def setUp(self):
        self.commit = c.sha(b'control')[:40]
        tree, chart = c.sha(b'tree')[:40], c.sha(b'chart')[:40]
        self.files = {f: c.sha(f.encode()) for f in c.FILES}
        self.files['source/Dockerfile.api'] = c.DOCKERFILE
        self.plan = dict(controlCommit=self.commit, controlTree=tree, files=self.files,
                         registry='catalog.example:5000', sdk={}, previous={})
        config = 'sha256:' + c.sha(b'cfg')
        ref = 'sha256:' + self.files[c.MANIFEST]
        test = c.sha(b'integration')
        self.build = dict(status='BUILT_VERIFIED', commit=self.commit,
                          source=dict(tree=tree, control_chart_tree=chart), integration_tests_sha256=test,
                          images=dict(api=dict(config_id=config)))
        self.harbor = dict(status='PUBLISHED_VERIFIED', commit=self.commit, tree=tree, chart_tree=chart,
                           cluster_deployed=False, build_sha256=self.files[c.BUILD], integration_tests_sha256=test,
                           images=dict(api=dict(reference='catalog.example:5000/neon/dsga403-control-api@' + ref,
                                                digest=ref, source_commit=self.commit, config=config,
                                                staging_and_harbor_identical=True, blobs_verified=3)))
        self.manifest = dict(schemaVersion=2, mediaType=c.OCI+'manifest.v1+json',
                             config=dict(digest=config, mediaType=c.OCI+'config.v1+json'),
                             layers=[dict(digest='sha256:' + c.sha(b'l1')), dict(digest='sha256:' + c.sha(b'l2'))])

    def test_rejects_different_harbor_even_with_same_manifest(self):
        args = self.build, self.harbor, self.manifest
        c.verify_records(self.plan, *args)
        for alternate in ('catalog.example', 'catalog.example:5001', 'mirror.example:5000'):
            self.assertRaises(ValueError, c.verify_records, dict(self.plan, registry=alternate), *args)

    def test_output_binds_full_publication_and_dockerfile(self):
        row = c.receipt(self.plan, {})
        self.assertEqual(row['apiHarborSHA256'], self.files[c.HARBOR])
        self.assertEqual(row['apiDockerfileSHA256'], c.DOCKERFILE)
        self.assertEqual(row['apiBuildSHA256'], self.files[c.BUILD])
        self.assertEqual(row['apiManifestSHA256'], self.files[c.MANIFEST])

    def test_same_sdk_rebuild_binds_previous_lock(self):
        key = c.sha(b'sdk')
        sdk = dict(module=c.MODULE, replacementModule=c.FORK, version='v0.0.0-20260101000000-' + key[:12],
                   git_commit=key[:40], tree=c.sha(b'tree')[:40], zipSHA256=c.sha(b'zip'),
                   sum='h1:' + 'A'*43 + '=', goModSum='h1:' + 'B'*43 + '=')
        direct = 'v0.0.0-20251010101010-0123456789ab'
        mod = (f'module {c.CONTROL}\nrequire (\n\t{c.MODULE} {direct}\n)\n'
               f"replace {c.MODULE} => {c.FORK} {sdk['version']}\n").encode()
        sums = (f"{c.FORK} {sdk['version']} {sdk['sum']}\n"
                f"{c.FORK} {sdk['version']}/go.mod {sdk['goModSum']}\n").encode()
        self.assertEqual(c.locks(sdk, sdk, mod, sums, mod, sums), direct)
        self.assertRaises(ValueError, c.locks, sdk, sdk, mod, sums, mod, sums+sums)
        self.assertRaises(ValueError, c.locks, sdk, dict(sdk, tree=c.sha(b'alt')[:40]), mod, sums, mod, sums)


if __name__ == '__main__':
    unittest.main()
