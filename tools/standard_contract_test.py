"""验证危险边界：输入漂移、集群切换、符号链接、只读观察与仓库认证。"""
import argparse
import errno
import hashlib
import http.server
import importlib.util
import json
import os
import pathlib
import tempfile
import threading
import unittest
import shutil
import ssl
import subprocess
from unittest.mock import patch
from standard_contract import sql_wake_policy
from standard_contract import OperationContract, atomic_json, input_manifest, lock_state, private_state, verify_images, preflight_image_references


from standard_contract import configure_compute_startup, verify_packaged_control_charts


from standard_contract import bind_sql_wake, ready_control_policy, verify_sql_wake_catalog


class SQLWakeBindings(unittest.TestCase):
    def setUp(self):
        root = pathlib.Path(__file__).resolve().parents[1] / 'profiles/standard-site/values'
        self.values = {p.stem: json.loads(p.read_bytes()) for p in sorted(root.glob('*.json'))}
        self.values['runtime-access']['workloadNamespace'] = 'customers'
        self.public = self.values['core']['proxy']['service']['public']
        self.public['externalTrafficPolicy'] = 'Local'
        self.policy = dict(enabled=True, proxyPort=18443, brokerPort=19443, certificateDays=60,
                           connectTimeoutSeconds=109, externalTrafficPolicy='Local')
        self.site = dict(name='first', namespaces=dict(workload='customers'), sqlWake=self.policy,
                         sqlService=dict(type='NodePort', host='sql.example.org', nodePort=self.public['nodePort']),
                         releases={k: dict(release=k + '-test') for k in ('adapter', 'control', 'core')})

    def test_wake_grant_follows_api_not_runner(self):
        for fixed in (False, True):
            with self.subTest(fixed=fixed):
                values = json.loads(json.dumps(self.values))
                access = values['runtime-access']
                access['fixedRunnerAccess'] = {'enabled': fixed}
                site = json.loads(json.dumps(self.site))
                site['releases']['control']['namespace'] = site['namespaces']['workload']
                bind_sql_wake(site, values)
                self.assertEqual(access['sqlWakeApiNamespace'], site['releases']['control']['namespace'])
                self.assertIs(access['sqlWakeObservationEnabled'], True)
                self.assertEqual(access['fixedRunnerAccess'], {'enabled': fixed})

    def test_wake_rejects_wrong_api_release_namespace(self):
        self.site['releases']['control']['namespace'] = 'wrong-issuer'
        before = json.dumps(self.values, sort_keys=True)
        with self.assertRaisesRegex(RuntimeError, '命名空间'):
            bind_sql_wake(self.site, self.values)
        self.assertEqual(json.dumps(self.values, sort_keys=True), before)

    def test_wake_refuses_prebound_subject(self):
        for preset in ('foreign', 'customers', True, None):
            with self.subTest(preset=preset):
                self.values['runtime-access']['sqlWakeApiNamespace'] = preset
                with self.assertRaisesRegex(RuntimeError, '不能提前授予'):
                    bind_sql_wake(self.site, self.values)
                self.assertNotIn('sqlWake', self.values['control'])

    def test_disabled_preserves_values_and_permissions(self):
        del self.site['sqlWake']
        del self.public['externalTrafficPolicy']
        original = json.dumps(self.values)
        self.assertIsNone(bind_sql_wake(self.site, self.values))
        self.assertEqual(original, json.dumps(self.values))
        self.site['sqlWake'] = dict(enabled=False, brokerPort=19443)
        with self.assertRaises(RuntimeError):
            bind_sql_wake(self.site, self.values)

    def test_explicit_ingress_preserves_data_pool(self):
        core = self.values['core']
        pool = json.dumps(core.get('placement'))
        route = dict(scope='NodePort', controlPlaneTaint={'key': 'node-role.kubernetes.io/control-plane', 'value': ''})
        core['proxy']['ingressPlacement'] = json.loads(json.dumps(route))
        bind_sql_wake(self.site, self.values)
        self.assertEqual(core['proxy']['ingressPlacement'], route)
        self.assertEqual(core['proxy']['workloadKind'], 'DaemonSet')
        self.assertEqual(json.dumps(core.get('placement')), pool)

    def test_ingress_rejects_general_toleration(self):
        for bad in (None, {}, {'key': '', 'value': ''}, {'key': 'reserved', 'value': 'other'},
                    {'key': 'node-role.kubernetes.io/master', 'value': '*'},
                    {'key': 'node-role.kubernetes.io/control-plane', 'value': '', 'operator': 'Exists'}):
            self.values['core']['proxy']['ingressPlacement'] = dict(scope='NodePort', controlPlaneTaint=bad)
            before = json.dumps(self.values)
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                bind_sql_wake(self.site, self.values)
            self.assertEqual(json.dumps(self.values), before)

    def test_ingress_rejects_scope_without_nodeport(self):
        del self.policy['externalTrafficPolicy']
        self.site['sqlService'] = dict(type='ClusterIP')
        self.public.clear()
        self.public.update(type='ClusterIP', enabled=False)
        self.values['core']['proxy']['ingressPlacement'] = dict(scope='NodePort')
        with self.assertRaises(RuntimeError):
            bind_sql_wake(self.site, self.values)

    def test_public_wake_keeps_route_and_placement(self):
        core = self.values['core']
        expected = json.loads(json.dumps(core))
        bind_sql_wake(self.site, self.values)
        self.assertEqual(core['proxy'].pop('workloadKind'), 'DaemonSet')
        self.assertTrue(core['proxy'].pop('sqlWake')['enabled'])
        expected['proxy'].pop('sqlWake', None)
        expected['proxy'].pop('workloadKind', None)
        self.assertEqual(core, expected)

    def test_public_wake_rejects_loss_of_client_source(self):
        for key in (self.public, self.policy):
            with self.subTest(policy=key is self.policy):
                saved = key.pop('externalTrafficPolicy')
                try:
                    before = json.dumps(self.values)
                    with self.assertRaises(RuntimeError):
                        bind_sql_wake(self.site, self.values)
                    self.assertEqual(json.dumps(self.values), before)
                finally:
                    key['externalTrafficPolicy'] = saved

    def test_derive_consistent_names_and_permissions(self):
        bound = bind_sql_wake(self.site, self.values)
        proxy = self.values['core']['proxy']['sqlWake']
        control = self.values['control']
        adapter = self.values['adapter']['sqlWake']
        self.assertEqual(len(set(bound['names'].values())), 7)
        self.assertEqual(bound['days'], 60)
        self.assertEqual(proxy['proxyTokenSecret'], adapter['proxyTokenSecret'])
        self.assertEqual(bound['adapter'], proxy['serviceName'] + '.customers.svc')
        self.assertEqual(bound['adapter'], control['sqlWake']['adapterName'])
        self.assertEqual(self.values['adapter']['fullnameOverride'], control['sqlWake']['adapterServiceAccount'])
        self.assertEqual(bound['broker'], control['sqlWake']['serviceName'] + '.customers.svc')
        self.assertEqual(bound['broker'], adapter['brokerName'])
        self.assertEqual(proxy['proxyPort'], adapter['proxyPort'])
        self.assertEqual(adapter['brokerPort'], control['sqlWake']['brokerPort'])
        self.assertEqual({s['connectTimeoutSeconds'] for s in (proxy, adapter, control['sqlWake'])}, {109})
        self.assertTrue(self.values['runtime-access']['sqlWakeObservationEnabled'])
        self.assertFalse(control['dsga']['autoSuspensionEnabled'])
        ready_control_policy(control, self.site)
        self.assertTrue(control['dsga']['autoSuspensionEnabled'])
        self.assertFalse(control['api'].get('scaleToZeroEnabled', False))

    def test_internal_only_uses_distinct_identity_per_site(self):
        del self.policy['externalTrafficPolicy']
        self.site['sqlService'] = dict(type='ClusterIP')
        self.public.clear()
        self.public.update(type='ClusterIP', enabled=False)
        original = json.dumps(self.values)
        previous = self.values['core']['proxy'].get('workloadKind')
        first = bind_sql_wake(self.site, self.values)
        self.assertEqual(previous, self.values['core']['proxy'].get('workloadKind'))
        self.assertEqual(first, bind_sql_wake(self.site, json.loads(original)))
        self.site['name'] = 'next'
        second = bind_sql_wake(self.site, json.loads(original))
        self.assertTrue(set(first['names'].values()).isdisjoint(second['names'].values()))

    def test_reject_invalid_inputs_before_binding(self):
        original = json.dumps(self.values)
        for key, value in (('proxyPort', 8080), ('brokerPort', 8788), ('enabled', 1),
                           ('connectTimeoutSeconds', 151), ('connectTimeoutSeconds', 4),
                           ('certificateDays', False), ('externalTrafficPolicy', 'Cluster'),
                           ('proxyToken', 'invalid'), ('brokerPort', 65536)):
            with self.subTest(field=key, value=value), self.assertRaises(RuntimeError):
                bind_sql_wake(dict(self.site, sqlWake={**self.policy, key: value}), self.values)
        self.assertEqual(original, json.dumps(self.values))
        del self.public['externalTrafficPolicy']
        with self.assertRaises(RuntimeError):
            bind_sql_wake(self.site, self.values)

    def test_refuse_partial_wiring_or_credential_alias(self):
        before = json.dumps(self.values)
        reserved = bind_sql_wake(self.site, json.loads(before))['names']['ticket']
        for section, key, value in (('runtime-access', 'apiServiceAccount', 'other'),
                                    ('runtime-access', 'sqlWakeObservationEnabled', True),
                                    ('adapter', 'proxyTokenSecret', reserved),
                                    ('adapter', 'fullnameOverride', 'default'),
                                    ('adapter', 'sqlWake', dict(enabled=True))):
            v = json.loads(before)
            v[section][key] = value
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                pristine = json.dumps(v)
                bind_sql_wake(self.site, v)
            self.assertEqual(pristine, json.dumps(v))

    def test_all_compute_profiles_bind_adapter(self):
        adapter = self.values['adapter']
        supply = dict(adapter_service_account=adapter['fullnameOverride'])
        release = dict(creation=dict(vm=dict(generic_guest=dict(supply=supply))))
        catalog = dict(releases=[release, json.loads(json.dumps(release))])
        verify_sql_wake_catalog(catalog, adapter)
        supply['adapter_service_account'] = 'other'
        with self.assertRaises(RuntimeError):
            verify_sql_wake_catalog(catalog, adapter)
        supply.clear()
        with self.assertRaises(RuntimeError):
            verify_sql_wake_catalog(catalog, adapter)
class StateLockCleanup(unittest.TestCase):
    def test_contended_descriptor_closes_before_error_escapes(self):
        # Linux keeps the holder live. Inspect the lock inode while the
        # conflict traceback is still reachable, before garbage collection.
        with tempfile.TemporaryDirectory() as directory:
            state = pathlib.Path(directory).resolve()
            with lock_state(state) as holder:
                identity = os.fstat(holder.fileno())
                for readonly in (False, True):
                    try:
                        unexpected = lock_state(state, readonly=readonly)
                    except BlockingIOError:
                        opened = []
                        for name in os.listdir('/proc/self/fd'):
                            try:
                                info = os.fstat(int(name))
                            except OSError as error:
                                # listdir has already closed its own descriptor.
                                if error.errno != errno.EBADF:
                                    raise
                                continue
                            if os.path.samestat(identity, info):
                                opened.append(int(name))
                        self.assertEqual(opened, [holder.fileno()])
                    else:
                        unexpected.close()
                        self.fail('Contending lock unexpectedly acquired')
            with lock_state(state) as next_holder:
                self.assertTrue(os.path.samestat(identity, os.fstat(next_holder.fileno())))


class PackagedControlCharts(unittest.TestCase):
    """两个对象库互相不可见。分别模拟源码和 tar 内文件，不需要凭据、集群或网络。"""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        self.site = self.root / 'profiles/standard-site/site.json'
        self.site.parent.mkdir(parents=True)
        self.site.write_text('{"releases":{"control":{"chart":"../../control-plane-chart/neon-control-plane"}}}')
        self.trees = {'helm': 'a' * 40, 'cp': 'b' * 40}
        self.dirs = {'helm': self.root / 'charts/neon-control-plane',
                     'cp': self.root / 'control-plane-chart/neon-control-plane'}
        self.files = {}
        for repo, directory in self.dirs.items():
            (directory / 'templates').mkdir(parents=True)
            self.files[repo] = {'Chart.yaml': b'name: neon-control-plane\nversion: ' + repo.encode() + b'\n',
                                'values.yaml': b'worker: {}\n', 'values.schema.json': b'{}',
                                'templates/api.yaml': b'api', 'templates/worker.yaml': b'worker',
                                'templates/realtime-credentials.yaml': b'realtime'}
            if repo == 'helm':
                self.files[repo].update({'README.md': b'docs', '.helmignore': b'*.bak'})
            for name, raw in self.files[repo].items():
                (directory / name).write_bytes(raw)

    def git(self, repo, *args):
        tree = self.trees[repo]
        files = self.files[repo]
        if args == ('rev-parse', 'HEAD:charts/neon-control-plane'):
            return tree.encode() + b'\n'
        if args == ('show', tree + ':Chart.yaml'):
            return files['Chart.yaml']
        self.assertEqual(args, ('ls-tree', '-rz', tree))
        def entry(name, data):
            digest = hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()
            return f'100644 blob {digest}\t{name}\0'.encode()
        return b''.join(entry(k, v) for k, v in files.items())

    def check_bundle(self):
        verify_packaged_control_charts(self.root, self.git, 'helm', 'cp', 'a' * 40, 'b' * 40)

    def test_separate_repositories_and_catalog_metadata(self):
        self.check_bundle()

    def test_wrong_chart_path(self):
        self.site.write_bytes(self.site.read_bytes().replace(b'control-plane-chart', b'charts'))
        with self.assertRaises(RuntimeError):
            self.check_bundle()

    def test_duplicate_chart(self):
        self.site.write_bytes(self.site.read_bytes().replace(b'"chart":', b'"chart":"x","chart":'))
        with self.assertRaises(RuntimeError):
            self.check_bundle()

    def test_source_runtime_drift(self):
        for name in self.files['cp'].keys() - {'Chart.yaml'}:
            old = self.files['cp'][name]
            path = self.dirs['cp'] / name
            self.files['cp'][name] = b'old'
            path.write_bytes(b'old')
            with self.subTest(path=name), self.assertRaisesRegex(RuntimeError, 'runtime differs'):
                self.check_bundle()
            self.files['cp'][name] = old
            path.write_bytes(old)

    def test_changed_app_version(self):
        self.files['cp']['Chart.yaml'] += b'appVersion: custom\n'
        with self.assertRaisesRegex(RuntimeError, 'runtime differs'):
            self.check_bundle()

    def test_stale_in_both_packaged_copies(self):
        for directory in self.dirs.values():
            (directory / 'templates/worker.yaml').write_bytes(b'old')
        with self.assertRaisesRegex(RuntimeError, 'differs from source'):
            self.check_bundle()

    def test_missing_template(self):
        (self.dirs['cp'] / 'templates/api.yaml').unlink()
        with self.assertRaises(RuntimeError):
            self.check_bundle()

    def test_extra_runtime_template(self):
        (self.dirs['cp'] / 'templates/extra.yaml').write_bytes(b'extra')
        with self.assertRaises(RuntimeError):
            self.check_bundle()

    def test_mode_drift(self):
        (self.dirs['cp'] / 'values.yaml').chmod(0o755)
        with self.assertRaises(RuntimeError):
            self.check_bundle()

    def test_link_in_actual_chart(self):
        path = self.dirs['cp'] / 'values.yaml'
        path.unlink()
        path.symlink_to(self.dirs['helm'] / 'values.yaml')
        with self.assertRaises(RuntimeError):
            self.check_bundle()

    def test_old_tree(self):
        for repo in self.trees:
            old = self.trees[repo]
            self.trees[repo] = 'c' * 40
            with self.subTest(repo=repo), self.assertRaises(RuntimeError):
                self.check_bundle()
            self.trees[repo] = old


