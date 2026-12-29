"""旧控制台替换前的纯数据规则。只在内存中比较字段，不读取或签发发布材料。"""
import unittest

from standard_previous_console import validate_publication


OCI = ('application/vnd.oci.image.manifest.v1+json',
       'application/vnd.oci.image.config.v1+json',
       'application/vnd.oci.image.layer.v1.tar+gzip')
DOCKER = ('application/vnd.docker.distribution.manifest.v2+json',
          'application/vnd.docker.container.image.v1+json',
          'application/vnd.docker.image.rootfs.diff.tar.gzip')


def digest(char):
    return 'sha256:' + char * 64


def inputs(media=OCI):
    # 摘要只用于区分角色。域名均为保留的 .invalid，数据没有对应站点或发布单。
    source = '1' * 40
    tree = '2' * 40
    image = '/neon/dsga403-control-web'
    lock = image + '@' + digest('3')
    config_id = digest('4')
    stage_sha = '5' * 64
    web = dict(webSource=source, webSourceTree=tree, webImage='registry.invalid' + lock,
               runtime='builder.invalid/nginxinc/nginx-unprivileged@' + digest('6'), nginxSHA256='7' * 64)
    build = dict(source=source, sourceTree=tree, image='stage.invalid' + lock, imageConfig=config_id,
                 baseReference=web['runtime'], baseConfig=digest('8'), nginxSHA256=web['nginxSHA256'],
                 assets={'index.html': '9' * 64, 'assets/index-example.js': 'a' * 64},
                 formalHarbor='pending', installed228=False)
    harbor = dict(source=source, sourceTree=tree, status='PUBLISHED_VERIFIED', installed228=False,
                  stageReceiptSHA256='sha256:' + stage_sha, config=config_id, manifest=digest('3'),
                  image='release.invalid' + lock, tag='release.invalid' + image + ':candidate-' + source[:16],
                  descriptors=3)
    manifest = dict(schemaVersion=2, mediaType=media[0],
                    config=dict(mediaType=media[1], digest=config_id, size=512),
                    layers=[dict(mediaType=media[2], digest=digest('b'), size=42),
                            dict(mediaType=media[2], digest=digest('c'), size=53)])
    config = dict(os='linux', architecture='amd64',
                  rootfs=dict(type='layers', diff_ids=[digest('d'), digest('e')]),
                  config=dict(User='101:101', Entrypoint=['nginx', '-g', 'daemon off;'], Cmd=[],
                              ExposedPorts={'8080/tcp': {}}, Labels={'org.opencontainers.image.revision': source}))
    return dict(web=web, build=build, harbor=harbor, manifest=manifest, config=config,
                config_size=512, stage_sha=stage_sha)


