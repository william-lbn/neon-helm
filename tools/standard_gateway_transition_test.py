"""Pure gateway transition examples. No Helm, client, subprocess or file access."""
from copy import deepcopy
import json
import unittest

import standard_gateway_transition as gw


class GatewayTransition(unittest.TestCase):
    name, ns = 'gateway-west', 'area-green'
    image = 'render.invalid/product/gateway@sha256:' + 'a' * 64

    def row(self, version, kind, name, spec=None, parent=None):
        meta = dict(name=name, namespace=self.ns, uid=kind + '-' + name, generation=4,
                    labels={gw.APP + 'managed-by': 'Helm'},
                    annotations={'meta.helm.sh/release-name': self.name,
                                 'meta.helm.sh/release-namespace': self.ns,
                                 'deployment.kubernetes.io/revision': '6'})
        if parent:
            meta['ownerReferences'] = [dict(kind=parent['kind'], apiVersion=parent['apiVersion'], controller=True,
                                            uid=parent['metadata']['uid'], name=parent['metadata']['name'])]
        return dict(apiVersion=version, kind=kind, metadata=meta, spec=spec)

    def snapshot(self, dual, revision):
        old, _, both = gw._labels(self.name)
        labels = both if dual else old
        containers = [dict(name='gateway', image=self.image, command=['/opt/neon-control/compute-gateway'],
                           ports=[dict(name=k, containerPort=v) for k, v in dict(gw.PORTS, health=8081).items()],
                           readinessProbe=dict(httpGet=dict(path='/readyz', port='health')))]
        template = dict(metadata=dict(labels=deepcopy(labels)), spec=dict(serviceAccountName=self.name,
                                                                          containers=containers))
        self.elf = 'e' * 64
        self.gateway = dict(enabled=True, tlsSecret='tls-gateway', agentNamespace='agents-east',
                            agentServiceAccount='cloud-worker')
        env = {'NEON_KUBE_NAMESPACE': self.ns, 'NEON_DSGA_GATEWAY_BIND': ':8444',
               'NEON_DSGA_AGENT_NAMESPACE': 'agents-east', 'NEON_DSGA_AGENT_SERVICE_ACCOUNT': 'cloud-worker',
               'NEON_DSGA_GATEWAY_CERT_FILE': '/etc/neon-dsga/gateway/tls.crt',
               'NEON_DSGA_GATEWAY_KEY_FILE': '/etc/neon-dsga/gateway/tls.key'}
        containers[0].update(env=[dict(name=k, value=v) for k, v in env.items()], volumeMounts=[
            dict(name='dsga-dedicated-tls', mountPath='/etc/neon-dsga/gateway', readOnly=True)])
        template['spec']['volumes'] = [dict(name='dsga-dedicated-tls', secret=dict(
            secretName='tls-gateway', items=[dict(key=k, path=k) for k in ('tls.crt', 'tls.key')]))]
        template['metadata']['annotations'] = {'neon-control/binary-sha256': self.elf}
        dep = self.row('apps/v1', 'Deployment', self.name, dict(
            replicas=1, selector=dict(matchLabels=deepcopy(old)), template=template,
            strategy=dict(type='RollingUpdate', rollingUpdate=dict(maxSurge=1, maxUnavailable=0))))
        dep['status'] = dict(observedGeneration=4, replicas=1, updatedReplicas=1, readyReplicas=1, availableReplicas=1)
        ports = [dict(name=k, port=v) for k, v in gw.PORTS.items()]
        svc = self.row('v1', 'Service', self.name, dict(
            type='ClusterIP', clusterIP='192.0.2.1', selector=deepcopy(old),
            ports=[dict(p, targetPort=p['name']) for p in ports]))
        rs = self.row('apps/v1', 'ReplicaSet', 'new' if dual else 'initial', deepcopy(dep['spec']), dep)
        rs['status'] = deepcopy(dep['status'])
        pod = self.row('v1', 'Pod', 'after' if dual else 'before', dict(deepcopy(template['spec']), nodeName='worker'), rs)
        pod['metadata']['labels'] = deepcopy(labels)
        pod['metadata']['annotations'].update(template['metadata']['annotations'])
        pod['status'] = dict(phase='Running', conditions=[dict(type='Ready', status='True')],
                             podIPs=[dict(ip='192.0.2.2')], containerStatuses=[dict(
                                 name='gateway', ready=True, imageID=self.image, containerID='runtime://bound',
                                 state=dict(running=dict(startedAt='2020-01-01T00:00:00Z')))])
        sl = self.row('discovery.k8s.io/v1', 'EndpointSlice', 'gateway-ports', parent=svc)
        sl['metadata']['labels']['kubernetes.io/service-name'] = self.name
        sl.update(ports=ports, endpoints=[dict(
            conditions=dict(ready=True, serving=True), addresses=['192.0.2.2'],
            targetRef=dict(kind='Pod', namespace=self.ns, uid=pod['metadata']['uid'], name=pod['metadata']['name']))])
        live = {k: dict(metadata=dict(resourceVersion='345'), items=[obj]) for k, obj in (
            ('services', svc), ('deployments', dep), ('replicaSets', rs), ('pods', pod), ('endpointSlices', sl))}
        live.update(clusterUID='cluster', namespaceUID='namespace',
                    history=self.history_rows(revision))
        docs = [dict(kind=obj['kind'], apiVersion=obj['apiVersion'], metadata=dict(name=self.name),
                     spec=deepcopy(obj['spec'])) for obj in (dep, svc)]
        del docs[1]['spec']['clusterIP']
        docs.append(dict(apiVersion='v1', kind='ServiceAccount', metadata=dict(name=self.name)))
        return self.rolled(live, int(dual)), docs

    @staticmethod
    def manifest(docs):
        return '\n---\n'.join(json.dumps(doc) for doc in docs)

    def setUp(self):
        self.live, self.docs = self.snapshot(False, 7)
        self.next, self.changed = self.snapshot(True, 8)
        self.values = dict(image=dict(reference=self.image), dsga=deepcopy(self.gateway),
                           runtime=dict(mode='image', binarySha256=self.elf))
        dep = self.live['deployments']['items'][0]
        svc = self.live['services']['items'][0]
        self.original = self.manifest(self.docs)
        self.target = self.manifest(self.changed)
        self.lock = dict(
            release=self.name, namespace=self.ns, clusterUID='cluster', namespaceUID='namespace', revision=7,
            uids={obj['kind']: obj['metadata']['uid'] for obj in (dep, svc)}, image=self.image,
            manifestSHA256=gw.manifest_digest(self.original, self.ns), valuesSHA256=gw.digest(self.values),
            deploymentSpecSHA256=gw.digest(dep['spec']), serviceSpecSHA256=gw.digest(svc['spec']),
            historySHA256=gw.digest(self.live['history']), chartSHA256=next(iter(gw.ORIGINALS)))
        self.plan = self.make(self.original)

    def make(self, rendered):
        return gw._plan(self.name, self.ns, 7, self.values, self.original, rendered, self.live, self.lock)

    def test_single_line_only_and_unknown_source_refused(self):
        anchor = b'      labels: {app.kubernetes.io/name: {{ $name }}}\n'
        source = b'before\n' + anchor + b'after\n'
        updated = gw._label_template(source)
        self.assertEqual(updated.splitlines()[::2], [b'before', b'after'])
        self.assertEqual(updated.count(b'app.kubernetes.io/'), 3)
        self.assertRaises(ValueError, gw._label_template, anchor * 2)
        self.assertRaises(ValueError, gw._label_template, updated)
        self.assertRaises(ValueError, gw.prepare, self.name, self.ns, 7, self.values, self.original,
                          self.original, {gw.TEMPLATE: source}, self.live, lock=self.lock)

    def test_unchanged_original_and_complete_rollout(self):
        self.assertEqual(self.make(self.manifest(self.docs[::-1])), self.plan)
        gw.verify_original(self.plan, self.values, self.original, self.live)
        self.assertEqual(self.plan['manifestSHA256'], gw.manifest_digest(self.target, self.ns))
        route = gw.verify_transition(self.plan, 8, self.values, self.target, self.next)
        self.assertNotEqual(route['routeSHA256'], self.plan['originalRouteSHA256'])
        self.assertEqual(self.lock['manifestSHA256'], gw.manifest_digest(self.original, self.ns))
        self.assertEqual(self.docs[1:], self.changed[1:])

    def test_manifest_value_and_template_drift_refused(self):
        self.assertRaises(ValueError, self.make, self.target)
        self.assertRaises(ValueError, self.make, self.manifest(self.docs * 2))
        self.assertRaises(ValueError, self.make, 'kind: Service\nkind: Deployment\n')
        chart = {gw.TEMPLATE: b'reviewed'}
        plan = dict(self.plan, chartSHA256=gw.chart_digest(chart))
        gw.verify_preview(plan, self.values, self.target, chart)
        self.assertRaises(ValueError, gw.verify_preview, plan, self.values, self.target, {})
        self.assertRaises(ValueError, gw.verify_preview, plan, dict(self.values, other=True), self.target, chart)
        for key, value in [('image', self.image.replace('a' * 64, 'b' * 64)), ('identity', 'other')]:
            self.assertRaises(ValueError, gw.verify_preview, plan, self.values,
                              self.target.replace(self.image if key == 'image' else self.name, value), chart)
        self.changed[-1]['metadata']['annotations'] = {'changed': 'yes'}
        self.assertRaises(ValueError, gw.verify_preview, plan, self.values, self.manifest(self.changed), chart)

    def test_live_ownership_coverage_and_readiness_required(self):
        for key, mutate in (
            ('deployments', lambda r: r['metadata'].update(uid='another')),
            ('services', lambda r: r['metadata']['annotations'].update({'meta.helm.sh/release-namespace': 'other'})),
            ('services', lambda r: r['spec'].update(selector=gw._labels(self.name)[1])),
            ('deployments', lambda r: r['spec']['strategy']['rollingUpdate'].update(maxUnavailable=1)),
            ('deployments', lambda r: r['status'].update(availableReplicas=0)),
            ('replicaSets', lambda r: r['metadata']['ownerReferences'][0].update(uid='new-owner')),
            ('pods', lambda r: r['metadata']['labels'].pop(gw.APP + 'instance')),
            ('pods', lambda r: r['spec']['containers'][0]['ports'][0].update(containerPort=9000)),
            ('pods', lambda r: r['status']['containerStatuses'][0].update(imageID='wrong')),
            ('pods', lambda r: r['status']['conditions'][0].update(status='False')),
            ('endpointSlices', lambda r: r['endpoints'].clear()),
            ('endpointSlices', lambda r: r['endpoints'][0]['conditions'].update(terminating=True)),
            ('endpointSlices', lambda r: r['endpoints'][0]['targetRef'].update(uid='another')),
            ('endpointSlices', lambda r: r['ports'].pop()),
        ):
            with self.subTest(key=key):
                live = deepcopy(self.next)
                mutate(live[key]['items'][0])
                self.assertRaises(ValueError, gw.verify_transition, self.plan, 8, self.values, self.target, live)
        self.assertRaises(ValueError, gw.verify_transition, self.plan, 9, self.values, self.target, self.next)
        self.next['pods']['metadata']['continue'] = 'unfinished'
        self.assertRaises(ValueError, gw.verify_transition, self.plan, 8, self.values, self.target, self.next)

    def test_foreign_current_or_future_routes_refused(self):
        target = gw._labels(self.name)[1]
        for kind, obj in (
            ('services', self.row('v1', 'Service', 'other', dict(selector=target))),
            ('deployments', self.row('apps/v1', 'Deployment', 'other', dict(selector=dict(
                matchExpressions=[dict(key=gw.APP + 'instance', operator='In', values=[self.name])])))),
            ('pods', self.row('v1', 'Pod', 'other')),
        ):
            live = deepcopy(self.live)
            obj['metadata']['labels'] = target
            live[kind]['items'].append(obj)
            self.assertRaises(ValueError, gw.verify_original, self.plan, self.values, self.original, live)
        self.live['pods']['items'][0]['status']['containerStatuses'][0]['containerID'] = 'runtime://new-instance'
        self.assertRaises(ValueError, gw.verify_original, self.plan, self.values, self.original, self.live)

    def labels_receipt(self):
        return gw.verify_transition(self.plan, 8, self.values, self.target, self.next)

    def selector_receipt(self):
        live, manifest = self.switched()
        return gw.verify_selector(self.plan, 9, self.values, manifest, live, confirmed=self.labels_receipt())

    def test_rollback_preserves_route_and_cannot_skip_a_stage(self):
        live, manifest = self.switched()
        point = self.selector_receipt()
        kwargs = dict(confirmed=point, target_values=self.values, target_manifest=self.target)
        for rev in (7, 9):
            self.assertRaises(ValueError, gw.prepare_rollback, self.plan, self.values, manifest, live,
                              target_revision=rev, **kwargs)
        intent = gw.prepare_rollback(self.plan, self.values, manifest, live, target_revision=8, **kwargs)
        result = deepcopy(self.next)
        result['history'] = self.history_rows(10, 8)
        gw.verify_rollback(self.plan, intent, 10, self.values, self.target, result)
        result['pods']['items'][0]['status']['containerStatuses'][0]['containerID'] = 'other'
        self.assertRaises(ValueError, gw.verify_rollback, self.plan, intent, 10, self.values, self.target, result)
        live['history'][-2]['description'] = 'replaced'
        self.assertRaises(ValueError, gw.prepare_rollback, self.plan, self.values, manifest, live,
                          target_revision=8, **kwargs)

    def test_second_rollback_requires_the_confirmed_intermediate_stage(self):
        live, manifest = self.switched()
        intent = gw.prepare_rollback(self.plan, self.values, manifest, live, confirmed=self.selector_receipt(),
                                     target_revision=8, target_values=self.values, target_manifest=self.target)
        self.next['history'] = self.history_rows(10, 8)
        labels = gw.verify_rollback(self.plan, intent, 10, self.values, self.target, self.next)
        intent = gw.prepare_rollback(self.plan, self.values, self.target, self.next, confirmed=labels,
                                     target_revision=7, target_values=self.values, target_manifest=self.original)
        self.rolled(self.live, 2)
        self.live['history'] = self.history_rows(11, 8, 7)
        gw.verify_rollback(self.plan, intent, 11, self.values, self.original, self.live)
        self.live['history'] = self.live['history'][-2:]
        self.assertRaises(ValueError, gw.verify_rollback, self.plan, intent, 11, self.values, self.original, self.live)

    def switched(self):
        live, docs = self.snapshot(True, 9)
        selector = gw._labels(self.name)[1]
        live['services']['items'][0]['spec']['selector'] = dict(selector)
        docs[1]['spec']['selector'] = dict(selector)
        return live, self.manifest(docs)

    def test_selector_changes_only_service_with_stable_route(self):
        anchor = b'  selector: {app.kubernetes.io/name: {{ $name }}}\n'
        dual = {gw.TEMPLATE: b'before\n' + anchor + b'after\n'}
        routed = gw._selector_chart(dual)
        self.assertEqual(routed[gw.TEMPLATE].splitlines()[::2], [b'before', b'after'])
        self.assertRaises(ValueError, gw._selector_template, anchor * 2)
        self.assertRaises(ValueError, gw._selector_template, routed[gw.TEMPLATE])
        self.plan['chartSHA256'] = gw.chart_digest(dual)
        self.plan['selector']['chartSHA256'] = gw.chart_digest(routed)
        previous = gw.verify_transition(self.plan, 8, self.values, self.target, self.next)
        self.assertEqual(gw.prepare_selector(self.plan, dual, self.values, self.target, self.next,
                                            confirmed=previous), routed)
        live, manifest = self.switched()
        gw.verify_selector_preview(self.plan, self.values, manifest, routed)
        self.assertEqual(gw.verify_selector(self.plan, 9, self.values, manifest, live,
                                            confirmed=previous)['routeSHA256'], previous['routeSHA256'])
        self.assertRaises(ValueError, gw.verify_selector_preview, self.plan, self.values, self.target, routed)
        self.assertRaises(ValueError, gw.verify_selector_preview, self.plan, self.values, manifest, dual)

    def test_selector_cannot_skip_rollout_or_change_backends(self):
        previous = gw.verify_transition(self.plan, 8, self.values, self.target, self.next)
        live, manifest = self.switched()
        for revision in (8, 10):
            self.assertRaises(ValueError, gw.verify_selector, self.plan, revision, self.values, manifest, live,
                              confirmed=previous)
        for field in ('clusterIP', 'selector'):
            changed = deepcopy(live)
            changed['services']['items'][0]['spec'][field] = '192.0.2.5' if field == 'clusterIP' else gw._labels(self.name)[0]
            self.assertRaises(ValueError, gw.verify_selector, self.plan, 9, self.values, manifest, changed,
                              confirmed=previous)
        live['pods']['items'][0]['status']['containerStatuses'][0]['containerID'] = 'runtime://other'
        self.assertRaises(ValueError, gw.verify_selector, self.plan, 9, self.values, manifest, live,
                          confirmed=previous)

    def rolled(self, live, step):
        dep = live['deployments']['items'][0]
        rs = live['replicaSets']['items'][0]
        pod = live['pods']['items'][0]
        dep['metadata']['generation'] = dep['status']['observedGeneration'] = 3 + step
        for obj in (dep, rs):
            obj['metadata']['annotations']['deployment.kubernetes.io/revision'] = str(5 + step)
        endpoint = live['endpointSlices']['items'][0]['endpoints'][0]
        endpoint['targetRef']['uid'] = pod['metadata']['uid'] = 'pod-' + str(step)
        pod['status']['containerStatuses'][0]['containerID'] = 'runtime://phase-' + str(step)
        return live

    def test_label_rollout_does_not_accept_old_or_mutated_workloads(self):
        for field in ('generation', 'container', 'tls', 'environment'):
            sample = deepcopy(self.next)
            pod = sample['pods']['items'][0]
            if field == 'generation':
                self.rolled(sample, 0)
            elif field == 'container':
                pod['status']['containerStatuses'][0]['containerID'] = 'runtime://phase-0'
            elif field == 'tls':
                pod['spec']['volumes'][0]['secret']['secretName'] = 'wrong'
            else:
                pod['spec']['containers'][0]['env'][2]['value'] = 'wrong'
            self.assertRaises(ValueError, gw.verify_transition, self.plan, 8, self.values, self.target, sample)

    def binary_example(self):
        selector, manifest = self.switched()
        plan = self.plan
        plan['selector']['chartSHA256'] = 'd' * 64
        chart = {gw.TEMPLATE: b'approved'}
        ref = self.image.replace('a' * 64, 'b' * 64)
        artifact = dict(image=ref, elfSHA256='c' * 64, chartSHA256=gw.chart_digest(chart))
        updated, binary = gw.prepare_binary(plan, self.values, manifest, selector, confirmed=self.selector_receipt(),
                                            artifact=artifact, chart=chart)
        self.assertEqual(self.values['image']['reference'], self.image)
        self.assertEqual(updated['runtime']['binarySha256'], 'c' * 64)
        live = deepcopy(selector)
        live['history'] = self.history_rows(10)
        dep = live['deployments']['items'][0]
        rs = live['replicaSets']['items'][0]
        pod = live['pods']['items'][0]
        dep['metadata']['generation'] = dep['status']['observedGeneration'] = 5
        for row in (dep, rs):
            row['metadata']['annotations']['deployment.kubernetes.io/revision'] = '7'
        rs['metadata']['uid'] = pod['metadata']['ownerReferences'][0]['uid'] = 'rolled-rs'
        pod['metadata']['uid'] = live['endpointSlices']['items'][0]['endpoints'][0]['targetRef']['uid'] = 'rolled-pod'
        pod['status']['containerStatuses'][0].update(imageID=ref, containerID='runtime://rolled')
        docs = deepcopy(self.changed)
        docs[1]['spec']['selector'] = gw._labels(self.name)[1]
        for template in (dep['spec']['template'], rs['spec']['template'], pod, docs[0]['spec']['template']):
            template['metadata']['annotations']['neon-control/binary-sha256'] = 'c' * 64
            container = template['spec']['containers'][0]
            container['image'] = ref
            container['env'].insert(0, dict(name='NEON_COMPUTE_GATEWAY_SERVICE', value=self.name))
        return binary, chart, updated, self.manifest(docs), live

    def test_binary_preserves_sparse_user_values_and_checks_actual_bindings(self):
        del self.values['runtime']
        for key in ('agentNamespace', 'agentServiceAccount'):
            del self.values['dsga'][key]
        original = deepcopy(self.values)
        self.lock['valuesSHA256'] = gw.digest(self.values)
        self.plan = self.make(self.original)
        binary, chart, values, manifest, live = self.binary_example()
        self.assertEqual(self.values, original)
        self.assertEqual(values['dsga'], original['dsga'])
        self.assertEqual(values['runtime'], {'binarySha256': 'c' * 64})
        self.assertEqual(binary['environment']['NEON_DSGA_AGENT_NAMESPACE'], 'agents-east')
        gw.verify_binary_preview(self.plan, binary, values, manifest, chart)
        gw.verify_binary(self.plan, binary, 10, values, manifest, live)
        self.values['dsga']['agentNamespace'] = 'unapproved'
        self.lock['valuesSHA256'] = gw.digest(self.values)
        self.plan = self.make(self.original)
        self.assertRaises(ValueError, self.binary_example)

    def test_binary_accepts_only_the_exact_render_and_artifacts(self):
        binary, chart, values, manifest, live = self.binary_example()
        gw.verify_binary_preview(self.plan, binary, values, manifest, chart)
        point = gw.verify_binary(self.plan, binary, 10, values, manifest, live)
        self.assertEqual(point['stage'], 3)
        for changed in (manifest.replace('tls-gateway', 'tls-other'), manifest.replace('agents-east', 'elsewhere'),
                        manifest.replace('ServiceAccount', 'Secret')):
            self.assertRaises(ValueError, gw.verify_binary_preview, self.plan, binary, values, changed, chart)
        self.assertRaises(ValueError, gw.verify_binary_preview, self.plan, binary, values, manifest, {})
        self.assertRaises(ValueError, gw.verify_binary, self.plan, binary, 10, self.values, manifest, live)
        self.assertRaises(ValueError, gw.verify_binary, self.plan, binary, 11, values, manifest, live)

    def test_binary_checks_all_running_bindings_and_ownership(self):
        binary, _, values, manifest, live = self.binary_example()
        for mutate in (
            lambda pod: pod['metadata']['annotations'].update({'neon-control/binary-sha256': self.elf}),
            lambda pod: pod['spec']['containers'][0]['env'][0].update(value='other'),
            lambda pod: pod['spec']['containers'][0].update(envFrom=[{}]),
            lambda pod: pod['spec']['volumes'][0]['secret'].update(secretName='other'),
            lambda pod: pod['spec']['containers'][0]['volumeMounts'][0].update(subPath='a'),
            lambda pod: pod['status']['containerStatuses'][0].update(imageID=self.image),
            lambda pod: pod['spec']['containers'][0].update(image=self.image),
        ):
            bad = deepcopy(live)
            mutate(bad['pods']['items'][0])
            self.assertRaises(ValueError, gw.verify_binary, self.plan, binary, 10, values, manifest, bad)
        live['replicaSets']['items'][0]['spec']['template']['spec']['containers'][0]['env'].pop(0)
        self.assertRaises(ValueError, gw.verify_binary, self.plan, binary, 10, values, manifest, live)

    def test_binary_rollback_retains_selector_before_unwinding_both_earlier_steps(self):
        binary, _, values, manifest, live = self.binary_example()
        point = gw.verify_binary(self.plan, binary, 10, values, manifest, live)
        same, selected = self.switched()
        targets = []
        for number, target, current, rendered in (
                (11, 9, same, selected), (12, 8, self.next, self.target), (13, 7, self.live, self.original)):
            params = dict(confirmed=point, target_values=self.values, target_manifest=rendered, binary=binary)
            self.assertRaises(ValueError, gw.prepare_rollback, self.plan, values, manifest, live,
                              target_revision=target - 1, **params)
            intent = gw.prepare_rollback(self.plan, values, manifest, live, target_revision=target, **params)
            targets.append(target)
            current['history'] = self.history_rows(number, *targets)
            if target == 9:
                self.assertRaises(ValueError, gw.verify_rollback, self.plan, intent, number, self.values,
                                  rendered, current)
            self.rolled(current, 3 if target > 7 else 4)
            if target == 9:
                stale = deepcopy(current)
                stale['pods']['items'][0]['spec']['volumes'][0]['secret']['secretName'] = 'other'
                self.assertRaises(ValueError, gw.verify_rollback, self.plan, intent, number, self.values,
                                  rendered, stale)
            point = gw.verify_rollback(self.plan, intent, number, self.values, rendered, current)
            self.assertEqual(point['stage'], target - 7)
            binary, live, values, manifest = None, current, self.values, rendered

    def test_rollback_cannot_use_a_stale_preflight_or_retarget_previous_content(self):
        binary, _, values, manifest, live = self.binary_example()
        point = gw.verify_binary(self.plan, binary, 10, values, manifest, live)
        _, selected = self.switched()
        params = dict(target_revision=9, confirmed=point, target_values=self.values, binary=binary)
        self.assertRaises(ValueError, gw.prepare_rollback, self.plan, values, manifest, live,
                          target_manifest=self.target, **params)
        live['pods']['items'][0]['status']['containerStatuses'][0]['containerID'] = 'runtime://unexpected'
        self.assertRaises(ValueError, gw.prepare_rollback, self.plan, values, manifest, live,
                          target_manifest=selected, **params)

    def history_rows(self, revision, *targets):
        # Ordered Helm JSON entries. Extra fields are covered by the raw digest.
        rows = [dict(revision=i, chart=gw.CHART, app_version='0.3.0',
                     status='deployed' if i == revision else 'superseded',
                     description='Install complete' if i == 1 else 'Upgrade complete')
                for i in range(1, revision + 1)]
        for offset, target in enumerate(reversed(targets), 1):
            rows[-offset]['description'] = 'Rollback to ' + str(target)
        return rows

    def test_history_preserves_raw_original_and_one_append(self):
        original = self.history_rows(3)
        original[0].update(revision='1', updated='2025-01-01T00:00:00Z')
        original[1].update(status='failed', description='Earlier upgrade failed')
        previous = gw._history(dict(history=original), 3)
        self.assertEqual(previous, gw.digest(original))
        rows = self.history_rows(4)
        rows[:2] = deepcopy(original[:2])
        rows[-1]['revision'] = '4'
        frozen = deepcopy(rows)
        self.assertEqual(gw._history(dict(history=rows), 4, previous=previous), gw.digest(frozen))
        self.assertEqual(rows, frozen)
        for index, field, value in ((0, 'revision', 1), (0, 'updated', 'changed'),
                                    (1, 'status', 'superseded'), (2, 'description', 'replaced')):
            changed = deepcopy(rows)
            changed[index][field] = value
            self.assertRaises(ValueError, gw._history, dict(history=changed), 4, previous=previous)

    def test_history_rejects_incomplete_or_unsettled_original(self):
        rows = self.history_rows(3)
        for invalid in ([], rows[1:], rows[:1] + rows[2:], [rows[1], rows[0], rows[2]],
                        [rows[0], rows[0], rows[2]], [rows[0], dict(rows[1], revision='02'), rows[2]],
                        [dict(rows[0], revision=True), *rows[1:]], [rows[0], dict(rows[1], status='deployed'), rows[2]],
                        [*rows[:2], dict(rows[-1], chart='other')], [*rows[:2], dict(rows[-1], status='failed')]):
            self.assertRaises(ValueError, gw._history, dict(history=invalid), 3)
        self.assertRaises(ValueError, gw._history, dict(history=rows), True)

    def test_history_rejects_hidden_steps_or_wrong_operation(self):
        previous = gw.digest(self.history_rows(3))
        rows = self.history_rows(4)
        for field, value in (('description', 'Rollback to 2'), ('description', 'Upgrade failed'),
                             ('status', 'pending-upgrade'), ('status', 'failed'), ('chart', 'other')):
            bad = rows[:-1] + [dict(rows[-1], **{field: value})]
            self.assertRaises(ValueError, gw._history, dict(history=bad), 4, previous=previous)
        for status in ('failed', 'superseded'):
            extra = self.history_rows(5)
            extra[-2]['status'] = status
            self.assertRaises(ValueError, gw._history, dict(history=extra), 5, previous=previous)
        self.assertRaises(ValueError, gw._history, dict(history=rows), 4, previous=previous, rollback_to=2)
        self.assertRaises(ValueError, gw._history, dict(history=self.history_rows(4, 2)), 4, rollback_to=2)

    def test_history_binds_each_rollback_through_the_original(self):
        previous = gw._history(dict(history=self.history_rows(3)), 3)
        for revision in (4, 5, 6):
            previous = gw._history(dict(history=self.history_rows(revision)), revision, previous=previous)
        targets = []
        for revision, target in ((7, 5), (8, 4), (9, 3)):
            targets.append(target)
            rows = self.history_rows(revision, *targets)
            for wrong in (None, True, 0, target - 1, revision - 1):
                self.assertRaises(ValueError, gw._history, dict(history=rows), revision,
                                  previous=previous, rollback_to=wrong)
            changed = rows[:-1] + [dict(rows[-1], app_version='different')]
            self.assertRaises(ValueError, gw._history, dict(history=changed), revision,
                              previous=previous, rollback_to=target)
            previous = gw._history(dict(history=rows), revision, previous=previous, rollback_to=target)
            self.assertEqual(previous, gw.digest(rows))
        # A matching supplied prefix alone cannot turn a failed or unrelated
        # step into a valid reverse sequence.
        for index, field, value in ((4, 'status', 'failed'), (5, 'description', 'Rollback to 4'),
                                    (6, 'description', 'Rollback to 3')):
            changed = deepcopy(rows)
            changed[index][field] = value
            prefix = changed[:-2] + [dict(changed[-2], status='deployed')]
            self.assertRaises(ValueError, gw._history, dict(history=changed), 9,
                              previous=gw.digest(prefix), rollback_to=3)