class SiteStartupBudget(unittest.TestCase):
    def test_no_override_preserves_release(self):
        for worker in ({}, {'computeStartupTimeoutSeconds': 312}):
            original = dict(worker)
            configure_compute_startup({}, {'worker': worker})
            self.assertEqual(worker, original)

    def test_budget_keeps_role_and_node_selector(self):
        for enabled in (False, True):
            for value in (1, 300, 720, 2147483647):
                original = {'enabled': enabled, 'nodeSelector': {'pool': 'a'}}
                control = {'worker': dict(original)}
                configure_compute_startup({'worker': {'computeStartupTimeoutSeconds': value}}, control)
                self.assertEqual(control['worker'], dict(original, computeStartupTimeoutSeconds=value))

    def test_invalid_worker_does_not_change_release(self):
        bad = [None, False, {}, [], {'enabled': False}, {'computeStartupTimeoutSeconds': 1, 'nodeSelector': {}}]
        bad.extend({'computeStartupTimeoutSeconds': v} for v in (None, True, '300', 1.0, 1.5, 0, -1, 2147483648))
        for worker in bad:
            control = {'worker': {'enabled': True}}
            with self.subTest(worker=worker), self.assertRaises(RuntimeError):
                configure_compute_startup({'worker': worker}, control)
            self.assertEqual(control, {'worker': {'enabled': True}})


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), pathlib.Path(__file__).with_name(name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProductVersion(unittest.TestCase):
    def test_product_version_format(self):
        from standard_contract import product_version

        for value in ('v0.1', 'v0.1.0', 'v12.3.45'):
            self.assertEqual(product_version(value), value)
        for value in ('0.1', 'v0', 'v00.1', 'v0.01', 'v0.1.00', 'v0.1.0.1', 'v0.1-rc',
                      'v0.1\n', 'v０.１', '', None, True, 1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                product_version(value)

    def test_product_successor_requires_explicit_version(self):
        from standard_contract import product_receipt, set_product_version

        lock = {'helmCommit': '1'*40, 'productVersion': 'v0.1'}
        set_product_version(lock, None)
        self.assertEqual(lock, {'helmCommit': '1'*40})
        self.assertEqual(product_receipt(json.dumps(lock).encode()), {})
        set_product_version(lock, 'v0.1.1')
        raw = json.dumps(lock, indent=2).encode() + b'\n'
        self.assertEqual(product_receipt(raw), {'productVersion': 'v0.1.1',
                                                'sourceLockSHA256': hashlib.sha256(raw).hexdigest()})
        with self.assertRaises(ValueError):
            product_receipt(b'{"productVersion":"v0.1","productVersion":"v0.1.1"}')
        with self.assertRaises(ValueError):
            product_receipt(b'{"productVersion":null}')
        with self.assertRaises(ValueError):
            product_receipt(b'{"productVersion":"v0.1","controlRelease":{"productVersion":"v0.2"}}')

    def test_product_install_and_resume(self):
        with tempfile.TemporaryDirectory() as work:
            root = pathlib.Path(work).resolve()
            tool = root / 'tools' / 'standard-site.py'
            tool.parent.mkdir()
            tool.write_bytes(b'')
            site = root / 'site.json'
            config = {'catalogTemplate': 'catalog.json', 'releases': {}}
            site.write_text(json.dumps(config))
            (root / 'catalog.json').write_bytes(b'{}')
            raw = b'{"productVersion":"v0.1"}\n'
            pin = hashlib.sha256(raw).hexdigest()
            (root / 'standard-source-lock.json').write_bytes(raw)
            sums = root / 'SHA256SUMS'
            sums.write_text(pin + '  standard-source-lock.json\n')
            receipt = {}
            OperationContract(site, config, receipt, tool, fresh=True)
            self.assertEqual(receipt['productVersion'], 'v0.1')
            self.assertEqual(receipt['sourceLockSHA256'], pin)
            OperationContract(site, config, receipt, tool)
            for change in ({'productVersion': 'v0.2'}, {'sourceLockSHA256': 'a'*64}):
                with self.subTest(change=change), self.assertRaises(RuntimeError):
                    OperationContract(site, config, dict(receipt, **change), tool)
            sums.write_text('0'*64 + '  standard-source-lock.json\n')
            with self.assertRaisesRegex(RuntimeError, 'inventory'):
                OperationContract(site, config, {}, tool, fresh=True)


class InputContract(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)
        (self.root / 'chart').mkdir()
        (self.root / 'tools').mkdir()
        self.config = {'catalogTemplate': 'catalog.json', 'releases': {'core': {'values': 'values.json', 'chart': 'chart'}}}
        for file, text in [('site.json', json.dumps(self.config)), ('catalog.json', '{}'), ('values.json', '{}'), ('chart/template.yaml', 'kind: Service'), ('tools/action.py', '# 原工具')]:
            (self.root / file).write_text(text)
        self.file, self.tools = self.root / 'site.json', self.root / 'tools/action.py'

    def contract(self, report=None):
        return OperationContract(self.file, self.config, report if report is not None else {}, self.tools, fresh=not bool(report))

    def test_each_referenced_input_change_blocks_continuation(self):
        for file in ('site.json', 'catalog.json', 'values.json', 'chart/template.yaml', 'tools/action.py'):
            with self.subTest(file=file):
                original = (self.root / file).read_bytes()
                contract = self.contract()
                (self.root / file).write_bytes(original + b' ')
                with self.assertRaisesRegex(RuntimeError, '输入'):
                    contract.check('cluster-a')
                (self.root / file).write_bytes(original)

    def test_changed_cluster_cannot_continue(self):
        contract = self.contract()
        contract.check('cluster-a')
        with self.assertRaisesRegex(RuntimeError, '集群'):
            contract.check('cluster-b')

    def test_resume_checks_complete_manifest(self):
        report = {}
        self.contract(report)
        report['steps'] = {'installed': {'status': 'completed'}}
        self.contract(report)
        (self.root / 'chart/new.yaml').write_text('kind: Secret')
        with self.assertRaises(RuntimeError):
            self.contract(report)

    def test_legacy_mutation_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, '历史收据'):
            self.contract({'steps': {'submitted': {}}})
        with self.assertRaisesRegex(RuntimeError, '历史收据'):
            self.contract({'status':'installed','steps':{}})

    def test_parent_symlink_rejected_before_resolve(self):
        actual = self.root / 'real'
        actual.mkdir(mode=0o700)
        link = self.root / 'link'
        link.symlink_to(actual, target_is_directory=True)
        with self.assertRaises(RuntimeError):
            private_state(link / 'nested')
        self.assertFalse((actual / 'nested').exists())

    def test_symlink_lock_and_receipt_cannot_overwrite_target(self):
        state = private_state(self.root / 'state')
        target = self.root / 'unrelated'
        target.write_text('preserve')
        for name in ('lock', 'receipt.json'):
            (state / name).symlink_to(target)
            with self.assertRaises(RuntimeError):
                lock_state(state) if name == 'lock' else atomic_json(state / name, {'changed': True})
            (state / name).unlink()
        self.assertEqual(target.read_text(), 'preserve')

    def test_inspect_does_not_create_state(self):
        with self.assertRaises(FileNotFoundError):
            private_state(self.root / 'absent', readonly=True)
        self.assertFalse((self.root / 'absent').exists())

    def test_install_inspect_is_offline_and_preserves_receipt_bytes(self):
        state = private_state(self.root / 'state')
        lock_state(state).close()
        receipt = {'inputSHA256': hashlib.sha256(self.file.read_bytes()).hexdigest(), 'status': 'installed', 'steps': {}}
        atomic_json(state / 'receipt.json', receipt)
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in state.iterdir()}
        with patch('subprocess.run', side_effect=AssertionError('只读离线检查不能执行命令')):
            site = load('standard-site').Site(argparse.Namespace(action='inspect', site=str(self.file), state=str(state)))
        site.lock.close()
        self.assertEqual(before, {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in state.iterdir()})


class RegistryContract(unittest.TestCase):
    def setUp(self):
        owner = self
        self.auth, self.wrong_digest, self.external_realm, self.redirect = False, False, False, False
        self.requests = []
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_HEAD(self):
                owner.requests.append((self.command, self.path))
                if owner.redirect:
                    self.send_response(302)
                    self.send_header('Location', 'http://untrusted.invalid/collect')
                elif owner.auth and self.headers.get('Authorization') != 'Bearer read-only-fixture':
                    self.send_response(401)
                    realm = 'http://untrusted.invalid/token' if owner.external_realm else 'http://' + owner.registry + '/token'
                    self.send_header('WWW-Authenticate', 'Bearer realm="' + realm + '",service="generic-registry"')
                else:
                    self.send_response(200)
                    self.send_header('Docker-Content-Digest', 'sha256:' + ('b' if owner.wrong_digest else 'a') * 64)
                self.end_headers()
            def do_GET(self):
                owner.requests.append((self.command, self.path))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"token":"read-only-fixture"}')
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.registry = '127.0.0.1:' + str(server.server_port)
        self.config = {'registry': self.registry, 'registryAccess': {'scheme': 'http', 'allowPlainHTTP': True}}
        self.ref = self.registry + '/product/component@sha256:' + 'a' * 64

    def test_anonymous_v2_without_harbor_specific_token_endpoint(self):
        self.assertEqual(verify_images(self.config, [self.ref]), [self.ref])
        self.assertEqual(len(self.requests), 1)

    def test_bearer_challenge_uses_declared_same_origin_and_pull_scope(self):
        self.auth = True
        verify_images(self.config, [self.ref])
        self.assertEqual([r[0] for r in self.requests], ['HEAD', 'GET', 'HEAD'])
        self.assertIn('scope=repository%3Aproduct%2Fcomponent%3Apull', self.requests[1][1])

    def test_untrusted_token_origin_never_contacted(self):
        self.auth = self.external_realm = True
        with self.assertRaisesRegex(RuntimeError, '同源'):
            verify_images(self.config, [self.ref])
        self.assertEqual(len(self.requests), 1)

    def test_wrong_digest_rejected(self):
        self.wrong_digest = True
        with self.assertRaisesRegex(RuntimeError, '摘要'):
            verify_images(self.config, [self.ref])

    def test_http_requires_explicit_opt_in(self):
        self.config['registryAccess'].pop('allowPlainHTTP')
        with self.assertRaisesRegex(RuntimeError, '显式'):
            verify_images(self.config, [self.ref])
        self.assertFalse(self.requests)

    def test_redirect_never_followed(self):
        self.redirect = True
        with self.assertRaisesRegex(RuntimeError, '重定向'):
            verify_images(self.config, [self.ref])
        self.assertEqual(len(self.requests), 1)

    def test_external_or_mutable_reference_never_contacted(self):
        for ref in ('other.invalid/product/image@sha256:' + 'a'*64, self.registry + '/product/image:latest'):
            with self.assertRaises(RuntimeError):
                verify_images(self.config, [ref])
        self.assertFalse(self.requests)

    def test_private_registry_requires_both_explicit_credentials(self):
        self.config['registryAccess'].update(usernameEnv='NEON_TEST_REGISTRY_USER', passwordEnv='NEON_TEST_REGISTRY_PASSWORD')
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(RuntimeError, '环境变量'):
            verify_images(self.config, [self.ref])
        self.assertFalse(self.requests)

    def test_https_private_ca_is_verified_and_never_downgraded(self):
        with tempfile.TemporaryDirectory() as directory:
            key, cert = pathlib.Path(directory)/'key', pathlib.Path(directory)/'ca.crt'
            subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-keyout',str(key),'-out',str(cert),'-days','1','-subj','/CN=localhost','-addext','subjectAltName=IP:127.0.0.1'],check=True,capture_output=True,timeout=20)
            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):pass
                def do_HEAD(self):
                    self.send_response(200);self.send_header('Docker-Content-Digest','sha256:'+'a'*64);self.end_headers()
            server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);context.load_cert_chain(cert,key)
            server.socket = context.wrap_socket(server.socket,server_side=True)
            threading.Thread(target=server.serve_forever,daemon=True).start()
            try:
                registry='127.0.0.1:'+str(server.server_port);ref=registry+'/project/image@sha256:'+'a'*64
                config={'registry':registry,'registryAccess':{'scheme':'https','caFile':str(cert)}}
                self.assertEqual(verify_images(config,[ref]),[ref])
                config['registryAccess'].pop('caFile')
                with self.assertRaisesRegex(RuntimeError,'未确认'):verify_images(config,[ref])
            finally:server.shutdown();server.server_close()


class SiteGeneration(unittest.TestCase):
    def test_site_budget_reaches_only_control_values(self):
        module = load('standard-init')
        source = pathlib.Path(__file__).resolve().parents[1] / 'profiles/standard-site'
        settings = json.loads((source / 'site-input.example.json').read_text())
        settings.update(name='site-1', registry='registry-1.invalid:5000', storageClass='storage-1',
                        workloadNamespace='product-1', platformNamespace='neon-control-1',
                        computeNodeSelector={'example/pool': '1'}, allowLabHTTPObjectStorage=True)
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            baseline = module.generate(settings, root / 'baseline')
            settings['worker'] = {'computeStartupTimeoutSeconds': 720}
            target = module.generate(settings, root / 'target')
            config = json.loads(target.read_bytes())
            self.assertEqual(config, json.loads(baseline.read_bytes()))
            for name, entry in config['releases'].items():
                expected = json.loads((baseline.parent / entry['values']).read_bytes())
                if name == 'control':
                    expected['worker']['computeStartupTimeoutSeconds'] = 720
                self.assertEqual(expected, json.loads((target.parent / entry['values']).read_bytes()))
            settings['worker'] = {'computeStartupTimeoutSeconds': True}
            with self.assertRaisesRegex(RuntimeError, 'computeStartupTimeoutSeconds'):
                module.generate(settings, root / 'invalid')
            self.assertFalse((root / 'invalid').exists())

    def test_two_independent_sites_preserve_digest_and_do_not_reuse_addresses(self):
        module = load('standard-init')
        original = pathlib.Path(__file__).resolve().parents[1] / 'profiles/standard-site'
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            for number in (1, 2):
                settings = json.loads((original/'site-input.example.json').read_text())
                settings.update(name='site-'+str(number), registry='registry-'+str(number)+'.invalid:5000',storageClass='storage-'+str(number),workloadNamespace='product-'+str(number),platformNamespace='neon-control-'+str(number),computeNodeSelector={'example/pool':str(number)},allowLabHTTPObjectStorage=True)
                output = root / str(number)
                file = module.generate(settings, output)
                generated = json.loads(file.read_text())
                self.assertEqual(generated['registry'],settings['registry'])
                self.assertEqual(generated['computeNodeSelector'],settings['computeNodeSelector'])
                site=object.__new__(load('standard-site').Site);site.config=generated;site.ns=generated['namespaces'];site.entries=generated['releases'];site.domain=generated['clusterDomain'];site.values={name:json.loads((output/entry['values']).read_text()) for name,entry in site.entries.items()};site.wireNamespaces()
                wired=json.dumps(site.values)
                self.assertNotIn('.neon.svc',wired);self.assertNotIn('neon-control-runtime',wired)
                self.assertEqual(site.values['control']['dsga']['nodeReadClusterRole'],site.values['runtime-access']['nodeReadClusterRole'])
                for entry in generated['releases'].values():
                    value=(output/entry['values']).read_text()
                    self.assertNotIn('10.11.',value)
                    self.assertNotIn('registry.invalid/neon/',value)
                    self.assertNotIn('"local-path"',value)
                catalog=json.loads((output/generated['catalogTemplate']).read_text())
                old=json.loads((original/generated['catalogTemplate']).read_text())
                self.assertEqual(catalog['releases'][0]['creation']['image'].split('@')[-1],old['releases'][0]['creation']['image'].split('@')[-1])
                with self.assertRaises(FileExistsError):module.generate(settings,output)

    def test_missing_or_unsafe_inputs_fail_before_output_creation(self):
        module=load('standard-init')
        profile=pathlib.Path(__file__).resolve().parents[1]/'profiles/standard-site'
        settings=json.loads((profile/'site-input.example.json').read_text());settings['allowLabHTTPObjectStorage']=True
        with tempfile.TemporaryDirectory() as directory:
            output=pathlib.Path(directory)/'site'
            for change in ({'computeNodeSelector':{}},{'storageRoots':['/']},{'registry':'10.0.0.1:5000/path'},{'platformNamespace':'default'},{'allowLabHTTPObjectStorage':False},{'clusterDomain':'bad..domain'},{'kubernetesMinor':'999'},{'consoleService':{'type':'NodePort'}}):
                with self.subTest(change=change),self.assertRaises(RuntimeError):module.generate(dict(settings,**change),output)
                self.assertFalse(output.exists())


