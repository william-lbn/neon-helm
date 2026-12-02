"""Control upgrade transaction tests. All cluster and SQL boundaries are explicit."""
import base64
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import yaml
from standard_control_upgrade import (
    canonical,
    foundation_bindings,
    installed_images,
    site_images,
    validate_catalog,
)

spec = importlib.util.spec_from_file_location(
    'control_apply', Path(__file__).with_name('standard-control-upgrade.py')
)
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)


def raw(obj):
    return json.dumps(obj, sort_keys=True).encode()


class ReleaseProfile(unittest.TestCase):
    def setUp(self):
        self.pins = {
            'apiWorker': 'registry.invalid/neon/api@sha256:' + 'a' * 64,
            'web': 'registry.invalid/neon/web@sha256:' + 'b' * 64,
        }
        storage = {
            'service_uid': 'storage',
            'service_name': 'store',
            'credential_secret_name': 'account',
            'credential_secret_uid': 'user',
            'credential_namespace': 'site',
        }
        self.rows = []
        for major in (17, 18):
            for flavor in ('standard', 'guest-hugetlb'):
                self.rows.append(
                    {
                        'region': 'west',
                        'default_flavor': flavor == 'standard',
                        'creation': {
                            'postgres_version': major,
                            'flavor_id': flavor,
                            'namespace': 'site',
                            'storage': storage,
                            'vm': {
                                'placement': {'allowed_node_names': ['n']},
                                'generic_guest': {
                                    'supply': {
                                        'agent_namespace': 'agent',
                                        'platform_namespace': 'vm',
                                        'node_read_cluster_role': 'read',
                                        'host_leases': [{'namespace': 'site', 'name': 'lease'}],
                                    }
                                },
                            },
                        },
                    }
                )
        self.candidate = raw({'protocol_version': 3, 'releases': self.rows})
        self.old = raw(
            {'protocol_version': 3, 'releases': [row for row in self.rows if row['default_flavor']]}
        )
        self.key = {
            'dualFlavorRelease': {
                'workloadImages': self.pins,
                'siteCatalogSHA256': app.digest(self.candidate),
            }
        }
        self.lookup = Mock(side_effect=lambda kind, ns, name: {'service': 'storage', 'secret': 'user'}[kind])

    def test_nested_installed_project_replaces_entire_placeholder(self):
        images = site_images(self.key, 'registry:5443', 'registry:5443/org/archive/tools@sha256:' + 'a' * 64)
        self.assertEqual(images['web'], 'registry:5443/org/archive/web@sha256:' + 'b' * 64)
        self.assertEqual(images['api'], images['worker'])

    def test_ambiguous_unknown_and_unpinned_locks_fail(self):
        for lock in (
            {},
            dict(self.key, c1Release={}),
            {'c1Release': None},
            {'dualFlavorRelease': {'workloadImages': {}}},
        ):
            with self.subTest(lock=lock), self.assertRaises(ValueError):
                site_images(lock, 'registry')
        with self.assertRaises(ValueError):
            site_images(self.key, 'registry', 'wrong/other/tools:latest')
        self.pins['web'] = 'registry.invalid/neon/web:mutable'
        with self.assertRaises(ValueError):
            site_images(self.key, 'registry')

    def test_four_flavors_bound_to_original_ordinary_and_real_uids(self):
        validate_catalog(self.key, self.old, self.candidate, self.lookup)
        self.assertEqual(self.lookup.call_count, 2)
        validate_catalog(self.key, self.candidate, self.candidate, self.lookup)

    def test_identical_json_with_changed_bytes_or_wrong_site_fails(self):
        with self.assertRaisesRegex(ValueError, 'exact'):
            validate_catalog(self.key, self.old, self.candidate + b'\n', self.lookup)
        altered = json.loads(self.old)
        altered['releases'][0]['region'] = 'elsewhere'
        with self.assertRaises(ValueError):
            validate_catalog(self.key, raw(altered), self.candidate, self.lookup)
        with self.assertRaisesRegex(ValueError, 'UID'):
            validate_catalog(self.key, self.old, self.candidate, lambda *_: 'replaced')

    def test_package_digest_cannot_cover_missing_or_foreign_flavor(self):
        for changed in [self.rows[:-1], copy.deepcopy(self.rows)]:
            if len(changed) == 4:
                changed[1]['creation']['vm']['placement']['allowed_node_names'] = ['other-node']
            candidate = raw({'protocol_version': 3, 'releases': changed})
            self.key['dualFlavorRelease']['siteCatalogSHA256'] = app.digest(candidate)
            with self.assertRaises(ValueError):
                validate_catalog(self.key, self.old, candidate, self.lookup)


