"""Static and offline Helm checks for trusted Agent tenant configuration."""
import base64
import copy
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

CHART = Path(__file__).resolve().parents[1] / 'charts/neon-autoscaler'
HELPER = 'templates/_agent_sites.tpl'
CM_LOOKUP = 'lookup "v1" "ConfigMap" "kube-system" "autoscaler-agent-config"'
DS_LOOKUP = 'lookup "apps/v1" "DaemonSet" "kube-system" "autoscaler-agent"'


def signer(n):
    return base64.urlsafe_b64encode(bytes([n]) * 32).decode().rstrip('=')


def values():
    # Synthetic inputs, no cluster inventory or default node is required.
    node, uid = 'fixture-a', '12456789-2345-4567-89ab-123456789abc'
    binding = dict(node_name=node, node_uid=uid, namespace='control-example',
                   lease_name='fixture-domain', lease_uid='12456789-2345-4567-89ab-123456789abd')
    profile = dict(id='render-domain', scheduler_name='autoscale-scheduler',
                   vm_overhead_bytes=str(3 << 30), pod_overhead_bytes=str(16 << 20))
    domain = dict(binding=binding, profile=profile, system_bytes=str(4 << 30))
    image = 'example.invalid/test@sha256:' + 'a' * 64
    sites = {
        ns: dict(namespaceUID='identity-' + ns, gatewayService='management',
                 managementCASecret='trust-' + ns, managementCAKey='public.crt',
                 prewarmOwnerPublicKey=signer(i), runtimeSelectionNamespace='neon-control-' + ns)
        for i, ns in enumerate(('project-one', '2-project'), 1)
    }
    agent = dict(gatewayURL='https://shared.example.invalid:8444',
                 managementCASecret='public-trust', legacySiteNamespace='shared-site',
                 runtimeSelectionNamespace='neon-control-common', tenantSites=sites,
                 resourceReadSocket=dict(enabled=True, hostDirectory='/run/example-observer',
                                         mountDirectory='/var/run/observation', name='observation.sock'))
    return dict(experimentalAcknowledged=True, images=dict(agent=image, scheduler=image),
                dsga=dict(enabled=True, vmNamespace='shared-site', hostIdentities={node: uid},
                          agent=agent, scheduler=dict(nodes=[domain])))


class TenantSitesSource(unittest.TestCase):
    def test_only_projected_public_ca(self):
        source = (CHART / HELPER).read_text()
        self.assertEqual(source.count('lookup "'), 2)
        self.assertIn(CM_LOOKUP, source)
        self.assertIn(DS_LOOKUP, source)
        self.assertNotIn('lookup "v1" "Secret"', source)
        self.assertNotIn('hostPath:', source)
        self.assertNotIn('kind: Role', source)

    def test_closed_map_and_signers(self):
        schema = json.loads((CHART / 'values.schema.json').read_text())
        props = schema['properties']['dsga']['properties']['agent']['properties']
        rule = props['tenantSites']['additionalProperties']
        self.assertFalse(rule['additionalProperties'])
        expected = set(values()['dsga']['agent']['tenantSites']['project-one'])
        self.assertEqual(set(rule['required']), expected)
        self.assertEqual(set(rule['properties']), expected)
        public = rule['properties']['prewarmOwnerPublicKey']
        self.assertEqual(public['not']['const'], signer(0))
        for n in range(1, 256):
            self.assertRegex(signer(n), public['pattern'])
        self.assertIsNone(re.fullmatch(public['pattern'], signer(1)[:-1] + 'B'))


    def test_cpu_policy_requires_all_fields_and_no_user_values(self):
        schema = json.loads((CHART / 'values.schema.json').read_text())
        props = schema['properties']['dsga']['properties']['agent']['properties']
        inputs = dict(cpuActions=dict(enabled=False))
        configure_cpu(inputs)
        for group in ['cpuDemand', 'cpuSamplingBudget', 'cpuActions']:
            rule = props[group]
            self.assertFalse(rule['additionalProperties'])
            self.assertEqual(set(rule['properties']), set(rule['required']))
            self.assertEqual(set(rule['properties']), set(inputs[group]))
            self.assertTrue(all('default' not in field for field in rule['properties'].values()))
        self.assertEqual(props['cpuActions']['properties']['enabled'], {'type': 'boolean'})

    def test_cpu_policy_only_propagates_declared_settings(self):
        source = (CHART / 'templates/_dsga.tpl').read_text()
        content = source.split('define "neon-autoscaler.dsga.agentConfig"', 1)[1].split('$config | toPrettyJson', 1)[0]
        self.assertEqual(content.count('range $key := list "cpuDemand" "cpuSamplingBudget" "cpuActions"'), 1)
        self.assertIn('if hasKey $a $key', content)
        self.assertIn('set $dsga $key (index $a $key)', content)
        self.assertNotIn('qualified_millicores', content)