class ReadOnlyDiagnosis(unittest.TestCase):
    def test_wrong_cluster_and_pending_system_pod_report_without_writes(self):
        module=load('standard-doctor')
        with tempfile.TemporaryDirectory() as directory:
            root=pathlib.Path(directory);state=private_state(root/'state');lock_state(state).close()
            config={'kubeconfig':'/explicit/cluster','registry':'registry.invalid','toolsImage':'registry.invalid/product/tools@sha256:'+'a'*64,'namespaces':{'workload':'product','agent':'kube-system'},'catalogTemplate':'catalog.json','releases':{'core':{'release':'core','namespace':'product','values':'values.json'}}}
            for name,value in [('site.json',config),('values.json',{}),('catalog.json',{}),('state/receipt.json',{'status':'installed','clusterUID':'original-cluster','steps':{}})]:atomic_json(root/name,value)
            before=(state/'receipt.json').read_bytes();modified=(state/'receipt.json').stat().st_mtime_ns;calls=[]
            def run(args,**kwargs):
                calls.append(args)
                if pathlib.Path(args[0]).name=='helm':value=[{'name':'core','namespace':'product','status':'deployed'}]
                elif args[2]=='namespace':value={'metadata':{'uid':'different-cluster'}}
                elif args[2]=='pods':value={'items':[{'metadata':{'namespace':'kube-system','name':'network-pod'},'status':{'phase':'Pending'}}]}
                else:value={'items':[]}
                return subprocess.CompletedProcess(args,0,json.dumps(value).encode(),b'')
            with patch.object(module.subprocess,'run',side_effect=run),patch.object(module,'verify_images',return_value=[]):report=module.diagnose(root/'site.json',state)
            self.assertEqual(report['status'],'attention-required')
            failed={r['code'] for r in report['checks'] if r['ok'] is False}
            self.assertIn('CLUSTER_IDENTITY',failed);self.assertIn('POD_kube-system/network-pod',failed)
            self.assertTrue(all(pathlib.Path(c[0]).name=='helm' and c[1]=='list' or c[0]=='kubectl' and c[1]=='get' for c in calls))
            self.assertEqual(before,(state/'receipt.json').read_bytes());self.assertEqual(modified,(state/'receipt.json').stat().st_mtime_ns)

    def test_registry_failure_precedes_any_preflight_cluster_mutation(self):
        module=load('standard-site')
        with tempfile.TemporaryDirectory() as directory:
            root=pathlib.Path(directory);(root/'catalog.json').write_text('{}')
            site=object.__new__(module.Site);site.base=root;site.config={'registry':'registry.invalid','kubernetesMinor':'36','catalogTemplate':'catalog.json','toolsImage':'registry.invalid/p/image@sha256:'+'a'*64};site.values={};site.report={}
            site.sql_wake = sql_wake_policy(site.config)
            with patch.object(site,'kube',return_value={'serverVersion':{'major':'1','minor':'36','gitVersion':'v1.36.6'}}),patch.object(site,'checkImages',side_effect=RuntimeError('registry unavailable')),patch.object(site,'command',side_effect=AssertionError('不得先操作集群')):
                with self.assertRaisesRegex(RuntimeError,'registry unavailable'):site.preflight()

    def test_node_selector_filters_observed_hosts_before_binding(self):
        module=load('standard-site');site=object.__new__(module.Site);site.config={'computeNodeSelector':{'example/pool':'selected'}}
        nodes=[]
        for name,pool in [('arbitrary-worker-a','selected'),('arbitrary-worker-b','other')]:
            nodes.append({'metadata':{'name':name,'uid':name+'-uid','labels':{'kubernetes.io/os':'linux','kubernetes.io/arch':'amd64','example/pool':pool}},'spec':{},'status':{'allocatable':{'neonvm/kvm':'1'},'conditions':[{'type':'Ready','status':'True'}]}})
        with patch.object(site,'kube',return_value={'items':nodes}):self.assertEqual([n['metadata']['name'] for n in site.eligibleNodes()],['arbitrary-worker-a'])


class EffectiveImageInventory(unittest.TestCase):
    def test_unused_external_values_are_deferred_but_rendered_images_stay_strict(self):
        pin='@sha256:'+'a'*64
        config={'registry':'registry.invalid','toolsImage':'registry.invalid/product/tools'+pin,'registryAccess':{'scheme':'http','allowPlainHTTP':True}}
        external='aaa.invalid/compatibility/unused'+pin
        refs,deferred=preflight_image_references(config,{'optional':{'image':external},'active':{'image':'registry.invalid/product/active'+pin}},{'image':'registry.invalid/product/runtime'+pin})
        self.assertEqual(deferred,1)
        self.assertEqual(refs,{config['toolsImage'],'registry.invalid/product/active'+pin,'registry.invalid/product/runtime'+pin})
        with patch('urllib.request.build_opener') as opener,self.assertRaises(RuntimeError):verify_images(config,[external])
        opener.return_value.open.assert_not_called()

    def test_runtime_catalog_external_image_is_never_filtered_out(self):
        pin='@sha256:'+'a'*64
        config={'registry':'registry.invalid','toolsImage':'registry.invalid/product/tools'+pin,'registryAccess':{'scheme':'http','allowPlainHTTP':True}}
        external='aaa.invalid/product/runtime'+pin
        refs,deferred=preflight_image_references(config,{}, {'image':external})
        self.assertEqual(deferred,0);self.assertIn(external,refs)
        with patch('urllib.request.build_opener') as opener,self.assertRaises(RuntimeError):verify_images(config,refs)
        opener.return_value.open.assert_not_called()


class StandardArchiveReadback(unittest.TestCase):
    """首包与后继包共用同一组自包含输入，测试不调用真实控制面。"""
    def setUp(self):
        from standard_contract import standard_archive_members, verify_standard_archive
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = pathlib.Path(temp.name)
        self.root = base / 'neon-standard'
        self.archive = base / 'neon-standard.tgz'
        (self.root / 'bin').mkdir(parents=True)
        self.pin = b'{"helmCommit": "example"}\n'
        (self.root / 'standard-source-lock.json').write_bytes(self.pin)
        for name in ('helm', 'node', 'host-decommission-check'):
            file = self.root / 'bin' / name
            file.write_bytes(name.encode())
            file.chmod(0o555)
        self.doc = self.root / '标准站点说明.md'
        self.doc.write_text('原始内容\n', encoding='utf-8')
        self.sums = self.root / 'SHA256SUMS'
        self.inventory = ''.join(
            f'{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(self.root).as_posix()}\n'
            for p in sorted(self.root.rglob('*')) if p.is_file()).encode()
        self.sums.write_bytes(self.inventory)
        self.snapshot = standard_archive_members
        self.verify = verify_standard_archive
        self.expected = self.snapshot(self.root, self.inventory, self.pin)

    def pack(self, omit=None, repeat=False):
        import tarfile
        def normalize(member):
            if member.name == omit:
                return None
            member.uid = member.gid = member.mtime = 0
            member.uname = member.gname = ''
            return member
        with tarfile.open(self.archive, 'w:gz') as tar:
            tar.add(self.root, arcname='neon-standard', filter=normalize)
            if repeat:
                tar.add(self.sums, arcname='neon-standard/SHA256SUMS', filter=normalize)

    def test_valid_complete_private_bundle(self):
        self.pack()
        self.assertEqual(self.verify(self.archive, self.expected),
                         hashlib.sha256(self.archive.read_bytes()).hexdigest())

    def test_staging_changes(self):
        for path in (self.doc, self.sums, self.root / 'standard-source-lock.json'):
            with self.subTest(path=path):
                raw = path.read_bytes()
                path.write_bytes(raw + b' ')
                with self.assertRaises(RuntimeError):
                    self.snapshot(self.root, self.inventory, self.pin)
                path.write_bytes(raw)

    def test_changed_content_same_length(self):
        self.doc.write_bytes(b'x' * self.doc.stat().st_size)
        self.pack()
        with self.assertRaisesRegex(RuntimeError, 'member differs'):
            self.verify(self.archive, self.expected)

    def test_runtime_must_stay_executable(self):
        (self.root / 'bin/helm').chmod(0o444)
        with self.assertRaisesRegex(RuntimeError, 'executable'):
            self.snapshot(self.root, self.inventory, self.pin)
        self.pack()
        with self.assertRaisesRegex(RuntimeError, 'metadata'):
            self.verify(self.archive, self.expected)

    def test_omitted_duplicate_and_extra_member(self):
        self.pack(omit='neon-standard/bin/node')
        with self.assertRaisesRegex(RuntimeError, 'Incomplete'):
            self.verify(self.archive, self.expected)
        self.pack(repeat=True)
        with self.assertRaisesRegex(RuntimeError, 'repeated'):
            self.verify(self.archive, self.expected)
        (self.root / 'unlisted').write_bytes(b'unexpected')
        self.pack()
        with self.assertRaisesRegex(RuntimeError, 'Unexpected'):
            self.verify(self.archive, self.expected)

    def test_no_symlink_in_place_of_content(self):
        self.doc.unlink()
        self.doc.symlink_to(self.sums)
        self.pack()
        with self.assertRaises(RuntimeError):
            self.verify(self.archive, self.expected)
        with self.assertRaises(RuntimeError):
            self.snapshot(self.root, self.inventory, self.pin)

    def test_truncated_gzip(self):
        self.pack()
        self.archive.write_bytes(self.archive.read_bytes()[:-4])
        with self.assertRaises((OSError, EOFError, RuntimeError)):
            self.verify(self.archive, self.expected)

    def test_data_after_tar_end(self):
        import gzip
        self.pack()
        with gzip.open(self.archive, 'ab') as stream:
            stream.write(b'unlisted payload')
        with self.assertRaisesRegex(RuntimeError, 'trailer'):
            self.verify(self.archive, self.expected)


class MigrationEvidence(unittest.TestCase):
    """Real, local SHA-1 Git objects only. No platform repository or database."""
    def setUp(self):
        base = pathlib.Path(__file__).resolve().parent
        spec = importlib.util.spec_from_file_location('tested_site_successor', base / 'package-qualified-site-successor.py')
        self.seal = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.seal)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        self.repo = self.root / 'objects'
        self.repo.mkdir()
        self.env = {'PATH': os.environ['PATH'], 'HOME': str(self.root), 'LC_ALL': 'C',
                    'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_ALLOW_PROTOCOL': ''}
        self.run_git('init', '--quiet', '--bare', '--object-format=sha1')
        self.helper = self.seal.load_packaging()
        self.source = self.helper.base
        self.one = {'001_original.sql': b'SELECT 1;\n'}

    def run_git(self, *args, data=b''):
        # Avoid developer config, hooks, credential helpers and signing keys.
        return subprocess.check_output(
            ['git', '-C', str(self.repo), '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
             *args], env=self.env, input=data)

    def commit(self, files, parent=None, mode='100644'):
        entries = []
        for name, body in sorted(files.items()):
            blob = self.run_git('hash-object', '-w', '--stdin', data=body).strip().decode()
            entries.append(f'{mode} blob {blob}\t{name}\n')
        tree = self.run_git('mktree', data=''.join(entries).encode()).strip().decode()
        for name in reversed(self.seal.MIGRATIONS.split('/')):
            tree = self.run_git('mktree', data=f'040000 tree {tree}\t{name}\n'.encode()).strip().decode()
        args = ['-p', parent] if parent else []
        return self.run_git('commit-tree', tree, *args, '-m', 'local contract fixture').decode().strip()

    def delta(self, old, new):
        self.package = pathlib.Path(tempfile.mkdtemp(dir=self.root))
        self.prefix = pathlib.Path('docs/standard/evidence') / ('site-control-' + new[:12])
        self.proof = self.helper.Evidence(self.package / self.prefix)
        with patch.dict(os.environ, self.env, clear=True):
            return self.seal.migration_delta(self.source, self.repo, old, new, self.proof)

    def check_export(self, commit, rows):
        root = self.package
        descriptor = dict(controlPlaneCommit=commit, migrationFiles=rows,
                          forwardMigrations=[row['version'] for row in rows])
        if not rows:
            descriptor['unchangedMigrationsSHA256'] = self.proof.sums[self.seal.UNCHANGED_PROOF]
        recipe = self.seal.encode(descriptor)
        (root / self.seal.RECIPE).parent.mkdir(exist_ok=True, parents=True)
        (root / self.seal.RECIPE).write_bytes(recipe)
        descriptor['evidenceSHA256'] = self.proof.sums
        release = self.seal.encode(descriptor)
        (self.proof.directory / 'release.json').write_bytes(release)
        hashes = {(self.prefix / key).as_posix(): value for key, value in self.proof.sums.items()}
        dual = dict(manifestSHA256=hashlib.sha256(release).hexdigest(), evidenceSHA256=hashes)
        lock = dict(controlPlaneCommit=commit, controlRelease=descriptor, dualFlavorRelease=dual)
        (root / 'standard-source-lock.json').write_bytes(self.seal.encode(lock))
        self.seal.verify_migration_seal(root, recipe, descriptor)
        with self.assertRaisesRegex(ValueError, 'recipe'):
            self.seal.verify_migration_seal(root, recipe + b' ', descriptor)
        # An export under docs/standard can overwrite the just-sealed proof.
        # The rebuilt inventory alone would still verify those replaced bytes.
        target = self.proof.directory / next(iter(self.proof.sums))
        target.write_bytes(b'overwritten by docs export')
        listing = ''.join(f'{self.seal.digest(p)}  {p.relative_to(root).as_posix()}\n'
                          for p in sorted(root.rglob('*')) if p.is_file())
        (root / 'SHA256SUMS').write_text(listing)
        self.helper.base.verified_files(root)
        with self.assertRaisesRegex(ValueError, 'evidence bytes'):
            self.seal.verify_migration_seal(root, recipe, descriptor)

    def test_identical_sql_trees_are_bound(self):
        old = self.commit(self.one)
        new = self.commit(self.one, old)
        self.assertEqual(self.delta(old, new), [])
        key = 'metadata/unchanged-migrations.json'
        raw = (self.proof.directory / key).read_bytes()
        self.assertEqual(self.proof.sums, {key: hashlib.sha256(raw).hexdigest()})
        doc = json.loads(raw)
        tree = self.run_git('rev-parse', old + ':' + self.seal.MIGRATIONS).decode().strip()
        self.assertEqual((doc['parentCommit'], doc['controlPlaneCommit']), (old, new))
        self.assertEqual((doc['parentTree'], doc['controlTree']), (tree, tree))
        self.assertEqual(doc['versions'], [1])
        path = self.seal.MIGRATIONS + '/001_original.sql'
        blob = self.run_git('rev-parse', new + ':' + path).decode().strip()
        self.assertEqual(doc['files'], [{'path': path, 'version': 1, 'blob': blob,
                                        'sha256': hashlib.sha256(self.one['001_original.sql']).hexdigest()}])
        self.assertEqual(self.seal.migration_registry(self.seal.HISTORICAL_058), [58, 900000059])
        with patch.dict(os.environ, self.env, clear=True), self.assertRaises(ValueError):
            self.seal.migration_delta(self.source, self.repo, old, new, self.proof)
        self.assertEqual((self.proof.directory / key).read_bytes(), raw)
        self.check_export(new, [])

    def test_invalid_sql_trees_are_rejected(self):
        for files, mode in [({}, '100644'), ({'001_empty.sql': b''}, '100644'),
                            ({'000_zero.sql': b'x'}, '100644'), ({'README': b'x'}, '100644'),
                            (self.one, '120000'), (self.one, '100755'),
                            ({**self.one, '001_shadow.sql': b'x'}, '100644'),
                            ({name: b'changed' for name in self.seal.HISTORICAL_058}, '100644')]:
            with self.subTest(names=list(files), mode=mode), self.assertRaises(ValueError):
                old = self.commit(files, mode=mode)
                self.delta(old, self.commit(files, old, mode))
            self.assertEqual(self.proof.sums, {})
        missing_join = {k: v for k, v in self.seal.HISTORICAL_058.items() if k.startswith('058_')}
        with self.assertRaises(ValueError):
            self.seal.migration_registry(missing_join)

    def test_empty_diff_cannot_hide_drift(self):
        old = self.commit(self.one)
        changed = self.commit({'001_original.sql': b'SELECT 2;\n'}, old)
        same = self.commit(self.one, old)
        text = self.source.text
        self.source.text = lambda repo, *args: '' if args[0] == 'diff' else text(repo, *args)
        with self.assertRaisesRegex(ValueError, 'trees differ'):
            self.delta(old, changed)
        self.assertEqual(self.proof.sums, {})
        original = self.source.git
        for field in ['blob', 'tree']:
            def corrupted(repo, *args):
                raw = original(repo, *args)
                if field == 'blob' and args[:2] == ('cat-file', 'blob'):
                    return raw + b'changed'
                if field == 'tree' and args[0] == 'ls-tree':
                    return raw.replace(b'001_original.sql', b'001_other.sql')
                return raw
            self.source.git = corrupted
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.delta(old, same)
            self.assertEqual(self.proof.sums, {})

    def test_forward_additions_remain_strict(self):
        old = self.commit(self.one)
        added = {'002_new.sql': b'SELECT 2;\n', '003_later.sql': b'SELECT 3;\n'}
        new = self.commit({**self.one, **added}, old)
        rows = self.delta(old, new)
        self.assertEqual(rows, [{'version': i, 'path': self.seal.MIGRATIONS + '/' + name,
                                 'sha256': hashlib.sha256(body).hexdigest()}
                                for i, (name, body) in enumerate(added.items(), 2)])
        self.assertEqual(self.proof.sums, {'metadata/' + k: hashlib.sha256(v).hexdigest() for k, v in added.items()})
        self.check_export(new, rows)
        for files in [{}, {'001_original.sql': b'changed'}, {**self.one, '002_empty.sql': b''},
                      {**self.one, **added, '002_duplicate.sql': b'x'}, {**self.one, 'bad.txt': b'x'}]:
            with self.subTest(names=list(files)), self.assertRaises(ValueError):
                self.delta(old, self.commit(files, old))