class Transaction(unittest.TestCase):
    def test_pod_sql_keeps_credentials_out_of_arguments_and_limits_passfile_to_the_original_role(self):
        ca = self.directory / 'ca'
        ca.write_bytes(b'public-test-ca')
        pw = self.directory / 'pgpass'
        line = b'sql.site:5432:db:role:fixture-test-password'
        pw.write_bytes(b'sql.site:5432:db:other:excluded-test-value\n' + line + b'\n')
        fields = {
            'PGHOST': 'sql.site',
            'PGHOSTADDR': '192.0.2.2',
            'PGDATABASE': 'db',
            'PGUSER': 'role',
            'PGPORT': '5432',
            'PGOPTIONS': 'endpoint=ep-original',
            'PGSSLROOTCERT': str(ca),
            'PGPASSFILE': str(pw),
        }
        target = {'namespace': 'metadata', 'pod': 'db-1', 'kubeEnv': {}}
        with patch.object(app.subprocess, 'run', return_value=SimpleNamespace(returncode=0)) as invoke:
            app.pod_sql(target, fields, b'SELECT 1;', None)
        cmd, kw = invoke.call_args.args[0], invoke.call_args.kwargs
        self.assertNotIn('fixture-test-password', ' '.join(cmd))
        self.assertEqual(cmd[cmd.index('exec') : cmd.index('--')], ['exec', '-i', 'db-1', '-c', 'postgres'])
        self.assertIn('PGSSLMODE=verify-full', app.POD_PSQL)
        self.assertIn('endpoint=ep-original', cmd)
        encoded_ca, encoded_pass, query = kw['input'].split(b'\n', 2)
        self.assertEqual(base64.b64decode(encoded_ca), ca.read_bytes())
        self.assertEqual(base64.b64decode(encoded_pass), line + b'\n')
        self.assertEqual(query, b'SELECT 1;')
        fields['PGUSER'] = 'absent'
        with self.assertRaisesRegex(ValueError, 'matching entry'):
            app.dedicated_pgpass(pw, fields)

    def test_original_client_uid_is_required_before_and_after_the_read(self):
        s = self.site
        s.contract.update(
            businessSQLClient={'mode': 'installed-postgres', 'podUID': 'held'},
            metadata={'mode': 'installed-postgres'},
        )
        base = {'namespace': 'meta', 'pod': 'original', 'kubeEnv': {}, 'uid': 'held'}
        s.installed_client = Mock(return_value=base)
        self.assertEqual(
            s.business_read()['ep_x']['client'], {'namespace': 'meta', 'pod': 'original', 'uid': 'held'}
        )
        s.installed_client.side_effect = [base, dict(base, uid='changed')]
        with self.assertRaisesRegex(ValueError, 'during readback'):
            s.business_read()
        s.installed_client.side_effect = None
        s.installed_client.return_value = dict(base, uid='foreign')
        with self.assertRaisesRegex(ValueError, 'Pod UID changed'):
            s.business_read()

    def test_only_approved_material_can_change_from_the_held_ordinary_pair(self):
        rel = ReleaseProfile()
        rel.setUp()
        rows = copy.deepcopy(rel.rows)

        def material(r, pin):
            c = r['creation']
            vm = c['vm']
            s = vm['generic_guest']
            c['image'] = pin
            vm.update(kernel_image=pin, runner_image=pin)
            s['supply']['qualifier_image'] = pin
            s['policy_templates'] = {'templates': [pin]}

        for r in rows:
            material(r, 'new')
        target = {'protocol_version': 3, 'releases': rows}
        current = copy.deepcopy(target)
        current['releases'] = [r for r in current['releases'] if r['default_flavor']]
        for r in current['releases']:
            material(r, 'old')
        source = raw(current)
        dest = raw(target)
        prefix = dict(target, releases=[r for r in rows if r['default_flavor']])
        approved = {
            'bytesSHA256': app.digest(source),
            'canonicalSHA256': app.digest(canonical(current)),
            'candidateC1SHA256': app.digest(canonical(prefix)),
            'count': 2,
        }
        rel.key['dualFlavorRelease']['siteCatalogSHA256'] = app.digest(dest)
        validate_catalog(rel.key, source, dest, rel.lookup, approved)
        with self.assertRaisesRegex(ValueError, 'ordinary flavor'):
            validate_catalog(rel.key, source, dest, rel.lookup)
        with self.assertRaisesRegex(ValueError, 'transition'):
            validate_catalog(rel.key, source + b' ', dest, rel.lookup, approved)
        rows[0]['creation']['extra'] = 'foreign'
        dest = raw(target)
        rel.key['dualFlavorRelease']['siteCatalogSHA256'] = app.digest(dest)
        approved['candidateC1SHA256'] = app.digest(canonical(prefix))
        with self.assertRaisesRegex(ValueError, 'material fields'):
            validate_catalog(rel.key, source, dest, rel.lookup, approved)

    def test_catalog_only_uses_three_original_pins(self):
        p = 'repo/a@sha256:' + 'a' * 64
        w = 'repo/w@sha256:' + 'b' * 64
        vals = {'api': {'image': {'reference': p}}, 'web': {'image': {'reference': w}}}
        self.assertEqual(installed_images(vals), {'api': p, 'worker': p, 'web': w})
        vals['web']['image']['reference'] = 'repo/w:latest'
        with self.assertRaisesRegex(ValueError, 'every installed'):
            installed_images(vals)

    def test_two_original_foundations_helm_values_and_control_consumer_uids(self):
        registry = 'r/site'
        img = lambda name, prefix: prefix + name + '@sha256:' + '1' * 64
        roles = {
            'neonvm': {'controller': 'dsga403-controller', 'runner': 'neonvm-runner'},
            'autoscaler': {'agent': 'autoscaler-agent', 'scheduler': 'dsga403-scheduler'},
        }
        assets = {
            n: {'reference': img(n, 'registry.invalid/neon/')}
            for group in roles.values()
            for n in group.values()
        }
        lock = {'dualFlavorRelease': {'assets': assets}}
        config = {
            'toolsImage': img('tools', registry + '/'),
            'releases': {r: {'release': r, 'namespace': 'default'} for r in roles},
        }
        ident = {'clusterUID': 'c', 'catalogUID': 's', 'catalogSHA256': 'a' * 64}
        ref = {'name': 'old', 'key': 'catalog.json'}
        held = {
            'name': 'old',
            'uid': 's',
            'bytesSHA256': 'a' * 64,
            'bindings': {
                'api': {'deploymentUID': 'a', 'secretKeyRef': ref},
                'worker': {'deploymentUID': 'w', 'secretKeyRef': None},
            },
        }
        manifest = {'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'name': 'svc'}}
        manifest_sha = app.digest(canonical([(['v1', 'Service', 'default', 'svc'], manifest)]))

        def h(verb, cfg, *args):
            if verb == 'get manifest':
                return yaml.safe_dump(manifest).encode()
            return raw({} if verb == 'get values' else [{'status': 'deployed', 'revision': 2}])

        def dep(r):
            env = (
                [{'name': 'NEON_DSGA_RUNTIME_CATALOG', 'valueFrom': {'secretKeyRef': ref}}]
                if r == 'api'
                else []
            )
            return {'metadata': {'uid': r[0]}, 'spec': {'template': {'spec': {'containers': [{'env': env}]}}}}

        for r, group in roles.items():
            pins = {k: img(n, registry + '/') for k, n in group.items()}
            proof = {
                'status': 'verified',
                'release': r,
                'clusterUID': 'c',
                'from': 1,
                'to': 2,
                'packageSHA256': 'f' * 64,
                'pins': pins,
                'targetManifestSHA256': manifest_sha,
                'values': {},
                'before': {'catalog': held},
                'after': {'catalog': held, 'workloads': {k: {'image': p} for k, p in pins.items()}},
            }
            (self.directory / (r + '.private.json')).write_bytes(raw(proof))
        result = foundation_bindings(self.directory, config, lock, ident, 'old', h, dep)
        self.assertEqual(result['held'], held)
        proof['packageSHA256'] = 'c'*64
        (self.directory / 'autoscaler.private.json').write_bytes(raw(proof))
        mixed = foundation_bindings(self.directory, config, lock, ident, 'old', h, dep)
        self.assertEqual(mixed['archivesSHA256'],{'neonvm':'f'*64,'autoscaler':'c'*64})
        bad_lock=copy.deepcopy(lock)
        bad_lock['dualFlavorRelease']['assets']['autoscaler-agent']['reference']=img('different','registry.invalid/neon/')
        with self.assertRaisesRegex(ValueError,'image pins'):
            foundation_bindings(self.directory, config, bad_lock, ident, 'old', h, dep)
        with self.assertRaisesRegex(ValueError, 'consumer'):
            foundation_bindings(self.directory, config, lock, ident, 'old', h, dep, 'new')
        proof['status'] = 'submitted'
        (self.directory / 'autoscaler.private.json').write_bytes(raw(proof))
        with self.assertRaisesRegex(ValueError, 'unconfirmed'):
            foundation_bindings(self.directory, config, lock, ident, 'old', h, dep)

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.directory = Path(t.name)
        self.site = s = app.Site.__new__(app.Site)
        s.op = self.directory / 'journal'
        s.preview = {
            'targetRevision': 3,
            'candidateValuesSHA256': 'c' * 64,
            'candidateManifestDigest': 'd' * 64,
            'targetChart': 'ctrl-3',
        }
        s.original = {
            'clusterUID': 'cluster',
            'namespaceUID': 'namespace',
            'revision': 2,
            'catalogUID': 'old',
            'catalogSHA256': 'a' * 64,
        }
        s.catalog = {'changed': False, 'name': 'catalog', 'sha256': 'a' * 64}
        s.images = {'api': 'im-api', 'worker': 'im-api', 'web': 'im-web'}
        s.config = {'name': 'site'}
        s.ns = 'test'
        s.name = 'custom'
        s.chart = 'chart'
        s.helm = 'helm'
        s.values_file = 'values'
        s.env = {}
        s.contract = {
            'forwardMigrations': [],
            'protectedResources': [],
            'maintenance': {'reference': 'M-17', 'startUnix': 0, 'endUnix': time.time() + 600},
            'businessSQL': ['scope'],
        }
        s.binding = {'previewSHA256': 'e' * 64, 'contractSHA256': 'f' * 64}
        self.before = {'ep_x': {'rows': 10, 'tls': 'verify-full'}}
        self.guarded = {'service/test/db': 'uid'}
        s.guarded_uids = Mock(return_value=self.guarded)
        s.original_checks = Mock(return_value='catalog')
        s.verify_original_catalog = Mock()
        s.packages = Mock(
            return_value={'original': {'inventorySHA256': 'x'}, 'candidate': {'inventorySHA256': 'y'}}
        )
        s.workloads = Mock(return_value={'api': {'uid': 'original'}})
        s.metadata_read = Mock(return_value=[1, 2])
        self.history = {'status': 'deployed', 'revision': 2}
        s.snap = Mock(side_effect=lambda: (dict(self.history), {}, b''))
        s.verify_candidate = Mock(
            return_value={'revision': 3, 'observedUnix': time.time(), 'sql': self.before}
        )
        v = patch.object(app, 'verify_images', return_value=s.images.values())
        v.start()
        self.addCleanup(v.stop)
        v = patch.object(app, 'original_sql', return_value=self.before)
        self.sql = v.start()
        self.addCleanup(v.stop)
        self.launch = Mock(side_effect=self.deployed)
        v = patch.object(app.subprocess, 'run', self.launch)
        v.start()
        self.addCleanup(v.stop)

    def deployed(self, command, **kwargs):
        self.assertIn('--wait', command)
        self.assertNotIn('--atomic', command)
        self.assertNotIn('--install', command)
        self.assertEqual(self.receipt()['stage'], 'helm-submitted')
        self.history.update(status='deployed', revision=3)
        return SimpleNamespace(returncode=0)

    def receipt(self):
        return app.read(self.site.op / 'receipt.json')

    def test_apply_and_repeat_only_one_native_submission(self):
        result = self.site.apply(None)
        self.assertTrue(result['maintenanceExitReady'])
        receipt = self.receipt()
        self.assertEqual(receipt['catalogs']['candidate']['uid'], 'old')
        self.assertEqual((receipt['previousRevision'], receipt['targetRevision']), (2, 3))
        self.assertEqual(receipt['packages']['candidate']['inventorySHA256'], 'y')
        self.assertEqual(self.site.apply(None)['stage'], 'verified-ready-to-exit')
        self.launch.assert_called_once()

    def test_unknown_native_exit_and_pending_revision_never_replay(self):
        self.launch.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.site.apply(None)
        self.assertEqual(self.receipt()['stage'], 'helm-submitted')
        self.history.update(status='pending-upgrade', revision=3)
        self.assertFalse(self.site.apply(None)['maintenanceExitReady'])
        self.launch.assert_called_once()

    def test_sql_failure_or_replaced_resource_prevents_native_submission(self):
        self.sql.side_effect = ValueError('original SQL failed')
        with self.assertRaises(ValueError):
            self.site.apply(None)
        self.assertFalse(self.site.op.exists())
        self.sql.side_effect = None
        self.site.guarded_uids.side_effect = [self.guarded, {'service/test/db': 'recreated'}]
        with self.assertRaisesRegex(ValueError, 'before Helm'):
            self.site.apply(None)
        self.launch.assert_not_called()

    def test_catalog_intent_with_lost_response_is_resumed_by_identity(self):
        s = self.site
        payload = raw({'protocol_version': 3})
        source = self.directory / 'catalog'
        source.write_bytes(payload)
        sha = app.digest(payload)
        s.catalog = {'changed': True, 'name': 'neon-c1-runtime-' + sha[:24], 'sha256': sha}
        holder = {}

        def create(*args, payload):
            secret = json.loads(payload)
            secret.update(
                data={
                    'catalog.json': base64.b64encode(
                        secret.pop('stringData')['catalog.json'].encode()
                    ).decode()
                }
            )
            secret['metadata']['uid'] = 'candidate'
            if '--dry-run=server' in args:
                return secret
            holder['candidate'] = secret
            raise TimeoutError

        s.kube = Mock(side_effect=create)
        s.get_catalog = Mock(side_effect=lambda _: holder['candidate'])
        with self.assertRaises(TimeoutError):
            s.apply(source)
        self.assertEqual(self.receipt()['stage'], 'catalog-submitted')
        original = copy.deepcopy(holder['candidate'])
        holder['candidate']['metadata']['annotations']['neon.tech/control-upgrade-operation'] = 'foreign'
        with self.assertRaisesRegex(ValueError, 'Catalog identity'):
            s.apply(source)
        holder['candidate'] = original
        self.assertTrue(s.apply(source)['maintenanceExitReady'])
        self.assertEqual(s.kube.call_count, 2)
        self.assertEqual(self.receipt()['catalogs']['candidate']['uid'], 'candidate')

    def test_finish_requires_actual_matching_exit_after_sealed_sql(self):
        self.site.apply(None)
        state = self.receipt()
        file = self.directory / 'exit'
        witness = {
            'operation': 'foreign',
            'clusterUID': 'cluster',
            'namespaceUID': 'namespace',
            'release': 'custom',
            'revision': 3,
            'maintenance': 'M-17',
            'status': 'released',
            'observedUnix': time.time(),
            'reference': 'native-17',
        }
        file.write_bytes(raw(witness))
        with self.assertRaisesRegex(ValueError, 'different operation'):
            self.site.finish(state, file)
        witness['operation'] = state['id']
        file.write_bytes(raw(witness))
        self.assertEqual(self.site.finish(state, file)['maintenanceExit']['reference'], 'native-17')
        self.site.verify_candidate.assert_called_with(state, sealed=True)
        self.assertEqual(self.site.finish(state, file)['stage'], 'maintenance-exit-recorded')
        file.write_bytes(raw(dict(witness, status='other')))
        with self.assertRaisesRegex(ValueError, 'changed'):
            self.site.finish(state, file)

    def test_historical_helm_description_belongs_to_original_intent(self):
        s = self.site
        s.snap = Mock(
            return_value=(
                {'revision': 3, 'chart': 'ctrl-3', 'status': 'deployed', 'description': 'other'},
                {},
                b'',
            )
        )
        with self.assertRaisesRegex(ValueError, 'different operation'):
            app.Site.verify_candidate(s, {'id': 'abc'})

    def test_database_migration_forward_only(self):
        app.migration_check([1, 2], [1, 2, 3, 4], [3, 4])
        for after, delta in [([1], [3]), ([1, 2, 4], [3]), ([1, 2], [2]), ([1, 2, 2], [])]:
            with self.subTest(after=after, delta=delta), self.assertRaises(ValueError):
                app.migration_check([1, 2], after, delta)

    def test_secret_refs_and_original_services_are_protected(self):
        doc = {
            'apiVersion': 'apps/v1',
            'kind': 'Deployment',
            'metadata': {'name': 'web'},
            'spec': {
                'template': {
                    'spec': {
                        'containers': [
                            {
                                'env': [
                                    {'valueFrom': {'secretKeyRef': {'name': 'settings', 'key': 'password'}}}
                                ]
                            }
                        ],
                        'volumes': [{'secret': {'secretName': 'tls'}}],
                        'imagePullSecrets': [{'name': 'images'}],
                    }
                }
            },
        }
        svc = {'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'name': 'sql'}}
        names = app.protected_names(yaml.safe_dump_all([doc, svc]), 's')
        self.assertEqual(
            names,
            {
                ('service', 's', 'sql'),
                ('secret', 's', 'settings'),
                ('secret', 's', 'tls'),
                ('secret', 's', 'images'),
            },
        )

    def test_sql_uses_original_endpoint_and_validates_data_and_lineage(self):
        ca = self.directory / 'ca'
        pw = self.directory / 'pgpass'
        ca.write_text('ca')
        pw.write_text('fixture')
        pw.chmod(0o600)
        conn = {
            'endpoint': 'ep_test',
            'caFile': str(ca),
            'passfile': str(pw),
            'host': 'sql.example',
            'port': 5432,
            'user': 'reader',
            'database': 'app',
            'tenant': 'a' * 32,
            'timeline': 'b' * 32,
            'recovery': True,
            'expectedRows': 2,
            'schema': 'public',
            'table': 'wa',
        }
        digests = ['a' * 64, 'b' * 64]

        def sql(cmd, **kw):
            env = kw['env']
            self.assertEqual((env['PGSSLMODE'], env['PGOPTIONS']), ('verify-full', 'endpoint=ep-test'))
            self.assertNotIn('PGPASSWORD', env)
            self.assertIn(b'REPEATABLE READ READ ONLY', kw['input'])
            values = {k: conn[k] for k in ('user', 'database', 'recovery', 'tenant', 'timeline')}
            kw['stdout'].write(
                raw(dict(values, version=170000, readOnly='on'))
                + b'\n'
                + ('\n'.join(digests) + '\n').encode()
            )
            return SimpleNamespace(returncode=0)

        with patch.dict(os.environ, {'PGPASSWORD': 'not-a-credential'}), patch.object(
            app.subprocess, 'run', side_effect=sql
        ):
            rows = real_sql([conn])
            self.assertEqual(
                rows['ep_test']['dataSHA256'], hashlib.sha256(''.join(digests).encode()).hexdigest()
            )
            conn['expectedRows'] = 1
            with self.assertRaises(ValueError):
                real_sql([conn])

    def test_owned_replica_and_actual_pod_image_digest(self):
        image = 'r/site/app@sha256:' + 'a' * 64
        labels = {
            'metadata': {'generation': 2, 'uid': 'dep', 'name': 'w'},
            'kind': 'Deployment',
            'spec': {'replicas': 1, 'template': {'spec': {'containers': [{'name': 'web', 'image': image}]}}},
            'status': {
                'observedGeneration': 2,
                'readyReplicas': 1,
                'updatedReplicas': 1,
                'availableReplicas': 1,
            },
        }
        owner = lambda kind, uid: [{'controller': True, 'kind': kind, 'uid': uid}]
        rs = {'kind': 'ReplicaSet', 'metadata': {'uid': 'rs', 'ownerReferences': owner('Deployment', 'dep')}}
        pod = {
            'kind': 'Pod',
            'metadata': {'uid': 'pod', 'ownerReferences': owner('ReplicaSet', 'rs')},
            'spec': {'containers': [{'name': 'web', 'image': image}]},
            'status': {
                'phase': 'Running',
                'conditions': [{'type': 'Ready', 'status': 'True'}],
                'containerStatuses': [{'name': 'web', 'ready': True, 'imageID': image}],
            },
        }
        items = [labels, rs, pod]
        spec = {'workloads': {'web': {'name': 'w', 'candidate': image}}}
        self.assertEqual(app.check_workloads(spec, items, 'candidate', 'cat')['web']['uid'], 'dep')
        pod['status']['containerStatuses'][0]['imageID'] = 'sha256:' + 'b' * 64
        with self.assertRaisesRegex(ValueError, 'manifest'):
            app.check_workloads(spec, items, 'candidate', 'cat')
        pod['metadata']['ownerReferences'] = owner('ReplicaSet', 'foreign')
        with self.assertRaisesRegex(ValueError, 'owned'):
            app.ready_pods(labels, items)

    def test_previous_transaction_must_be_closed_before_next_package(self):
        s = self.site
        s.op = self.directory / 'custom-r2-r3'
        s.package = Path('candidate')
        s.package_info = Mock(return_value={'inventorySHA256': 'new'})
        s.original.update(release='custom', manifestDigest='man')
        previous = self.directory / 'custom-r1-r2' / 'receipt.json'
        previous.parent.mkdir()
        r = {
            'stage': 'verified-ready-to-exit',
            'targetRevision': 2,
            'verified': {'manifestDigest': 'man'},
            'catalogs': {'candidate': {'uid': 'old'}},
            'original': s.original,
            'packages': {'candidate': {'inventorySHA256': 'old'}},
        }
        previous.write_bytes(raw(r))
        with self.assertRaisesRegex(ValueError, 'unresolved'):
            app.Site.packages(s)
        r['stage'] = 'maintenance-exit-recorded'
        previous.write_bytes(raw(r))
        self.assertEqual(
            app.Site.packages(s),
            {'original': {'inventorySHA256': 'old'}, 'candidate': {'inventorySHA256': 'new'}},
        )


real_sql = app.original_sql

if __name__ == '__main__':
    unittest.main()