class PreviousConsoleTest(unittest.TestCase):
    def reject(self, *changes):
        # 每个子例从同一有效向量重新开始，只动一个值，防止前一个拒绝条件掩盖后一个。
        for path, value in changes:
            with self.subTest(field=path, value=value):
                args = inputs()
                row = args
                for key in path[:-1]:
                    row = row[key]
                row[path[-1]] = value
                with self.assertRaises(ValueError):
                    validate_publication(**args)

    def test_previous_oci_and_docker_publications(self):
        for media in (OCI, DOCKER):
            with self.subTest(media=media[0]):
                self.assertIsNone(validate_publication(**inputs(media)))

    def test_source_commit_and_git_tree_are_independent(self):
        self.reject(
            (('web', 'webSource'), 'f' * 40),
            (('web', 'webSourceTree'), 'f' * 40),
            (('build', 'source'), 'f' * 40),
            (('build', 'sourceTree'), 'f' * 40),
            (('harbor', 'source'), 'f' * 40),
            (('harbor', 'sourceTree'), 'f' * 40),
        )

    def test_stage_hash_status_and_install_boundary(self):
        self.reject(
            (('stage_sha',), 'f' * 64),
            (('harbor', 'stageReceiptSHA256'), '5' * 64),
            (('harbor', 'stageReceiptSHA256'), digest('f')),
            (('build', 'formalHarbor'), 'published'),
            (('harbor', 'status'), 'pending'),
            (('build', 'installed228'), True),
            (('harbor', 'installed228'), True),
        )

    def test_image_digest_repository_and_candidate_tag(self):
        other = '/neon/dsga403-control-web@' + digest('f')
        wrong_repo = '/neon/another-web@' + digest('3')
        self.reject(
            (('web', 'webImage'), 'registry.invalid' + other),
            (('build', 'image'), 'stage.invalid' + other),
            (('build', 'image'), 'stage.invalid' + wrong_repo),
            (('build', 'image'), 'release.invalid/neon/dsga403-control-web@' + digest('3')),
            (('harbor', 'manifest'), digest('f')),
            (('harbor', 'image'), 'release.invalid' + other),
            (('harbor', 'image'), 'release.invalid' + wrong_repo),
            (('harbor', 'tag'), 'release.invalid/neon/dsga403-control-web:candidate-' + 'f' * 16),
            (('harbor', 'tag'), 'other.invalid/neon/dsga403-control-web:candidate-' + '1' * 16),
        )

    def test_runtime_nginx_and_asset_inventory(self):
        self.reject(
            (('build', 'baseReference'), 'other.invalid/nginxinc/nginx-unprivileged@' + digest('6')),
            (('build', 'baseConfig'), '8' * 64),
            (('build', 'nginxSHA256'), 'f' * 64),
            (('build', 'assets'), {'assets/index-example.js': 'a' * 64}),
            (('build', 'assets'), {'index.html': '9' * 64, 'assets/index.css': 'a' * 64}),
            (('build', 'assets', 'index.html'), 'bad'),
            (('build', 'assets', '../extra.js'), 'f' * 64),
            (('build', 'assets', 'assets\\extra.js'), 'f' * 64),
        )

    def test_manifest_and_config_descriptor(self):
        self.reject(
            (('build', 'imageConfig'), digest('f')),
            (('harbor', 'config'), digest('f')),
            (('manifest', 'config', 'digest'), digest('f')),
            (('manifest', 'config', 'size'), 513),
            (('config_size',), 513),
            (('manifest', 'schemaVersion'), 1),
            (('manifest', 'mediaType'), 'application/vnd.oci.image.index.v1+json'),
            (('manifest', 'artifactType'), 'application/octet-stream'),
            (('manifest', 'subject'), {}),
            (('manifest', 'config', 'data'), 'AA=='),
            (('manifest', 'layers', 0, 'urls'), ['https://unrelated.invalid/layer']),
            (('manifest', 'layers', 0, 'size'), 0),
            (('manifest', 'layers', 1, 'digest'), 'c' * 64),
        )

    def test_binary_size_must_be_positive_integer_even_when_equal(self):
        for size in (0, -1, True, 512.0):
            with self.subTest(size=size):
                args = inputs()
                args['manifest']['config']['size'] = args['config_size'] = size
                with self.assertRaises(ValueError):
                    validate_publication(**args)

    def test_runtime_user_entrypoint_port_and_revision(self):
        self.reject(
            (('config', 'os'), 'windows'),
            (('config', 'architecture'), 'arm64'),
            (('config', 'config', 'User'), '101:0'),
            (('config', 'config', 'User'), '0:101'),
            (('config', 'config', 'Entrypoint'), ['nginx']),
            (('config', 'config', 'Cmd'), ['-v']),
            (('config', 'config', 'ExposedPorts'), {'8080/udp': {}}),
            (('config', 'config', 'Labels', 'org.opencontainers.image.revision'), 'f' * 40),
        )

    def test_rootfs_chain_ordered_entries_require_one_diff_id_per_layer(self):
        self.reject(
            (('config', 'rootfs', 'type'), 'other'),
            (('config', 'rootfs', 'diff_ids'), [digest('d')]),
            (('config', 'rootfs', 'diff_ids'), [digest('d'), digest('e'), digest('f')]),
            (('config', 'rootfs', 'diff_ids', 1), 'bad'),
        )
        args = inputs()
        args['manifest']['layers'].pop()
        args['config']['rootfs']['diff_ids'].pop()
        args['harbor']['descriptors'] = 2
        with self.assertRaises(ValueError):
            validate_publication(**args)

    def test_duplicate_layer_counts_once_for_harbor_but_twice_for_rootfs(self):
        args = inputs()
        layers = args['manifest']['layers']
        layers.append(layers[0].copy())
        diffs = args['config']['rootfs']['diff_ids']
        diffs.append(diffs[0])
        # 一个配置和两个不同层，清单和根盘仍保留三个有序层。
        self.assertIsNone(validate_publication(**args))
        layers[-1]['size'] += 1
        with self.assertRaises(ValueError):
            validate_publication(**args)
        layers[-1]['size'] = layers[0]['size']
        args['harbor']['descriptors'] = 4
        with self.assertRaises(ValueError):
            validate_publication(**args)
        args['harbor']['descriptors'] = 3
        diffs.pop()
        with self.assertRaises(ValueError):
            validate_publication(**args)