def incremental_fixture(case, tool, previous):
    # Only in-memory values. The real records and native request IDs stay private.
    line = tool.AUTOSCALING_LINE
    case.assertEqual(len(line), 14)
    case.assertEqual(len(tool.AUTOSCALING_BUNDLES), 13)
    bundles = [hashlib.sha256(f'bundle-{i}'.encode()).hexdigest() for i in range(13)]
    deltas = [dict(commit=c, tree=t, parent=p, scope='fixture-' + str(i), bundleSHA256=bundles[i],
                   testedTree=t if i != 3 else 'e' * 40, executedOnTree=i != 3)
              for i, (c, t, p) in enumerate(line[1:])]
    for row, (scope, count, sub, listed, run, names, receipt) in zip(deltas[9:], tool.AUTOSCALING_CHECKS, strict=True):
        row.update(scope=scope, cases=count, subcases=sub, compiledOnly=listed, caseDigest=names,
                   ci=dict(run=run, success=10, sha256=receipt))
    baseline = dict(commit=line[0][0], tree=line[0][1], productTests=198, scope='LOG_CONTENT_ONLY')
    record = dict(baseline=baseline, deltas=deltas, releaseQualified=False)
    case.enterContext(patch.object(tool, 'AUTOSCALING_EVIDENCE', tool.agent_digest(record)))
    case.enterContext(patch.object(tool, 'AUTOSCALING_BUNDLES', bundles))
    commit, tree, parent = line[-1]
    build = dict(previous, sourceIncrements=record, sourceCommit=commit, sourceParent=parent, sourceTree=tree,
                sourceBundleSHA256=bundles[-1], latestMaintenanceBase=tool.AGENT_REFS['autoscaling']['maintenance'],
                tested=[d['scope'] for d in deltas], productionBinaries={})
    build.setdefault('linuxSchedulerELFSHA256', '9' * 64)
    for name, (key, entry, files, dockerfile) in tool.AUTOSCALING_PROGRAMS.items():
        build['productionBinaries'][name] = dict(
            sourceCommit=commit, sourceTree=tree, sourceBundleSHA256=bundles[-1], platform='linux/amd64',
            goModSHA256=tool.AUTOSCALING_MODULE[0], goSumSHA256=tool.AUTOSCALING_MODULE[1],
            package='github.com/neondatabase/autoscaling/' + entry, targetELF='usr/bin/' + name,
            filesSHA256=files, dockerfileSHA256=dockerfile, buildReceiptSHA256='b' * 64,
            readbackReceiptSHA256='c' * 64, elf=dict(bytes=100, sha256=build[key], embedded='d' * 64, metadata='e' * 64))
    return build