def configure_cpu(agent):
    # Distinct values catch swapped fields and implicit site defaults.
    agent.update(pollIntervalSeconds=3,
                 cpuDemand=dict(sampleIntervalSeconds=6, maximumReadSeconds=4,
                                maximumSampleGapSeconds=18, growWindowSeconds=10,
                                shrinkWindowSeconds=32, cooldownSeconds=21,
                                growThresholdPermille=790, shrinkThresholdPermille=175),
                 cpuSamplingBudget=dict(businessReserveTokens=6, minStartIntervalSeconds=2,
                                        maxConcurrent=2))


class TenantSitesRender(unittest.TestCase):
    def render(self, cfg, fail=None, chart=CHART, upgrade=False):
        command = ['helm', 'template', 'agent-example', str(chart), '-n', 'control-example',
                   '--kube-version', '1.31.2', '-f', '-']
        if upgrade:
            command.append('--is-upgrade')
        run = subprocess.run(command, input=json.dumps(cfg), text=True,
                             capture_output=True, timeout=30)
        if fail is not None:
            self.assertNotEqual(run.returncode, 0)
            self.assertIn(fail, run.stderr)
            return
        self.assertEqual(run.returncode, 0, run.stderr)
        import yaml
        docs = [r for r in yaml.safe_load_all(run.stdout) if r]
        objects = {(r['kind'], r['metadata'].get('namespace'), r['metadata']['name']): r for r in docs}
        self.assertEqual(len(docs), len(objects))
        cm = objects.pop(('ConfigMap', 'kube-system', 'autoscaler-agent-config'))
        ds = objects.pop(('DaemonSet', 'kube-system', 'autoscaler-agent'))
        return cm, ds, objects

    def test_cpu_observation_and_owner_action_are_separate(self):
        config = values()
        agent = config['dsga']['agent']
        agent['pollIntervalSeconds'] = 3
        before, daemon, others = self.render(config)
        initial = json.loads(before['data']['config.json'])
        for name in ('cpuDemand', 'cpuSamplingBudget', 'cpuActions'):
            self.assertNotIn(name, initial['dsga'])
        configure_cpu(agent)
        for enabled in (None, False, True):
            if enabled is not None:
                agent['cpuActions'] = dict(enabled=enabled)
            cm, ds, resources = self.render(config)
            self.assertEqual(others, resources)
            expected = copy.deepcopy(initial)
            for name in ('cpuDemand', 'cpuSamplingBudget', 'cpuActions'):
                if name in agent:
                    expected['dsga'][name] = agent[name]
            raw = cm['data']['config.json']
            self.assertEqual(expected, json.loads(raw))
            self.assertEqual(
                ds['spec']['template']['metadata']['annotations']['checksum/runtime-config'],
                hashlib.sha256(raw.rstrip('\n').encode()).hexdigest())
            self.assertEqual(ds['spec']['template']['spec'], daemon['spec']['template']['spec'])

    def test_cpu_policy_requires_complete_owner_inputs(self):
        config = values()
        agent = config['dsga']['agent']
        configure_cpu(agent)
        agent['cpuActions'] = dict(enabled=True)
        for key in ('cpuDemand', 'cpuSamplingBudget'):
            changed = copy.deepcopy(config)
            del changed['dsga']['agent'][key]
            self.render(changed, 'CPU observation requires')
        for section, patch, message in [
            ('cpuDemand', dict(sampleIntervalSeconds=1), 'CPU interval'),
            ('cpuDemand', dict(maximumSampleGapSeconds=14), 'CPU interval'),
            ('cpuDemand', dict(shrinkWindowSeconds=8), 'CPU demand thresholds'),
            ('cpuDemand', dict(cooldownSeconds=4), 'CPU demand thresholds'),
            ('cpuDemand', dict(shrinkThresholdPermille=800), 'CPU demand thresholds'),
            ('cpuSamplingBudget', dict(minStartIntervalSeconds=7), 'sampling concurrency'),
            ('cpuSamplingBudget', dict(maxConcurrent=3), 'sampling concurrency'),
            ('cpuDemand', dict(maximumReadSeconds=3), 'serial Owner check'),
        ]:
            changed = copy.deepcopy(config)
            changed['dsga']['agent'][section].update(patch)
            self.render(changed, message)
        # Observation without dispatch can finish asynchronously.
        agent['cpuDemand']['maximumReadSeconds'] = agent['pollIntervalSeconds']
        agent['cpuSamplingBudget']['maxConcurrent'] = 1
        agent['cpuActions']['enabled'] = False
        self.render(config)

    def test_cpu_policy_rejects_extra_grants(self):
        for group, key, value in [
            ('cpuDemand', 'growWindowSeconds', 0),
            ('cpuDemand', 'maximumReadSeconds', 13),
            ('cpuDemand', 'growThresholdPermille', 1001),
            ('cpuSamplingBudget', 'businessReserveTokens', 0),
            ('cpuActions', 'enabled', 'yes'),
            ('cpuActions', 'maxCPU', 1200),
            ('cpuDemand', 'instanceID', 'untrusted'),
        ]:
            config = values()
            a = config['dsga']['agent']
            configure_cpu(a)
            a['cpuActions'] = dict(enabled=False)
            a[group][key] = value
            self.render(config, key)

    def test_dynamic_sites_and_no_new_permissions(self):
        cfg = values()
        plain = copy.deepcopy(cfg)
        agent = plain['dsga']['agent']
        del agent['legacySiteNamespace'], agent['tenantSites']
        cm0, ds0, others = self.render(plain)
        original = json.loads(cm0['data']['config.json'])['dsga']
        self.assertNotIn('tenantSites', original)
        self.assertNotIn('legacySiteNamespace', original)
        cm, ds, rest = self.render(cfg)
        self.assertEqual(rest, others)
        text = cm['data']['config.json']
        active = json.loads(text)['dsga']
        self.assertEqual(active.pop('legacySiteNamespace'), 'shared-site')
        sites = active.pop('tenantSites')
        self.assertEqual(active, original)
        self.assertNotIn('managementCASecret', text)
        self.assertNotIn('managementCAKey', text)
        pod = ds['spec']['template']
        self.assertEqual(pod['metadata']['annotations']['checksum/runtime-config'],
                         hashlib.sha256(text.rstrip('\n').encode()).hexdigest())
        self.assertNotEqual(ds0['spec']['template']['metadata']['annotations'], pod['metadata']['annotations'])
        volumes = {v['name']: v for v in pod['spec']['volumes']}
        mounts = {m['mountPath']: m for m in pod['spec']['containers'][0]['volumeMounts']}
        source = cfg['dsga']['agent']['tenantSites']
        self.assertEqual(set(sites), set(source))
        self.assertEqual(len(volumes), len(ds0['spec']['template']['spec']['volumes']) + len(sites))
        paths = set()
        for ns, site in sites.items():
            expected = dict(source[ns])
            secret = expected.pop('managementCASecret')
            key = expected.pop('managementCAKey')
            filename = Path(site['managementCAFile'])
            self.assertEqual(site, dict(expected, managementCAFile=str(filename)))
            self.assertTrue(filename.is_absolute())
            m = mounts[str(filename.parent)]
            self.assertTrue(m['readOnly'])
            self.assertNotIn('subPath', m)
            self.assertEqual(volumes[m['name']]['secret'],
                             dict(secretName=secret, items=[dict(key=key, path=filename.name)]))
            paths.add(filename)
        self.assertEqual(len(paths), len(sites))
        cfg['dsga']['agent']['legacySiteNamespace'] = ''
        cm, _, _ = self.render(cfg)
        self.assertNotIn('legacySiteNamespace', json.loads(cm['data']['config.json'])['dsga'])

    def test_invalid_or_ambiguous_sites(self):
        for field, value in [('gatewayService', '9-service'), ('namespaceUID', ''),
                             ('managementCASecret', 'a..b'), ('managementCAKey', '../ca'),
                             ('runtimeSelectionNamespace', 'project-two'), ('managementCAFile', '/untrusted'),
                             ('gatewayURL', 'https://example.invalid'), ('prewarmOwnerPublicKey', signer(0)),
                             ('prewarmOwnerPublicKey', signer(1)[:-1] + 'B')]:
            with self.subTest(field=field):
                cfg = values()
                cfg['dsga']['agent']['tenantSites']['project-one'][field] = value
                self.render(cfg, 'tenantSites')
        for field in ('prewarmOwnerPublicKey', 'runtimeSelectionNamespace'):
            cfg = values()
            sites = cfg['dsga']['agent']['tenantSites']
            sites['project-one'][field] = sites['2-project'][field]
            self.render(cfg, 'own signer')
        cfg = values()
        a = cfg['dsga']['agent']
        a['runtimeSelectionNamespace'] = a['tenantSites']['project-one']['runtimeSelectionNamespace']
        self.render(cfg, 'own signer')
        cfg = values()
        a = cfg['dsga']['agent']
        a['tenantSites']['Invalid.Name'] = a['tenantSites'].pop('project-one')
        self.render(cfg, 'tenantSites')
        cfg = values()
        a = cfg['dsga']['agent']
        a['tenantSites']['neon-control-2-project'] = a['tenantSites'].pop('2-project')
        self.render(cfg, 'must differ')
        cfg = values()
        a = cfg['dsga']['agent']
        a['legacySiteNamespace'] = '2-project'
        self.render(cfg, 'must differ')
        a['tenantSites'] = {}
        self.render(cfg, 'Legacy site requires')
        cfg = values()
        cfg['dsga']['agent']['resourceReadSocket']['enabled'] = False
        self.render(cfg, 'Tenant sites require')
        cfg = values()
        cfg['dsga']['agent']['resourceReadSocket']['mountDirectory'] = '/etc/neon-dsga'
        self.render(cfg, 'cannot overlap')

    def test_existing_bindings_are_preserved(self):
        cfg = values()
        cm, ds, _ = self.render(cfg)
        self.render(cfg, 'server-side lookup', upgrade=True)
        for obj in (cm, ds):
            obj['metadata'].update(uid='original-' + obj['kind'],
                                   labels={'app.kubernetes.io/managed-by': 'Helm'},
                                   annotations={'meta.helm.sh/release-name': 'agent-example',
                                                'meta.helm.sh/release-namespace': 'control-example'})
        # Supply reviewed metadata directly to the formatter. No live lookup or secrets.
        with tempfile.TemporaryDirectory() as folder:
            chart = Path(folder) / 'chart'
            shutil.copytree(CHART, chart)
            path = chart / HELPER
            text = path.read_text()
            for call, obj in [(CM_LOOKUP, cm), (DS_LOOKUP, ds)]:
                self.assertEqual(text.count(call), 1)
                text = text.replace(call, 'fromJson ' + json.dumps(json.dumps(obj)))
            path.write_text(text)
            self.render(cfg, chart=chart, upgrade=True)
            for field, new, why in [('namespaceUID', 'recreated', 'site identity differs'),
                                    ('managementCASecret', 'replaced', 'CA source differs'),
                                    ('managementCAKey', 'replaced.crt', 'CA source differs')]:
                changed = copy.deepcopy(cfg)
                changed['dsga']['agent']['tenantSites']['2-project'][field] = new
                self.render(changed, why, chart, True)
            changed = copy.deepcopy(cfg)
            changed['dsga']['agent']['legacySiteNamespace'] = ''
            self.render(changed, 'legacy site binding', chart, True)
            del cfg['dsga']['agent']['tenantSites']['2-project']
            self.render(cfg, 'cannot be dropped', chart, True)


if __name__ == '__main__':
    unittest.main()