class SchedulerForward(unittest.TestCase):
    """Bind one retained Scheduler to its real parent without copying the r20 site."""
    ROLE = 'dsga403-scheduler'
    # Independent historical observations. Never build the expected lock from
    # constants in the tool under test or from the caller's image receipt.
    ORIGINAL = {
        'baseManifest': 'sha256:1ed1b8175e1f585c81b44caaba4862d8e4a64096dff0f6b826fcf5d05c089e8c',
        'baseSourceCommit': '43f9ec1185bc1ff85673082c57ef4ec2ad703aa1',
        'config': 'sha256:44c9246748defca7d550e17fed825ab5446d6ec32933c6b98f84c5cc182dad66',
        'elfSHA256': 'cf0aa5d4c1096b2a61f141f79e1b525e886decb5f82ffd743f1679db0177433f',
        'reference': 'registry.invalid/neon/dsga403-scheduler@sha256:bbc836f24ea25e312d55c3c128972eebae3a3d7be615475cf0e280aa0382fd5d',
        'sourceCommit': '3ba7f6ea7ec6d114330c8804a31cccebac115a9a',
        'sourceParent': 'db7fa6465579e97e989b40081eb70013eeb3bcad',
        'sourceTree': '9eda50ac2bc44023c5fde4ab7516b21283a5d055'
    }
    STALE = {
        'baseManifest': 'sha256:4eddae804dc5227a37d552318f4d9129fcdd6bffedf495dfb390de564c475e91',
        'config': 'sha256:4d25db907ba03a45927d7c63e5c00618103ac51128637eefdd00c21a8238612c',
        'elfSHA256': '6ab4a2899d9ed2dd2593fddf8abce1dd5151031e2858875fd1f7c4a67bbbc6e8',
        'reference': 'registry.invalid/neon/dsga403-scheduler@sha256:3b468e6939442c278de1c946d60e56557877058792ce329ca1765e4c36ea02da',
        'sourceCommit': '1e7c7b06049ad6d7ae05c8e8d956b727676212d6',
        'sourceParent': '38c0139d0f5cc8e1822a81095e6e3de12c4120b8'
    }
    RELEASE = {
        'helmCommit': '40b2ce568e6a8c4ea92aeec53a8bc4c9e2aee26c',
        'helmParent': 'd9366a001d2a47d1ec4a64f0d89786df62f1022c',
        'helmTree': '104e546cafec977772f69e38b73035c2019a9e61',
        'imageProof': 'docs/standard/evidence/scheduler-pod-protection-40b2ce56/scheduler.harbor.json',
        'imageProofSHA256': '0d8fae5b74f1378ee5dcd7c08a9aae5edcdbbc8f4c499fab733c38f0019e394b',
        'scheduler': {
            'baseManifest': 'sha256:bbc836f24ea25e312d55c3c128972eebae3a3d7be615475cf0e280aa0382fd5d',
            'baseSourceCommit': '3ba7f6ea7ec6d114330c8804a31cccebac115a9a',
            'config': 'sha256:dcc08bfb0bec05f9007fc9d5334e32826f900de78858a36cabd4846738341a7b',
            'elfSHA256': '80e20ea5df349ac7a90b5db64f720210686f92d9810bcb18af06f5830939ab50',
            'reference': 'registry.invalid/neon/dsga403-scheduler@sha256:723b5f2c8f22b9bd21d80f60d6e7c439d9d7909fbc7f4348cff6b4753bf7321d',
            'sourceCommit': '33fb101b515387c49ea512c91af8d9231b851081',
            'sourceParent': '084116d6e0c61d75b7a357027dc60ee235fde68d',
            'sourceTree': 'c98095ae174b3a5797b9cf8d28b72b47cf4db37d'
        },
        'packagedHelmBase': '06e79f5a8ab47c6fdece6f7c6ea0b5b69e8f63db',
        'parentArchiveSHA256': '15e5fbfef6bb4d5bf74b582f7866c21bd0a28fad38d043ab7dcc16d3a21da743'
    }

    def setUp(self):
        from copy import deepcopy

        path = pathlib.Path(__file__).resolve().parent / 'package-qualified-site-successor.py'
        spec = importlib.util.spec_from_file_location('tested_scheduler_successor', path)
        self.seal = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.seal)
        self.clone = deepcopy
        self.lock = {
            'helmCommit': '06e79f5a8ab47c6fdece6f7c6ea0b5b69e8f63db',
            'controlPlaneCommit': 'a60f59e68d04bc944ef2a4016d338f74ffe40c66',
            'sharedPlatformRelease': {'images': {'scheduler': deepcopy(self.ORIGINAL)}},
            'dualFlavorRelease': {'assets': {self.ROLE: deepcopy(self.STALE)}},
        }
        self.autoscaler = {
            'images': {'scheduler': self.ORIGINAL['reference']},
            'dsga': {'scheduler': {'podProtectionNamespaces': ['kube-system', 'neon-control-runtime', 'neonvm-system']}},
        }
        self.provenance = {'images': {self.ROLE: deepcopy(self.ORIGINAL)}}
        self.image = {
            'role': 'scheduler', 'status': 'PUBLISHED_AND_INDEPENDENT_BLOB_READBACK',
            'source': '33fb101b515387c49ea512c91af8d9231b851081',
            'tree': 'c98095ae174b3a5797b9cf8d28b72b47cf4db37d',
            'base': 'sha256:bbc836f24ea25e312d55c3c128972eebae3a3d7be615475cf0e280aa0382fd5d',
            'config': 'sha256:dcc08bfb0bec05f9007fc9d5334e32826f900de78858a36cabd4846738341a7b',
            'elfSHA256': 'sha256:80e20ea5df349ac7a90b5db64f720210686f92d9810bcb18af06f5830939ab50',
            'manifest': 'sha256:723b5f2c8f22b9bd21d80f60d6e7c439d9d7909fbc7f4348cff6b4753bf7321d',
            'image': 'harbor.example.invalid:5000/neon/dsga403-scheduler@sha256:723b5f2c8f22b9bd21d80f60d6e7c439d9d7909fbc7f4348cff6b4753bf7321d',
            'clusterWrites': 0, 'verifiedDescriptors': 22, 'verifiedBytes': 614378759,
        }

    def inputs(self):
        return self.lock, self.autoscaler, self.provenance, self.image

    def reject(self, args):
        before = json.dumps(args)
        with self.assertRaises(ValueError):
            self.seal.scheduler_update(*args)
        self.assertEqual(json.dumps(args), before, 'a rejected update modified its inputs')

    def test_exact_binding_preserves_other_releases(self):
        agent = {'sourceCommit': 'b' * 40, 'reference': 'registry.invalid/neon/autoscaler-agent@sha256:' + 'c' * 64}
        self.lock['dualFlavorRelease']['assets']['autoscaler-agent'] = self.clone(agent)
        self.lock['sharedPlatformRelease']['images']['agent'] = self.clone(agent)
        self.autoscaler['images']['agent'] = agent['reference']
        self.autoscaler['dsga']['scheduler']['retainFixture'] = ['unchanged']
        self.provenance['images']['autoscaler-agent'] = self.clone(agent)
        before = json.dumps(self.inputs())
        lock, autoscaler, provenance, _ = self.clone(self.inputs())
        lock['schedulerPodProtectionRelease'] = self.clone(self.RELEASE)
        lock['dualFlavorRelease']['assets'][self.ROLE] = self.clone(self.RELEASE['scheduler'])
        autoscaler['images']['scheduler'] = self.RELEASE['scheduler']['reference']
        autoscaler['dsga']['scheduler']['podProtectionNamespaces'] = ['kube-system', 'neonvm-system']
        provenance['images'][self.ROLE] = self.clone(self.RELEASE['scheduler'])
        actual = self.seal.scheduler_update(*self.inputs())
        self.assertEqual(actual, (lock, autoscaler, provenance))
        self.assertEqual(json.dumps(self.inputs()), before)
        # A retained parent is also used when comparing the prepared and frozen recipes.
        actual[0]['sharedPlatformRelease']['images']['agent']['sourceCommit'] = 'd' * 40
        actual[1]['dsga']['scheduler']['retainFixture'].clear()
        actual[2]['images']['autoscaler-agent'].clear()
        self.assertEqual(json.dumps(self.inputs()), before)

    def test_rejects_parent_and_effective_mapping_drift(self):
        for section, field, replacement in [
            ('lock', 'helmCommit', self.RELEASE['helmCommit']),
            ('lock', 'controlPlaneCommit', 'a' * 40),
            ('shared', 'sourceCommit', 'b' * 40),
            ('shared', 'reference', self.STALE['reference']),
            ('assets', 'sourceCommit', self.ORIGINAL['sourceCommit']),
            ('assets', 'reference', self.ORIGINAL['reference']),
            ('provenance', 'config', self.RELEASE['scheduler']['config']),
            ('provenance', 'reference', self.STALE['reference']),
            ('profile', 'scheduler', self.RELEASE['scheduler']['reference']),
        ]:
            with self.subTest(section=section, field=field):
                args = self.clone(self.inputs())
                lock, autoscaler, provenance, _ = args
                locations = {
                    'lock': lock, 'shared': lock['sharedPlatformRelease']['images']['scheduler'],
                    'assets': lock['dualFlavorRelease']['assets'][self.ROLE],
                    'provenance': provenance['images'][self.ROLE], 'profile': autoscaler['images'],
                }
                locations[section][field] = replacement
                self.reject(args)

    def test_rejects_consistent_but_unapproved_parent(self):
        lock, autoscaler, provenance, image = self.clone(self.inputs())
        changed = 'sha256:' + 'e' * 64
        image['base'] = changed
        ref = 'registry.invalid/neon/dsga403-scheduler@' + changed
        lock['sharedPlatformRelease']['images']['scheduler']['reference'] = ref
        autoscaler['images']['scheduler'] = ref
        provenance['images'][self.ROLE]['reference'] = ref
        self.reject((lock, autoscaler, provenance, image))

    def test_rejects_source_manifest_config_and_binary_drift(self):
        other = 'sha256:' + 'f' * 64
        for changes in [
            {'role': 'agent'}, {'status': 'PUBLISHED_VERIFIED'},
            {'source': self.ORIGINAL['sourceCommit']}, {'tree': self.ORIGINAL['sourceTree']},
            {'base': other}, {'config': other}, {'elfSHA256': other},
            {'manifest': other}, {'image': self.image['image'].replace('dsga403-scheduler', 'autoscaler-agent')},
            {'image': self.image['image'].split('@')[0] + '@' + other},
            {'manifest': other, 'image': self.image['image'].split('@')[0] + '@' + other},
        ]:
            with self.subTest(fields=sorted(changes)):
                args = self.clone(self.inputs())
                args[3].update(changes)
                self.reject(args)

    def test_rejects_partial_or_ill_typed_harbor_verification(self):
        for field, value in [('clusterWrites', 1), ('clusterWrites', False),
                             ('verifiedDescriptors', 21), ('verifiedDescriptors', 22.0),
                             ('verifiedBytes', 614378758), ('verifiedBytes', 614378759.0)]:
            with self.subTest(field=field, value=value):
                args = self.clone(self.inputs())
                args[3][field] = value
                self.reject(args)

    def test_rejects_unexpected_protection_namespaces(self):
        for names in [[], ['kube-system', 'neonvm-system'], ['*'], 'kube-system',
                      ['kube-system', 'neon-control-runtime', 'neonvm-system', 'tenant-late']]:
            with self.subTest(names=names):
                args = self.clone(self.inputs())
                args[1]['dsga']['scheduler']['podProtectionNamespaces'] = names
                self.reject(args)

    def test_rejects_preexisting_release_and_replay(self):
        for existing in [{}, self.RELEASE]:
            with self.subTest(empty=not existing):
                args = self.clone(self.inputs())
                args[0]['schedulerPodProtectionRelease'] = self.clone(existing)
                self.reject(args)
        updated = self.seal.scheduler_update(*self.inputs())
        self.reject((*updated, self.image))

    def publication(self):
        registry = 'harbor.example.invalid:5000'
        manifest = 'sha256:' + '1' * 64
        code = 'd' * 40
        tree = '9ca69368b9d491c29622a33e81aa026c1c1b850c'
        parents = ['e' * 40, 'f' * 40, 'b' * 40]
        image = dict(self.image, source=code, tree=tree, base=self.image['manifest'], manifest=manifest,
                     image=registry + '/neon/' + self.ROLE + '@' + manifest, targetELF='usr/bin/kube-scheduler',
                     config='sha256:' + '3' * 64, elfSHA256='sha256:' + '4' * 64)
        return image, registry, code, tree, parents, self.clone(self.RELEASE)

    def test_scheduler_uses_the_same_incremental_source(self):
        image, registry, _, _, _, original = self.publication()
        commit, tree, parent = self.seal.AUTOSCALING_LINE[-1]
        image.update(source=commit, tree=tree)
        build = incremental_fixture(self, self.seal, dict(linuxAgentELFSHA256='8' * 64,
                                                         linuxSchedulerELFSHA256=image['elfSHA256'][7:]))

        def verify(parents, data=build):
            return self.seal.current_scheduler(image, registry, commit, tree, parents, original, build=data)

        self.assertEqual(verify([parent])['sourceParents'], [parent])
        for parents in ([], [self.seal.AUTOSCALING_LINE[0][0]], [parent, parent]):
            with self.subTest(parents=parents), self.assertRaises(ValueError):
                verify(parents)
        for data in (None, dict(build, sourceIncrements={}), dict(build, sourceParent=commit),
                     dict(build, linuxSchedulerELFSHA256='9' * 64)):
            with self.assertRaises(ValueError):
                verify([parent], data)
        with self.assertRaises(ValueError):
            self.seal.current_scheduler(*self.publication(), build=build)

    def test_current_scheduler_keeps_full_git_and_oci_lineage(self):
        data = self.publication()
        asset = self.seal.current_scheduler(*data)
        self.assertEqual(asset['sourceParents'], data[4])
        self.assertEqual(asset['sourceParent'], data[4][0])
        self.assertEqual(asset['baseManifest'], self.image['manifest'])
        self.assertEqual(asset['baseSourceCommit'], self.image['source'])
        self.assertEqual(asset['sourceCommit'], data[2])
        self.assertEqual(asset['reference'], 'registry.invalid/neon/' + self.ROLE + '@' + data[0]['manifest'])

    def test_carrier_cannot_replace_current_scheduler(self):
        _, registry, code, tree, parents, original = self.publication()
        for commit, target in [(code, tree), (self.image['source'], self.image['tree'])]:
            with self.assertRaises(ValueError):
                self.seal.current_scheduler(dict(self.image, targetELF='usr/bin/kube-scheduler'),
                                            registry, commit, target, parents, original)

    def test_current_scheduler_rejects_other_sources_or_roles(self):
        for key, value in [('source', '8' * 40), ('tree', self.image['tree']), ('role', 'agent'),
                           ('base', self.image['base']), ('targetELF', 'usr/bin/other'),
                           ('manifest', self.image['manifest']), ('image', self.image['image']),
                           ('elfSHA256', 'sha256:' + '0' * 64), ('status', 'BUILT'),
                           ('clusterWrites', False), ('verifiedBytes', 0), ('verifiedDescriptors', 1.5)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                args = self.publication()
                args[0][key] = value
                self.seal.current_scheduler(*args)

    def test_current_scheduler_rejects_unrelated_registry_and_parent(self):
        image, registry, code, tree, parents, original = self.publication()
        for source, ancestry, previous in [
            ('other.example.invalid', parents, original), (registry, parents * 2, original),
            (registry, [], original), (registry, parents, dict(original, packagedHelmBase='7' * 40)),
        ]:
            with self.assertRaises(ValueError):
                self.seal.current_scheduler(image, source, code, tree, ancestry, previous)


class GatewaySiteIdentity(unittest.TestCase):
    def test_gateway_scope_and_revision_history(self):
        module = load('standard-site')
        names = module.gateway_identity('a-b', 'c')
        self.assertEqual(names, module.gateway_identity('a-b', 'c'))
        self.assertNotEqual(names['agentCASecret'], module.gateway_identity('a', 'b-c')['agentCASecret'])
        self.assertNotEqual(names['agentCASecret'], module.gateway_identity('a-b', 'd')['agentCASecret'])
        self.assertNotEqual(names['agentCASecret'], names['rootSecretName'])
        self.assertNotEqual(names['certificateName'], names['rootSecretName'])
        for invalid in ('', None, 'a.b', '1bad', 'a' * 54, 'test/alt'):
            with self.assertRaises(ValueError):
                module.gateway_identity('site', invalid)
        initial = [{'revision': 1, 'status': 'deployed'}]
        trust = [{'revision': 1, 'status': 'superseded'}, {'revision': '2', 'status': 'deployed'}]
        self.assertEqual(module.gateway_history(initial, 'install'), 1)
        self.assertEqual(module.gateway_history(trust, 'trust'), 2)
        for stage, rows in [('trust', initial), ('install', trust), ('trust', trust[::-1]),
                            ('trust', trust + initial), ('install', []),
                            ('install', [dict(initial[0], status='pending-install')]),
                            ('install', [dict(initial[0], revision=True)])]:
            with self.assertRaises(ValueError):
                module.gateway_history(rows, stage)


class GatewayBootstrap(unittest.TestCase):
    def setUp(self):
        self.m = load('standard-site')

    def test_distinct_install_and_upgrade_commands(self):
        def argv(stage):
            return self.m.gateway_command('helm', stage, 'blue', 'chart', 'tenant', 'values')
        self.assertEqual(argv(None), ['helm', 'install', 'blue', 'chart', '-n', 'tenant', '-f', 'values', '--timeout', '8m'])
        self.assertEqual(argv('gateway-trust'), ['helm', 'upgrade', 'blue', 'chart', '--reset-values',
                                                 '-n', 'tenant', '-f', 'values', '--timeout', '8m'])
        with self.assertRaises(ValueError):
            argv('other')

    def test_resume_only_successful_prefix(self):
        order = ['helm-gateway', 'gateway-public-trust', 'helm-gateway-trust', 'gateway-trust-identity']
        steps = {'unrelated': {'status': 'completed'}}
        for index, stage in enumerate(order):
            self.assertEqual(self.m.gateway_progress(steps), index)
            for status in ('submitted', 'failed', 'unknown'):
                with self.assertRaises(ValueError):
                    self.m.gateway_progress(dict(steps, **{stage: {'status': status}}))
            steps[stage] = {'status': 'completed'}
        self.assertEqual(self.m.gateway_progress(steps), 4)
        for missing in order[:-1]:
            with self.assertRaises(ValueError):
                self.m.gateway_progress({k: v for k, v in steps.items() if k != missing})

    def test_first_revision_values_are_immutable(self):
        expected = {'scope': 'new', 'enabled': True}
        frozen = {'enabled': True, 'scope': 'new'}
        self.assertEqual(len(self.m.gateway_revision_values(expected, frozen, expected)), 64)
        for changed in (dict(frozen, scope='foreign'), dict(frozen, enabled=1)):
            with self.assertRaises(ValueError):
                self.m.gateway_revision_values(expected, changed, expected)
            with self.assertRaises(ValueError):
                self.m.gateway_revision_values(expected, frozen, changed)

    def test_approved_release_artifact(self):
        from copy import deepcopy
        m = self.m
        role = 'neon-compute-management-gateway'
        suffix = '/neon/' + role + '@sha256:' + 'a' * 64
        asset = dict(reference='registry.invalid' + suffix, config='sha256:' + 'b' * 64,
                     sourceCommit='a' * 40, sourceTree='b' * 40, baseManifest='sha256:' + 'c' * 64,
                     elfSHA256='d' * 64)
        material = dict(asset=asset, listeners=[8443, 8444], clientCASecret='public',
                        chart='charts/compute-management-gateway')
        lock = dict(managementGateway=material, controlRelease=dict(managementGateway=deepcopy(material)),
                    dualFlavorRelease=dict(assets={role: deepcopy(asset)}))
        image = 'registry.test:5000' + suffix
        self.assertEqual(m.gateway_artifact(lock, 'registry.test:5000', image, 'public'), asset['elfSHA256'])
        for name in (image + ':tag', image.replace('a' * 64, 'b' * 64), 'registry.invalid' + suffix):
            with self.assertRaises(ValueError):
                m.gateway_artifact(lock, 'registry.test:5000', name, 'public')
        for obj in (material['asset'], lock['controlRelease']['managementGateway']['asset'],
                    lock['dualFlavorRelease']['assets'][role]):
            with patch.dict(obj, elfSHA256='e' * 64), self.assertRaises(ValueError):
                m.gateway_artifact(lock, 'registry.test:5000', image, 'public')

    def test_routes_and_compute_sni_scope(self):
        for ns, name in [('east-1', 'gateway-a'), ('west-2', 'blue')]:
            host = name + '.' + ns + '.svc'
            control = dict(computeControlHost=host, computeGatewayURL='https://' + host + ':8443')
            agent = dict(gatewayURL='https://' + host + ':8444')
            self.assertEqual(self.m.gateway_routes(ns, name, control, agent), host)
            for value in (agent['gatewayURL'] + '/', control['computeGatewayURL'], 'https://other.' + ns + '.svc:8444'):
                with self.assertRaises(ValueError):
                    self.m.gateway_routes(ns, name, control, dict(gatewayURL=value))
            with self.assertRaises(ValueError):
                self.m.gateway_routes(ns, name, dict(control, computeControlHost='other'), agent)
            usage = 'X509v3 Extended Key Usage:\n    TLS Web Server Authentication\n'
            san = 'X509v3 Subject Alternative Name:\n    DNS:'
            wildcard = '*.' + ns + '.svc'
            self.m.gateway_certificate_scope(ns, san + wildcard, usage)
            for alternative in (host, '*.other.svc', wildcard + ', DNS:*.other.svc'):
                with self.assertRaises(ValueError):
                    self.m.gateway_certificate_scope(ns, san + alternative, usage)
            with self.assertRaises(ValueError):
                self.m.gateway_certificate_scope(ns, san + wildcard, 'usage\nTLS Web Client Authentication')

    def test_public_ca_only_difference(self):
        from copy import deepcopy
        original = {'image': {'reference': 'fixture'}, 'dsga': {'pki': {'agentCABundle': ''}}}
        frozen = deepcopy(original)
        ca = '-----BEGIN CERTIFICATE-----\npublic-test\n-----END CERTIFICATE-----\n'
        frozen['dsga']['pki']['agentCABundle'] = ca
        expected = hashlib.sha256(ca.encode()).hexdigest()
        self.assertEqual(self.m.gateway_frozen_values(original, frozen, expected), frozen)
        self.assertEqual(original['dsga']['pki']['agentCABundle'], '')
        with self.assertRaises(ValueError):
            self.m.gateway_frozen_values(original, frozen, 'f' * 64)
        with patch.dict(frozen['image'], reference='replacement'), self.assertRaises(ValueError):
            self.m.gateway_frozen_values(original, frozen, expected)

    def test_exact_gateway_ownership_selection_and_tls(self):
        release, ns, binary = 'blue', 'tenant', 'a' * 64
        labels = {'app.kubernetes.io/component': 'compute-management-gateway', 'app.kubernetes.io/instance': release}
        def obj(kind, spec):
            metadata = dict(name=release, namespace=ns, uid=kind + '-id',
                            labels={'app.kubernetes.io/managed-by': 'Helm'},
                            annotations={'meta.helm.sh/release-name': release, 'meta.helm.sh/release-namespace': ns})
            return dict(kind=kind, metadata=metadata, spec=spec)
        ports = [dict(name=k, targetPort=k, port=v) for k, v in [('management-tls', 8443), ('dsga-tls', 8444)]]
        service = obj('Service', dict(type='ClusterIP', clusterIP='fixture', selector=labels.copy(), ports=ports))
        dsga = dict(agentNamespace='agents', agentServiceAccount='runner', tlsSecret='leaf')
        values = dict(dsga=dsga, image=dict(reference='image'), runtime=dict(binarySha256=binary))
        env = dict(NEON_KUBE_NAMESPACE=ns, NEON_COMPUTE_GATEWAY_SERVICE=release, NEON_DSGA_AGENT_NAMESPACE='agents',
                   NEON_DSGA_AGENT_SERVICE_ACCOUNT='runner', NEON_DSGA_GATEWAY_BIND=':8444',
                   NEON_DSGA_GATEWAY_CERT_FILE='/etc/neon-dsga/gateway/tls.crt',
                   NEON_DSGA_GATEWAY_KEY_FILE='/etc/neon-dsga/gateway/tls.key')
        tls = dict(name='dsga-dedicated-tls', readOnly=True, mountPath='/etc/neon-dsga/gateway')
        container = dict(name='gateway', image='image', command=['/opt/neon-control/compute-gateway'],
                         env=[dict(name=k, value=v) for k,v in env.items()], volumeMounts=[tls])
        secret = dict(secretName='leaf', items=[dict(key=k, path=k) for k in ('tls.crt', 'tls.key')])
        pod = dict(serviceAccountName=release, containers=[container], volumes=[dict(name=tls['name'], secret=secret)])
        template = dict(metadata=dict(labels=labels.copy(), annotations={'neon-control/binary-sha256': binary}), spec=pod)
        deploy = obj('Deployment', dict(selector=dict(matchLabels=labels.copy()), template=template))
        def observe():
            return self.m.gateway_observation(service, deploy, ns, release, values)
        initial = observe()
        with patch.dict(service['metadata'], uid='replacement'):
            self.assertNotEqual(initial, observe())
        for target, mutation in [
                (service['metadata'], dict(deletionTimestamp='now')),
                (deploy['metadata']['annotations'], {'meta.helm.sh/release-name': 'old'}),
                (deploy['metadata']['labels'], {'app.kubernetes.io/managed-by': 'foreign'}),
                (service['spec'], dict(selector={'app.kubernetes.io/name': 'old'})),
                (deploy['spec']['selector'], dict(matchExpressions=[])),
                (ports[1], dict(targetPort='management-tls')),
                (container, dict(image='other')), (container, dict(args=['extra'])),
                (container['env'][0], dict(value='other')), (pod, dict(serviceAccountName='old')),
                (tls, dict(readOnly=False)), (secret, dict(secretName='other'))]:
            with self.subTest(change=mutation), patch.dict(target, mutation), self.assertRaises(ValueError):
                observe()


class GatewayUpgradeSource(unittest.TestCase):
    def setUp(self):
        chart = pathlib.Path(__file__).resolve().parents[1] / 'charts/compute-management-gateway'
        self.template = (chart / 'templates/gateway.yaml').read_text()

    def test_live_selector_not_a_values_override(self):
        raw = self.template
        self.assertEqual(raw.count('lookup "apps/v1" "Deployment" .Release.Namespace $name'), 1)
        self.assertEqual(raw.count('lookup "v1" "Service" .Release.Namespace $name'), 1)
        self.assertEqual(raw.count('matchLabels: {{ $deploymentSelector | toJson }}'), 1)
        self.assertEqual(raw.count('labels: {{ $podLabels | toJson }}'), 1)
        self.assertEqual(raw.count('selector: {{ $selector | toJson }}'), 1)
        guard = raw[:raw.index('apiVersion: v1')]
        self.assertNotIn('.Values', guard.replace('.Values.replicaCount', ''))
        self.assertIn('deepEqual $current.spec.selector (dict "matchLabels" $original)', guard)
        self.assertNotIn('deepEqual $service.spec.selector $original', guard)
        self.assertIn('if not (deepEqual $service.spec.selector $selector)', guard)
        self.assertIn('merge (dict) $original $selector', guard)
        self.assertIn('maxSurge: 1, maxUnavailable: 0', raw)

    def test_role_names_and_transition_checks_are_bound(self):
        raw = self.template
        self.assertIn('$rolePrefix = printf "%s-%s" $name .Release.Namespace', raw)
        for suffix in ('tokenreview', 'agent-observer'):
            self.assertEqual(raw.count('printf "%s-' + suffix + '" $rolePrefix | quote'), 3)
        # Both immutable selector forms must reach the same pre-rollout checks.
        guard = raw[:raw.index('apiVersion: v1')]
        branches, shared = guard.split('{{- range $key, $value := $podLabels -}}')
        self.assertIn('$podLabels := $selector', branches)
        self.assertIn('$podLabels = merge (dict) $original $selector', branches)
        self.assertIn('else if or (not (deepEqual $current.spec.selector (dict "matchLabels" $selector)))', branches)
        self.assertTrue(branches.endswith('{{- end -}}\n'))
        self.assertIn('index $current.spec.template.metadata.labels $key', shared)
        self.assertIn('$current.spec.paused', shared)
        for term in ('lt $desired 1', 'lt (int64 .Values.replicaCount) 1', 'lt $generation 1',
                     'ne (int64 $status.observedGeneration) $generation'):
            self.assertIn(term, shared)
        for field in ('replicas', 'readyReplicas', 'updatedReplicas', 'availableReplicas'):
            self.assertIn('ne (int64 $status.' + field + ') $desired', shared)
        for field in ('unavailableReplicas', 'terminatingReplicas'):
            self.assertIn('gt (int64 $status.' + field + ') 0', shared)


class GatewayUpgradeRender(unittest.TestCase):
    """Run only on an approved Helm test worker. The product chart has no fixture switch."""
    release = 'gateway-east'
    namespace = 'area-blue'
    original = {'app.kubernetes.io/name': release}
    target = {'app.kubernetes.io/component': 'compute-management-gateway', 'app.kubernetes.io/instance': release}
    combined = dict(original, **target)

    def before(self, *, modern=False):
        def metadata(kind):
            return dict(uid='fixture-' + kind, name=self.release, namespace=self.namespace, generation=8,
                        annotations={'meta.helm.sh/release-name': self.release,
                                     'meta.helm.sh/release-namespace': self.namespace},
                        labels={'app.kubernetes.io/managed-by': 'Helm'})
        dep = dict(metadata=metadata('deployment'),
                   spec=dict(selector=dict(matchLabels=dict(self.target if modern else self.original)), replicas=2,
                             template=dict(metadata=dict(labels=dict(self.target if modern else self.combined)))),
                   status=dict(observedGeneration=8, replicas=2, readyReplicas=2, updatedReplicas=2, availableReplicas=2))
        service = dict(metadata=metadata('service'), spec=dict(selector=dict(self.target)))
        return dep, service

    def render(self, objects=None, error=None):
        # Restrict the substitution to the two API reads in an isolated copy.
        import yaml
        src = pathlib.Path(__file__).resolve().parents[1] / 'charts/compute-management-gateway'
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            chart = root / 'gateway'
            shutil.copytree(src, chart)
            file = chart / 'templates/gateway.yaml'
            if objects is not None:
                code = file.read_text()
                for match, obj in zip(('lookup "apps/v1" "Deployment" .Release.Namespace $name',
                                       'lookup "v1" "Service" .Release.Namespace $name'), objects):
                    self.assertEqual(code.count(match), 1)
                    text = json.dumps(obj, sort_keys=True, separators=(',', ':'))
                    self.assertNotIn(chr(96), text)
                    code = code.replace(match, 'fromJson ' + chr(96) + text + chr(96))
                file.write_text(code)
            values = root / 'render.json'
            values.write_text(json.dumps(dict(dsga=dict(enabled=True, agentNamespace='system-agents',
                                                        tlsSecret='dedicated-leaf'))))
            args = [os.environ.get('HELM_BIN', 'helm'), 'template', self.release, str(chart), '-n', self.namespace,
                    '-f', str(chart / 'ci/render-values.yaml'), '-f', str(values)]
            if objects is not None:
                args.append('--is-upgrade')
            result = subprocess.run(args, capture_output=True, text=True, timeout=20)
            if error:
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
                return
            self.assertEqual(result.returncode, 0, result.stderr)
            return [d for d in yaml.safe_load_all(result.stdout) if d]

    def check_objects(self, docs, legacy):
        def pick(kind, namespace=None):
            selected = [d for d in docs if d['kind'] == kind and d['metadata'].get('namespace') == namespace]
            self.assertEqual(len(selected), 1)
            return selected[0]
        dep = pick('Deployment')
        self.assertEqual(dep['spec']['selector'], {'matchLabels': self.original if legacy else self.target})
        self.assertEqual(dep['spec']['template']['metadata']['labels'], self.combined if legacy else self.target)
        self.assertEqual(pick('Service')['spec']['selector'], self.target)
        self.assertEqual(pick('Service')['metadata']['name'], self.release)
        scope = hashlib.sha256((self.namespace + '/' + self.release).encode()).hexdigest()[:32]
        prefix = self.release + '-' + self.namespace if legacy else 'gw-' + scope
        for kind, namespace, suffix in [('ClusterRole', None, 'tokenreview'), ('Role', 'system-agents', 'agent-observer')]:
            expected = prefix + '-' + suffix
            role = pick(kind, namespace)
            binding = pick(kind + 'Binding', namespace)
            self.assertEqual(role['metadata']['name'], expected)
            self.assertEqual(binding['metadata']['name'], expected)
            self.assertEqual(binding['roleRef']['name'], expected)
            self.assertEqual(binding['subjects'], [dict(kind='ServiceAccount', name=self.release, namespace=self.namespace)])

    def test_fresh_and_modern_upgrade_keep_scoped_roles(self):
        self.check_objects(self.render(), False)
        self.check_objects(self.render(self.before(modern=True)), False)

    def test_transition_and_later_upgrade_keep_immutable_selector(self):
        dep, service = self.before()
        self.check_objects(self.render((dep, service)), True)
        service['spec']['selector'] = dict(self.original)
        self.render((dep, service), 'Gateway upgrade requires the qualified Service selector')

    def test_missing_labels_or_incomplete_rollout_stop(self):
        for modern in (False, True):
            for label in (self.target if modern else self.combined):
                for replacement in (None, 'foreign'):
                    dep, service = self.before(modern=modern)
                    labels = dep['spec']['template']['metadata']['labels']
                    if replacement is None:
                        del labels[label]
                    else:
                        labels[label] = replacement
                    self.render((dep, service), 'Gateway transition must first roll out')
            for section, key, value in (
                    ('spec', 'paused', True), ('spec', 'replicas', 0), ('metadata', 'generation', 0),
                    ('status', 'observedGeneration', 7), ('status', 'updatedReplicas', 1),
                    ('status', 'readyReplicas', 1), ('status', 'availableReplicas', 1), ('status', 'replicas', 3),
                    ('status', 'unavailableReplicas', 1), ('status', 'terminatingReplicas', 1)):
                dep, service = self.before(modern=modern)
                dep[section][key] = value
                self.render((dep, service), 'Gateway transition must be fully observed')

    def test_foreign_ownership_or_unknown_selector_stop(self):
        dep, service = self.before()
        self.render(({}, service), 'Gateway upgrade requires both original objects')
        self.render((dep, {}), 'Gateway upgrade requires both original objects')
        for obj in (dep, service):
            with patch.dict(obj['metadata']['annotations'], {'meta.helm.sh/release-namespace': 'other'}):
                self.render((dep, service), 'Gateway upgrade cannot adopt')
        with patch.dict(dep['spec']['selector'], matchExpressions=[]):
            self.render((dep, service), 'Gateway selector change requires')
        with patch.dict(service['spec']['selector'], extra='unbound'):
            self.render((dep, service), 'Gateway upgrade requires the qualified Service selector')


class GatewayForward(unittest.TestCase):
    """只在内存检查发行条件，所有示例值都只用于测试，不产生现场回执。"""
    ROLE = 'neon-compute-management-gateway'
    ELF = 'opt/neon-control/compute-gateway'
    REGISTRY = 'gateway-fixture.invalid'

    def setUp(self):
        from copy import deepcopy
        self.clone = deepcopy
        path = pathlib.Path(__file__).resolve().parent / 'package-qualified-site-successor.py'
        spec = importlib.util.spec_from_file_location('tested_gateway_successor', path)
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)
        self.old = '1' * 40
        self.prior = '2' * 40
        self.head = '3' * 40
        self.source = '4' * 40
        self.tree = '5' * 40
        self.receipt = '6' * 64
        self.parent = 'sha256:' + '7' * 64
        self.image = self.REGISTRY + '/neon/' + self.ROLE + '@sha256:' + '8' * 64
        self.asset = dict(reference='registry.invalid/neon/' + self.ROLE + '@' + self.parent,
                          sourceCommit=self.old, sourceTree=self.source, baseManifest='sha256:' + '9' * 64,
                          config='sha256:' + 'a' * 64, elfSHA256='b' * 64, chartVersion='0.1.32')
        material = dict(asset=self.asset, listeners=[8443, 8444], chart='charts/compute-management-gateway',
                        clientCASecret='fixture-ca')
        self.lock = dict(managementGateway=material, controlPlaneCommit=self.prior,
                         controlRelease=dict(managementGateway=deepcopy(material)),
                         dualFlavorRelease=dict(assets={self.ROLE: deepcopy(self.asset)},
                                                evidenceSHA256={'previous/gateway-harbor.json': self.receipt}))
        self.provenance = {'images': {self.ROLE: deepcopy(self.asset)}}
        self.autoscaler = dict(dsga=dict(agent=dict(managementCASecret='fixture-ca')))
        self.gateway = dict(image=dict(reference=self.asset['reference']),
                            dsga=dict(enabled=True, pki=dict(enabled=True, agentCASecret='fixture-ca')))
        self.pub = dict(status='PUBLISHED_VERIFIED', build_receipt_sha256='c' * 64, verified_descriptors=9,
                        image=self.image, source_commit=self.head, source_tree=self.tree, source_parents=[self.prior],
                        base_manifest=self.parent, original_elf={self.ELF: 'b' * 64}, config='sha256:' + 'd' * 64,
                        elf={self.ELF: 'e' * 64})
        self.site = {'schema': 'neon-management-gateway-rollout/v1', 'status': 'verified',
                     'release': self.ROLE, 'namespace': 'tenant-site-a', 'chartName': 'compute-management-gateway',
                     'image': self.image, 'runtimeImageID': self.image, 'chartVersion': '0.1.32',
                     'from': 8, 'to': 9, 'harborReceiptSHA256': self.receipt, 'chartSHA256': '1' * 64,
                     'targetManifestSHA256': '2' * 64, 'clusterUID': 'fixture', 'deploymentUID': 'fixture',
                     'podUID': 'fixture'}
        self.diff = ''
        self.reverse = False

    def text(self, repo, *args):
        self.assertEqual(repo, 'control')
        if args == ('rev-parse', 'HEAD'):
            return self.head
        if args[0] == 'rev-parse':
            return {self.old: self.source, self.head: self.tree, 'a' * 40: 'b' * 40}[args[1][:40]]
        if args[0] == 'show':
            return self.prior if args[-1] == self.head else 'a' * 40
        if args[0] == 'merge-base':
            return 'a' * 40 if self.reverse and args[1:] == (self.head, self.old) else args[-1]
        if args[0] == 'diff':
            return self.diff
        self.fail(args)

    def check_asset(self, namespace='tenant-site-a', cluster_uid='fixture', release=None):
        return self.tool.gateway_asset(self, 'control', self.lock, self.gateway, self.autoscaler, self.provenance,
                                       self.pub, self.site, self.receipt, self.REGISTRY, '0.1.32',
                                       namespace, cluster_uid, self.ROLE if release is None else release)

    def test_release_identity_is_independent_of_image_role(self):
        with patch.dict(self.site, release='gateway-secondary'):
            self.assertEqual(self.check_asset(release='gateway-secondary')['sourceCommit'], self.head)
            with self.assertRaisesRegex(ValueError, 'rollout'):
                self.check_asset()
        for name in ('', 'gw/path', 'gw-', 'a' * 54, '1gw', 'gw.x'):
            with self.subTest(name=name), patch.dict(self.site, release=name):
                with self.assertRaisesRegex(ValueError, 'rollout'):
                    self.check_asset(release=name)

    def test_rollout_identity_comes_from_the_selected_site(self):
        for namespace, uid in [('blue', 'first-cluster'), ('green-2', 'second-cluster'), ('a' * 63, 'third')]:
            with self.subTest(namespace=namespace), patch.dict(self.site, namespace=namespace, clusterUID=uid):
                self.assertEqual(self.check_asset(namespace, uid)['sourceCommit'], self.head)
                with self.assertRaisesRegex(ValueError, 'rollout'):
                    self.check_asset('another-site', uid)
                with self.assertRaisesRegex(ValueError, 'rollout'):
                    self.check_asset(namespace, 'another-cluster')

    def test_invalid_rollout_scope_is_rejected_even_when_both_inputs_match(self):
        for namespace in ['', '-lab', 'lab-', 'namespace.dev', 'a' * 64, 'UPPER', '*', None]:
            with self.subTest(namespace=namespace), patch.dict(self.site, namespace=namespace), self.assertRaises(ValueError):
                self.check_asset(namespace)
        for uid in ['', ' ', ' trailing', False, None]:
            with self.subTest(uid=uid), patch.dict(self.site, clusterUID=uid), self.assertRaises(ValueError):
                self.check_asset(cluster_uid=uid)

    def test_gateway_field_receipt_must_be_independently_pinned(self):
        import types
        helper = self.tool.load_packaging()
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            data = json.dumps(self.site).encode()
            (root / 'gateway-field.json').write_bytes(data)
            (root / 'gateway-harbor.json').write_text(json.dumps({self.ROLE: self.pub}), encoding='utf-8')
            for idx, expected in enumerate([None, '0' * 64, hashlib.sha256(data + b' ').hexdigest()]):
                settings = types.SimpleNamespace(gateway_field_sha256=expected)
                proof = helper.Evidence(root / ('copy-' + str(idx)))
                with self.subTest(idx=idx), self.assertRaisesRegex(ValueError, 'digest'):
                    self.tool.qualified_gateway(self, 'control', self.lock, self.gateway, self.autoscaler,
                                                self.provenance, proof, root, self.REGISTRY, selection=settings)
                self.assertNotIn(self.tool.GATEWAY_FIELD, proof.sums)

    def test_new_gateway_requires_git_and_oci_parent(self):
        self.assertEqual(self.check_asset()['sourceCommit'], self.head)
        self.reverse = True
        with self.assertRaisesRegex(ValueError, 'ancestry'):
            self.check_asset()
        self.reverse = False
        for key, value in (('base_manifest', self.asset['baseManifest']), ('original_elf', {self.ELF: '9' * 64}),
                           ('source_parents', [self.old]), ('source_tree', self.source)):
            with self.subTest(key=key), patch.dict(self.pub, {key: value}), self.assertRaises(ValueError):
                self.check_asset()

    def test_older_matching_publication_and_site_rejected(self):
        # 同时替换站点和发布证明仍不得把旧祖先当成新网关。
        image = self.REGISTRY + '/neon/' + self.ROLE + '@' + self.asset['baseManifest']
        self.pub.update(image=image, source_commit='a' * 40, source_tree='b' * 40, source_parents=['a' * 40])
        self.site.update(image=image, runtimeImageID=image)
        with self.assertRaises(ValueError):
            self.check_asset()

    def test_site_publication_and_asset_must_match(self):
        for key, value in (('status', 'pending'), ('release', 'other'), ('namespace', 'other'),
                           ('runtimeImageID', self.asset['reference']), ('harborReceiptSHA256', 'f' * 64),
                           ('chartVersion', '0.1.31'), ('to', True)):
            with self.subTest(key=key), patch.dict(self.site, {key: value}), self.assertRaises(ValueError):
                self.check_asset()
        for key, value in (('verified_descriptors', True), ('elf', {'wrong': 'c' * 64}),
                           ('status', 'staged'), ('config', 'sha256:bad')):
            with self.subTest(key=key), patch.dict(self.pub, {key: value}), self.assertRaises(ValueError):
                self.check_asset()
        self.provenance['images'][self.ROLE]['sourceCommit'] = self.head
        with self.assertRaisesRegex(ValueError, 'parent'):
            self.check_asset()

    def test_retained_gateway_needs_original_asset_and_unchanged_inputs(self):
        image = self.REGISTRY + '/neon/' + self.ROLE + '@' + self.parent
        self.pub.update(image=image, source_commit=self.old, source_tree=self.source, source_parents=['a' * 40],
                        base_manifest=self.asset['baseManifest'], config=self.asset['config'],
                        elf={self.ELF: self.asset['elfSHA256']})
        self.site.update(image=image, runtimeImageID=image)
        self.assertEqual(self.check_asset(), self.asset)
        with patch.dict(self.pub, config='sha256:' + 'f' * 64), self.assertRaisesRegex(ValueError, 'retained'):
            self.check_asset()
        self.diff = 'api/internal/control/dsga_proxy.go'
        with self.assertRaisesRegex(ValueError, 'inputs changed'):
            self.check_asset()


class AgentForward(unittest.TestCase):
    """合成数据只在内存中使用。各反例分别覆盖原生验收、实际提交及镜像来源。"""
    def setUp(self):
        from copy import deepcopy
        self.clone = deepcopy
        path = pathlib.Path(__file__).resolve().parent / 'package-qualified-site-successor.py'
        spec = importlib.util.spec_from_file_location('tested_agent_successor', path)
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)
        self.registry = 'agent-fixture.invalid'
        self.commit = '1' * 40
        ref = self.tool.AGENT_REFS['autoscaling']
        self.identity = self.commit, ref['tree'], self.clone(ref['orderedParents'])
        self.harbor = '2' * 64
        self.build = dict(status='LINUX_INCREMENTAL_TESTS_AND_HARBOR_AGENT_VERIFIED',
                          sourceCommit=self.commit, sourceTree=ref['tree'], sourceParent=ref['orderedParents'][0],
                          latestMaintenanceBase=ref['maintenance'], sourceBundleSHA256='3' * 64,
                          linuxAgentELFSHA256='4' * 64, harborImageSHA256='5' * 64, harborReceiptSHA256=self.harbor,
                          tested=['fixture-only'], deployedOn228=False)
        self.image = dict(status='PUBLISHED_AND_INDEPENDENT_BLOB_READBACK', source=self.commit, tree=ref['tree'],
                          role='agent', targetELF='usr/bin/autoscaler-agent', base=self.tool.AGENT_CHAIN[-1]['manifest'],
                          image=self.registry + '/neon/autoscaler-agent@sha256:' + '5' * 64, clusterWrites=0,
                          config='sha256:' + '6' * 64, manifest='sha256:' + '5' * 64, elfSHA256='sha256:' + '4' * 64,
                          verifiedDescriptors=12, verifiedBytes=9000)

    def publication(self):
        return self.tool.agent_current(self.identity, self.build, self.image, self.harbor, self.registry)

    def test_incremental_source_and_bundle(self):
        commit, tree, parent = self.tool.AUTOSCALING_LINE[-1]
        identity = (commit, tree, [parent])
        updated = incremental_fixture(self, self.tool, self.build)
        image = dict(self.image, source=commit, tree=tree)

        def verify(data, source=identity):
            return self.tool.agent_current(source, data, image, self.harbor, self.registry)

        self.assertEqual(verify(updated)['sourceCommit'], commit)
        for field, replacement in [('sourceBundleSHA256', '2' * 64), ('sourceIncrements', None),
                                   ('sourceParent', self.commit), ('tested', ['198']),
                                   ('linuxSchedulerELFSHA256', self.build['linuxAgentELFSHA256'])]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                verify(dict(updated, **{field: replacement}))
        with self.assertRaises(ValueError):
            verify(updated, (commit, tree, [parent, self.commit]))
        # A receipt for the first four increments is incomplete. The fourth
        # increment reused its kernel checks and the final one ran on its own tree.
        original = updated['sourceIncrements']
        self.assertEqual([d['executedOnTree'] for d in original['deltas']],
                         [True] * 3 + [False] + [True] * 9)
        with self.assertRaises(ValueError):
            verify(dict(updated, sourceIncrements=dict(original, deltas=original['deltas'][:4])))
        with self.assertRaises(ValueError):
            verify(dict(updated, sourceIncrements=dict(original, deltas=original['deltas'][:-1])))
        for i, row in enumerate(original['deltas']):
            stale = self.clone(original)
            stale['deltas'][i]['executedOnTree'] = not row['executedOnTree']
            with self.subTest(index=i), self.assertRaises(ValueError):
                verify(dict(updated, sourceIncrements=stale))
            # Exercise the independent tree check even with a matching fixture digest.
            with patch.object(self.tool, 'AUTOSCALING_EVIDENCE', self.tool.agent_digest(stale)):
                with self.subTest(tree=i), self.assertRaises(ValueError):
                    verify(dict(updated, sourceIncrements=stale))
        for commit0, tree0, parent0 in self.tool.AUTOSCALING_LINE[1:-1]:
            with self.subTest(previous=commit0), self.assertRaises(ValueError):
                self.tool.verify_agent_increment((commit0, tree0, [parent0]), updated)
        with self.assertRaises(ValueError):
            self.tool.verify_agent_increment(self.identity, updated)
        with self.assertRaises(ValueError):
            self.tool.verify_agent_increment(self.identity, dict(self.build, sourceBundleSHA256=updated['sourceBundleSHA256']))
        with self.assertRaises(ValueError):
            self.tool.verify_agent_increment((commit, *self.identity[1:]), self.build)

    def fleet_build(self):
        commit, tree, parent = self.tool.AUTOSCALING_LINE[-1]
        return (commit, tree, [parent]), incremental_fixture(self, self.tool, self.build)

    def test_fleet_requires_ordered_bundles_and_tested_trees(self):
        identity, build = self.fleet_build()
        self.tool.verify_agent_increment(identity, build)
        for i in range(9, 13):
            for field in ('bundleSHA256', 'parent', 'testedTree'):
                altered = self.clone(build)
                records = altered['sourceIncrements']
                deltas = records['deltas']
                deltas[i][field] = deltas[i-1][field]
                with self.subTest(index=i, field=field), patch.object(
                        self.tool, 'AUTOSCALING_EVIDENCE', self.tool.agent_digest(records)), self.assertRaises(ValueError):
                    self.tool.verify_agent_increment(identity, altered)

    def test_fleet_preserves_list_only_and_ci_scope(self):
        identity, build = self.fleet_build()
        rows = build['sourceIncrements']['deltas']
        self.assertEqual([(d['cases'], d['subcases'], d['compiledOnly']) for d in rows[9:]],
                         [(7, 0, None), (2, 0, None), (5, 0, None), (45, 42, 16)])
        for i, change in [(9, {'compiledOnly': 0}), (10, {'subcases': False}), (11, {'ci': rows[10]['ci']}),
                          (12, {'ci': dict(rows[12]['ci'], success=9)}), (12, {'caseDigest': rows[9]['caseDigest']}),
                          (12, {'cases': 61, 'compiledOnly': 0}), (12, {'subcases': 41}), (12, {'compiledOnly': None})]:
            altered = self.clone(build)
            records = altered['sourceIncrements']
            records['deltas'][i].update(change)
            with self.subTest(index=i, change=change), patch.object(
                    self.tool, 'AUTOSCALING_EVIDENCE', self.tool.agent_digest(records)), self.assertRaises(ValueError):
                self.tool.verify_agent_increment(identity, altered)

    def test_fleet_refuses_nonproduction_binaries_even_when_both_hashes_match(self):
        identity, build = self.fleet_build()
        for name, (field, *_) in self.tool.AUTOSCALING_PROGRAMS.items():
            for digest in self.tool.AUTOSCALING_EXCLUDED_ELFS:
                altered = self.clone(build)
                altered[field] = altered['productionBinaries'][name]['elf']['sha256'] = digest
                with self.subTest(name=name, digest=digest), self.assertRaises(ValueError):
                    self.tool.verify_agent_increment(identity, altered)

    def test_fleet_binary_source_and_role(self):
        identity, build = self.fleet_build()
        for name, original in build['productionBinaries'].items():
            for field, value in [('platform', 'linux/arm64'), ('sourceCommit', identity[2][0]), ('sourceTree', 'f' * 40),
                                 ('sourceBundleSHA256', '1' * 64), ('filesSHA256', '2' * 64), ('goModSHA256', '3' * 64),
                                 ('goSumSHA256', '4' * 64), ('dockerfileSHA256', '5' * 64), ('targetELF', 'agent.test'),
                                 ('package', original['package'] + '.test'), ('elf', dict(original['elf'], bytes=True)),
                                 ('elf', dict(original['elf'], sha256='1' * 64)), ('elf', dict(original['elf'], metadata=''))]:
                altered = self.clone(build)
                altered['productionBinaries'][name][field] = value
                with self.subTest(name=name, field=field), self.assertRaises(ValueError):
                    self.tool.verify_agent_increment(identity, altered)

    def test_fleet_requires_two_programs_and_independent_readbacks(self):
        identity, build = self.fleet_build()
        both = build['productionBinaries']
        for rows in (None, {}, {'autoscaler-agent': both['autoscaler-agent']}, dict(both, runner={}),
                     {k: both['kube-scheduler'] for k in both}):
            with self.assertRaises(ValueError):
                self.tool.verify_agent_increment(identity, dict(build, productionBinaries=rows))
        for field, val in [('buildReceiptSHA256', ''), ('readbackReceiptSHA256', None),
                           ('readbackReceiptSHA256', both['kube-scheduler']['buildReceiptSHA256'])]:
            altered = self.clone(build)
            altered['productionBinaries']['autoscaler-agent'][field] = val
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.tool.verify_agent_increment(identity, altered)
        with self.assertRaises(ValueError):
            self.tool.verify_agent_increment(self.identity, dict(self.build, productionBinaries=both))

    def test_oci_base_is_not_git_parent(self):
        asset = self.publication()
        self.assertEqual(asset['sourceParents'], self.identity[2])
        self.assertEqual(asset['sourceParent'], self.identity[2][0])
        self.assertEqual(asset['baseSourceCommit'], self.tool.AGENT_CHAIN[-1]['commit'])
        self.assertNotEqual(asset['sourceParent'], asset['baseSourceCommit'])
        self.assertEqual(asset['baseManifest'], self.image['base'])

    def test_legacy_agent_cannot_substitute_current_build(self):
        for layer in self.tool.AGENT_CHAIN:
            with self.subTest(commit=layer['commit']), patch.dict(self.image, source=layer['commit']), self.assertRaises(ValueError):
                self.publication()
        for key, value in [('base', self.tool.AGENT_CHAIN[1]['manifest']), ('clusterWrites', False),
                           ('verifiedDescriptors', 0), ('verifiedBytes', 0), ('role', 'scheduler'),
                           ('targetELF', 'usr/bin/kube-scheduler'), ('status', 'PUBLISHED_VERIFIED')]:
            with self.subTest(key=key), patch.dict(self.image, {key: value}), self.assertRaises(ValueError):
                self.publication()

    def test_build_and_native_commit_binding(self):
        for key, value in [('sourceTree', 'a' * 40), ('sourceParent', self.tool.AGENT_CHAIN[-1]['commit']),
                           ('harborReceiptSHA256', 'b' * 64), ('linuxAgentELFSHA256', 'a' * 64),
                           ('deployedOn228', True), ('tested', [])]:
            with self.subTest(key=key), patch.dict(self.build, {key: value}), self.assertRaises(ValueError):
                self.publication()
        self.identity[2].reverse()
        with self.assertRaises(ValueError):
            self.publication()

    def receipts(self):
        # 仅用内存夹具覆盖先前批次的独立摘要，产品路径没有替换入口。
        from unittest.mock import patch
        tool = self.tool
        def h(k):
            return hashlib.sha256(('fixture-' + k).encode()).hexdigest()
        rows = {k: dict(requestSHA256=h('request-' + k), intentSHA256=h('intent-' + k),
                        receiptSHA256=h('receipt-' + k)) for k in tool.AGENT_STEPS}
        done = dict(scope=tool.agent_scope(), receipts={k: h(k) for k in (*tool.AGENT_RETAINED, 'control-plane')},
                    retained=list(tool.AGENT_RETAINED), new=['control-plane'], change=tool.AGENT_CHANGE,
                    resources={k: h(k) for k in tool.agent_samples()},
                    **{k: h(k) for k in ('tools', 'preGo', 'stopped', 'originalFailed', 'fixture', 'sdk', 'intent')})
        native = dict(state='LOGS_MATCHED', manifest=tool.AGENT_MANIFEST, suite=tool.AGENT_SUITE,
                      trees=self.clone(tool.AGENT_REFS), originals=rows, submitted=len(rows), productTests=198,
                      pythonTotal=134, committed=False, releaseQualified=False)
        self.enterContext(patch.object(tool, 'AGENT_PRIOR', tool.agent_prior_digest(rows, done)))
        return native, done, self.seal_summary(native, done)

    def seal_summary(self, native, done):
        digest = self.tool.agent_digest(done)
        for key in ('tests', 'result'):
            native['originals'][key]['summarySHA256'] = digest
        return digest

    def test_native_acceptance_is_for_uncommitted_stage(self):
        native, done, raw = self.receipts()
        self.tool.agent_tests(native, done, raw)
        for key, value in [('committed', True), ('releaseQualified', True), ('pythonTotal', 119),
                           ('productTests', 75), ('productTests', 114), ('productTests', 198.0),
                           ('manifest', '043babcbdd03f38172a99504062728748c3ae3ea5008608a8d2f1fe170293059'), ('suite', 'f09043b5c8f4d2cb7463c68b5913503cefe67a461764b34096e9ee5794f4bdc5')]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.tool.agent_tests({**native, key: value}, done, raw)

    def test_native_slot_and_archive_replay_rejected(self):
        native, done, raw = self.receipts()
        for field in ('requestSHA256', 'intentSHA256', 'receiptSHA256'):
            altered = self.clone(native)
            altered['originals']['result'][field] = altered['originals']['tests'][field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.tool.agent_tests(altered, done, raw)
        for key in self.tool.AGENT_STEPS:
            altered = self.clone(native)
            row = altered['originals'][key]
            row['summarySHA256' if key in ('tests', 'result') else 'receiptSHA256'] = 'f' * 64
            with self.subTest(step=key), self.assertRaises(ValueError):
                self.tool.agent_tests(altered, done, raw)
        with self.assertRaises(ValueError):
            self.tool.agent_tests(native, done, 'e' * 64)

    def test_altered_tests_or_parent_order_not_requalified(self):
        native, done, raw = self.receipts()
        for component in self.tool.AGENT_REFS:
            bad = self.clone(native)
            bad['trees'][component]['tree'] = 'e' * 40
            with self.subTest(repo=component), self.assertRaises(ValueError):
                self.tool.agent_tests(bad, done, raw)
        native['trees']['autoscaling']['orderedParents'].reverse()
        with self.assertRaises(ValueError):
            self.tool.agent_tests(native, done, raw)

    def test_merged_scope_cannot_hide_skips_or_lost_processes(self):
        native, done, _ = self.receipts()
        for path, value in [(('scope', 'qualified'), True), (('scope', 'nativeExecutionVerified'), True),
                            (('scope', 'matched', 'rust'), 72.0), (('scope', 'matched', 'node'), 11),
                            (('scope', 'library', 'ignored'), 0), (('scope', 'pendingNativeCases'), []),
                            (('scope', 'extraGuardLog'), 12), (('scope', 'literalCases'), 49),
                            (('change',), 'a' * 64), (('new',), []), (('originalFailed',), 'd' * 64),
                            (('preGo',), done['tools']), (('sdk',), '0' * 64),
                            (('receipts', 'autoscaling'), 'b' * 64),
                            (('receipts', 'control-plane'), done['originalFailed'])]:
            bad = self.clone(done)
            node = bad
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = value
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.tool.agent_tests(native, bad, self.seal_summary(native, bad))
        for group in ('receipts', 'resources'):
            for key in done[group]:
                bad = self.clone(done)
                del bad[group][key]
                with self.subTest(group=group, key=key), self.assertRaises(ValueError):
                    self.tool.agent_tests(native, bad, self.seal_summary(native, bad))


class RetainedWeb(unittest.TestCase):
    """只向纯函数传入清单字节和发布字段，不启动 Git、容器或服务。"""

    def setUp(self):
        self.tool = load('package-qualified-site-successor')
        self.image = 'registry.invalid/neon/dsga403-control-web@sha256:' + 'a' * 64
        self.release = dict(source=dict(workloadCommits=dict(web='b' * 40)),
                            workloadImages=dict(web=self.image))
        self.values = dict(web=dict(image=dict(reference=self.image)))
        self.paths = {k: 'c' * 40 for k in (
            'web/package.json', 'web/package-lock.json', 'web/index.html', 'web/tsconfig.json',
            'web/vite.config.ts', 'web/src/app.ts', 'web/public/icon.svg', 'web/scripts/build.mjs',
            'web/e2e/managed-auth.spec.ts', 'web/tests/retained-order.test.ts', 'web/README.md',
            'charts/neon-control-plane/files/nginx.conf', 'containers/services.lock.json',
            '.github/workflows/ci.yml', '.github/workflows/dsga-control-artifacts.yml',
            'containers/builders.lock.json')}
        self.paths.update(self.tool._WEB_RECIPE)
        self.before = self.listing(self.paths)

    @staticmethod
    def listing(paths):
        return b''.join(('100644 blob ' + blob + '\t' + path + '\0').encode()
                        for path, blob in sorted(paths.items()))

    def checked(self, after):
        return self.tool._retained_web_bytes(self.before, after, self.release, self.values)

    def test_web_retains_image_and_allows_only_test_deltas(self):
        same = self.checked(self.before)
        self.assertEqual(same['webSource'], 'b' * 40)
        self.assertEqual(same['webImage'], self.image)
        self.assertEqual(same['serviceLock'], 'c' * 40)
        self.assertEqual((same['webInputCount'], same['webTestChanges']), (9, 0))
        changes = dict(self.paths)
        changes['web/e2e/managed-auth.spec.ts'] = 'd' * 40
        changes['web/e2e/fixtures/new.mjs'] = 'e' * 40
        del changes['web/tests/retained-order.test.ts']
        result = self.checked(self.listing(changes))
        self.assertEqual(result, dict(same, webTestChanges=3))
        self.assertEqual(json.loads(json.dumps(result)), result)

    def test_web_rejects_unreviewed_inputs_and_ignored_override(self):
        for path in (*self.tool._WEB_RETAIN, 'Dockerfile.web.dockerignore', 'web/src/new.ts',
                     'web/vite.config.ts', 'web/README.md', 'web/extra.json',
                     'web/tests-other/x.ts', 'web/e2e/../src/x.ts', 'web/tests/hidden\nfile'):
            with self.assertRaises(ValueError):
                self.checked(self.listing({**self.paths, path: 'f' * 40}))
        for path in ('web/package-lock.json', 'web/public/icon.svg', 'containers/services.lock.json'):
            changes = dict(self.paths)
            del changes[path]
            with self.assertRaises(ValueError):
                self.checked(self.listing(changes))
        # 不能用两张彼此相同的未知配方或残缺清单自证。
        for path in ('Dockerfile.web', '.dockerignore', 'tools/build-args.mjs', 'web/scripts/build.mjs'):
            changes = dict(self.paths)
            if path.startswith('web/'):
                del changes[path]
            else:
                changes[path] = 'd' * 40
            raw = self.listing(changes)
            with self.assertRaises(ValueError):
                self.tool._retained_web_bytes(raw, raw, self.release, self.values)

    def test_web_rejects_ambiguous_listing_and_unsafe_test_modes(self):
        row = ('100644 blob ' + 'c' * 40 + '\tweb/e2e/managed-auth.spec.ts\0').encode()
        self.assertIn(row, self.before)
        for altered in (self.before[:-1], self.before + row,
                        self.before.replace(row, row.replace(b'100644', b'100755')),
                        self.before.replace(row, row.replace(b'100644', b'120000')),
                        self.before.replace(row, row.replace(b'100644 blob', b'160000 commit'))):
            with self.assertRaises(ValueError):
                self.checked(altered)

    def test_web_rejects_changed_image_and_missing_identity(self):
        self.values['web']['image']['reference'] = self.image.replace('a' * 64, 'd' * 64)
        self.assertRaises(ValueError, self.checked, self.before)
        for image in (self.image.replace('control-web', 'control-api'), self.image.split('@')[0] + ':latest',
                      self.image.replace('a' * 64, '0' * 64)):
            self.values['web']['image']['reference'] = self.release['workloadImages']['web'] = image
            self.assertRaises(ValueError, self.checked, self.before)
        self.values['web']['image']['reference'] = self.release['workloadImages']['web'] = self.image
        for source in ('0' * 40, 'unconfirmed', None):
            self.release['source']['workloadCommits']['web'] = source
            self.assertRaises(ValueError, self.checked, self.before)


class ConsoleReplacement(unittest.TestCase):
    """Pure checks of the publication contract. No orders, site traffic or service processes."""

    def setUp(self):
        self.tool = load('package-qualified-site-successor')
        command = ('ci --no-audit --fund=false', 'run format:check', 'test', 'run build')
        steps = [dict(name='Run npm ' + cmd, number=i, status='completed', conclusion='success')
                 for i, cmd in enumerate(command, 1)]
        commit, tree, root = '1'*40, '2'*40, '3'*40
        ci = dict(query=dict(repo_full_name='william-lbn/control-plane', commit_sha=commit, event='push'),
                  run=dict(id=101, status='completed', conclusion='success'),
                  jobs=[dict(name='TypeScript console', run_id=101, status='completed', conclusion='success', steps=steps)])
        assets = {'index.html': '1'*64, 'assets/app.js': '2'*64}
        base = 'sha256:' + '3'*64
        self.web = dict(webSource=commit, webSourceTree=root, webTree=tree, webInputSHA256='4'*64,
                        webRecipeSHA256='5'*64, webInputCount=2, serviceLock='6'*40)
        labels = {'org.opencontainers.image.revision': commit, 'io.neon.console.inputs': self.web['webInputSHA256'],
                  'io.neon.console.assets': '7'*64, 'org.opencontainers.image.base.digest': base}
        config = dict(os='linux', architecture='amd64', rootfs=dict(type='layers', diff_ids=['sha256:'+k*64 for k in 'ab']),
                      config={'User': '101:101', 'Entrypoint': ['nginx', '-g', 'daemon off;'],
                              'ExposedPorts': {'8080/tcp': {}}, 'Labels': labels})
        manifest = dict(schemaVersion=2, mediaType='application/vnd.oci.image.manifest.v1+json',
                        config=dict(digest='sha256:'+'8'*64, size=200),
                        layers=[dict(digest='sha256:'+k*64, size=120) for k in 'cd'])
        self.pins = {k: v*64 for k, v in zip(self.tool._WEB_BUILD_RECORDS, 'abcdef')}
        self.pins.update({'web/assets.json': '7'*64, 'web/config.json': '8'*64})
        ref = 'registry.invalid/neon/dsga403-control-web@sha256:' + self.pins['web/manifest.json']
        build = dict(self.web, commit=commit, status='BUILT_VERIFIED', ciSHA256=self.pins['web/ci.json'],
                     assetsSHA256='7'*64, entrySHA256=assets['index.html'], baseDigest=base,
                     web=dict(config_id=manifest['config']['digest']))
        harbor = dict(status='PUBLISHED_VERIFIED', cluster_deployed=False, source=commit,
                      buildSHA256=self.pins['web/build.json'], assetsSHA256='7'*64,
                      web=dict(source_commit=commit, reference=ref, digest=ref.split('@')[1],
                               config=manifest['config']['digest'], staging_and_harbor_identical=True, blobs_verified=3))
        self.web['webImage'] = ref
        self.docs = dict(zip(self.tool._WEB_BUILD_RECORDS, (build, harbor, manifest, config, ci, assets)))

    def check(self):
        self.tool._console_release(self.web, self.docs, self.pins)

    def test_consistent_console_publication(self):
        self.check()

    def test_ci_rejects_other_commits_and_incomplete_runs(self):
        ci = self.docs['web/ci.json']
        step = ci['jobs'][0]['steps'][2]
        for row, key, bad in [(ci['query'], 'commit_sha', 'a'*40), (ci['run'], 'status', 'in_progress'),
                              (ci['jobs'][0], 'run_id', 102), (ci, 'jobs', ci['jobs']*2),
                              (step, 'number', 7), (step, 'conclusion', 'skipped')]:
            with self.subTest(key=key):
                old, row[key] = row[key], bad
                self.assertRaises(ValueError, self.check)
                row[key] = old

    def test_source_and_assets_cannot_be_relabelled(self):
        b = self.docs['web/build.json']
        for key in ('commit', 'webTree', 'webSourceTree', 'webRecipeSHA256', 'webInputSHA256', 'serviceLock',
                    'ciSHA256', 'baseDigest', 'assetsSHA256', 'entrySHA256'):
            with self.subTest(key=key):
                old, b[key] = b[key], 'e'*40
                self.assertRaises(ValueError, self.check)
                b[key] = old
        self.docs['web/assets.json']['../secret'] = '1'*64
        self.assertRaises(ValueError, self.check)

    def test_independent_registry_and_config_checks(self):
        h = self.docs['web/harbor.json']
        c = self.docs['web/config.json']['config']
        for row, key, bad in [(h, 'status', 'BUILT_VERIFIED'), (h, 'cluster_deployed', True),
                              (h['web'], 'blobs_verified', 2), (h['web'], 'staging_and_harbor_identical', False),
                              (c, 'User', '0'), (c, 'Entrypoint', ['/bin/sh']),
                              (c['Labels'], 'io.neon.console.assets', 'e'*64),
                              (c['Labels'], 'org.opencontainers.image.revision', 'e'*40)]:
            with self.subTest(key=key):
                old, row[key] = row[key], bad
                self.assertRaises(ValueError, self.check)
                row[key] = old


class WebPublicationEvidence(unittest.TestCase):
    """只验收同一控制面发布批次的 Web 原件。"""

    def setUp(self):
        self.tool = load('package-qualified-site-successor')
        tree, src, cfg = 'b' * 40, 'c' * 40, 'sha256:' + 'a' * 64
        digest = 'sha256:' + 'd' * 64
        ref = '/neon/dsga403-control-web@' + digest
        self.web = dict(webSource=src, webTree=tree, webImage='registry.invalid' + ref)
        self.pins = {'web/manifest.json': digest[7:]}
        self.docs = {
            'control/integration.json': dict(componentTreesMatchTestedSources=True, webSource=src, webTree=tree),
            'web/build.json': dict(commit=src, webTree=tree, web=dict(config_id=cfg)),
            'web/harbor.json': dict(source=src, webTree=tree, status='PUBLISHED_VERIFIED', tests=3,
                                    web=dict(source_commit=src, digest=digest, config=cfg, blobs_verified=2,
                                             reference='catalog.example' + ref, staging_and_harbor_identical=True)),
            'web/tests.json': dict(status='PASS', tests=3, source=src, webTree=tree),
            'web/manifest.json': dict(schemaVersion=2, config=dict(digest=cfg),
                                      layers=[dict(digest='sha256:' + 'e' * 64)])}

    def test_integrated_web_is_bound_to_its_own_init_recipe(self):
        tool = self.tool
        commit = self.web['webSource']
        web = dict(self.web, webSourceTree='7'*40)
        pins = {key: hashlib.sha256(key.encode()).hexdigest() for key in tool._INIT_WEB_RECORDS}
        pins.update(self.pins)
        recipe = dict(apiVersion='neon-init-control-release-source/v1', control=commit,
                      materialSHA256=pins['carriers/summary.json'], apiWebHarborSHA256=pins['control/harbor.json'])
        record = dict(apiVersion='neon-init-control-release/v1',
                      sourceRecipeSHA256=hashlib.sha256(tool.encode(recipe)).hexdigest(),
                      evidenceSHA256=pins, workloadImages=dict(web=web['webImage']),
                      control=dict(controlPlaneCommit=commit, controlPlaneTree=web['webSourceTree'],
                                   workloadCommits=dict(web=commit), auditedControlChartTree='8'*40))
        source = dict(commit=commit, web_tree=web['webTree'], tree=web['webSourceTree'], control_chart_tree='8'*40)
        build = dict(source=source, commit=commit, status='BUILT_VERIFIED',
                     images=dict(web=self.docs['web/build.json']['web']))
        harbor = dict(commit=commit, status='PUBLISHED_VERIFIED', build_sha256=pins['control/build.json'],
                      tree=source['tree'], chart_tree=source['control_chart_tree'],
                      images=dict(web=self.docs['web/harbor.json']['web']))
        docs = {'carriers/summary.json': dict(status='VERIFIED_SIX_NATIVE_INIT_CARRIERS', carriers=list(range(6))),
                'control/build.json': build, 'control/harbor.json': harbor,
                'web/manifest.json': self.docs['web/manifest.json']}
        verify = tool._init_web_publication
        verify(web, recipe, record, docs, pins)
        for key in ('materialSHA256', 'apiWebHarborSHA256'):
            self.assertRaises(ValueError, verify, web, {**recipe, key:'1'*64}, record, docs, pins)
        for key in ('webSource', 'webTree', 'webSourceTree'):
            self.assertRaises(ValueError, verify, {**web, key:'2'*40}, recipe, record, docs, pins)
        self.assertRaises(ValueError, verify, web, recipe, record, docs, {**pins, 'control/build.json':'1'*64})

    def test_original_web_binds_tested_tree_and_source(self):
        check = self.tool._web_publication
        check(self.web, self.docs, self.pins)
        for key, field, value in (
                ('web/build.json', 'commit', 'd'*40), ('web/tests.json', 'webTree', 'a'*40),
                ('web/tests.json', 'tests', True), ('web/harbor.json', 'status', 'DRAFT'),
                ('control/integration.json', 'componentTreesMatchTestedSources', False),
                ('web/manifest.json', 'layers', [])):
            docs = {**self.docs, key: {**self.docs[key], field: value}}
            self.assertRaises(ValueError, check, self.web, docs, self.pins)

    def test_original_web_rejects_image_or_receipt_substitution(self):
        check = self.tool._web_publication
        self.assertRaises(ValueError, check, self.web, self.docs, {'web/manifest.json': 'e'*64})
        for field, value in (('webImage', self.web['webImage'].replace('control-web', 'control-api')),
                             ('webSource', 'd'*40), ('webTree', 'd'*40)):
            self.assertRaises(ValueError, check, {**self.web, field: value}, self.docs, self.pins)


class ControlSDKBinding(unittest.TestCase):
    """以纯字节和字典核验控制面交接，未执行 Git 或镜像程序。"""

    def setUp(self):
        self.tool = load('package-qualified-site-successor')
        self.commit, self.tree, self.chart, self.site = (s * 40 for s in 'abcd')
        self.pins = dict(zip(self.tool.API_RECORDS, (s * 64 for s in 'abc')))
        self.sdk = dict(module='github.com/neondatabase/autoscaling',
                        replacementModule='github.com/william-lbn/autoscaling',
                        git_commit='2' * 40, tree='3' * 40, version='v0.0.0-20260101000000-' + '2' * 12,
                        sum='h1:' + 'A'*43 + '=', goModSum='h1:' + 'B'*43 + '=', zipSHA256='4'*64)
        self.hashes = dict(goModSHA256='d'*64, goSumSHA256='e'*64)
        self.proof = dict(self.hashes, controlCommit=self.commit, controlTree=self.tree, sdk=self.sdk,
                          apiBuildSHA256=self.pins['api/build.json'], apiHarborSHA256=self.pins['api/harbor.json'],
                          apiManifestSHA256=self.pins['api/manifest.json'],
                          apiDockerfileSHA256=self.tool.API_DOCKERFILE_SHA256,
                          programs={name: dict(elfSHA256=s*64, command='./cmd/' + name,
                                               **{k: self.sdk[k] for k in ('module','replacementModule','version','sum')})
                                    for name, s in zip(('control-api','control-worker'), 'ef')})

    def test_rejects_swapped_producer_inputs_and_unverified_binary(self):
        check = self.tool.sdk_programs
        args = self.commit, self.tree, self.pins, self.hashes
        check(self.proof, *args)
        for field in ('apiHarborSHA256', 'apiManifestSHA256', 'apiBuildSHA256', 'apiDockerfileSHA256',
                      'goModSHA256', 'goSumSHA256'):
            self.assertRaises(ValueError, check, {**self.proof, field: '9'*64}, *args)
        self.assertRaises(ValueError, check, dict(self.proof, programs={}), *args)
        self.assertRaises(ValueError, self.tool._api_recipe, b'FROM scratch\n', b'100644 blob ' + b'0'*40 +
                          b'\tDockerfile.api\0')

    def test_rebuilt_image_requires_receipt_even_when_sdk_identical(self):
        check = self.tool._sdk_proof_required
        image = 'registry.invalid/neon/dsga403-control-api@sha256:' + 'a'*64
        self.assertFalse(check(True, image, 'a'*64))
        self.assertTrue(check(False, image, 'a'*64))
        self.assertTrue(check(True, image, 'b'*64))
        self.assertRaises(ValueError, check, True, image.replace('control-api', 'control-web'), 'a'*64)

    def test_same_sdk_rebuild_permits_only_identical_locks(self):
        sdk = self.sdk
        mod = 'replace {module} => {replacementModule} {version}\n'.format(**sdk).encode()
        lines = ('{replacementModule} {version} {sum}\n'
                 '{replacementModule} {version}/go.mod {goModSum}\n').format(**sdk).encode()
        check = self.tool.sdk_delta
        row = check(sdk, sdk, mod, mod, lines, lines)
        self.assertEqual(row['goSumSHA256'], hashlib.sha256(lines).hexdigest())
        self.assertRaises(ValueError, check, sdk, sdk, mod, mod, lines, lines*2)
        self.assertRaises(ValueError, check, sdk, dict(sdk, tree='1'*40), mod, mod, lines, lines)

    def test_api_receipt_and_profile_refer_to_same_immutable_image(self):
        cfg = 'sha256:' + '7'*64
        digest = 'sha256:' + self.pins['api/manifest.json']
        path = '/neon/dsga403-control-api@' + digest
        image = dict(reference='catalog.example' + path, source_commit=self.commit, digest=digest,
                     config=cfg, blobs_verified=2, staging_and_harbor_identical=True)
        build = dict(status='BUILT_VERIFIED', commit=self.commit, integration_tests_sha256='f'*64,
                     source=dict(tree=self.tree, control_chart_tree=self.chart), images=dict(api=dict(config_id=cfg)))
        harbor = dict(status='PUBLISHED_VERIFIED', build_sha256=self.pins['api/build.json'], commit=self.commit,
                      tree=self.tree, chart_tree=self.chart, opt_in_helm_commit=self.site, images=dict(api=image),
                      cluster_deployed=False, integration_tests_sha256='f'*64)
        data = {'api/build.json': build, 'api/harbor.json': harbor, 'api/manifest.json': dict(
                schemaVersion=2, config=dict(digest=cfg), layers=[dict(digest='sha256:'+'e'*64)])}
        args = self.pins, self.commit, self.tree, self.chart, self.site
        check = self.tool._api_publication
        self.assertEqual(check(data, *args), 'registry.invalid' + path)
        for key, value in (('build_sha256','0'*64), ('commit','e'*40), ('tree','f'*40),
                           ('chart_tree','d'*40), ('integration_tests_sha256','7'*64),
                           ('cluster_deployed',True), ('opt_in_helm_commit','8'*40)):
            replaced = {**data, 'api/harbor.json': {**harbor, key:value}}
            self.assertRaises(ValueError, check, replaced, *args)


if __name__ == '__main__':
    unittest.main()
