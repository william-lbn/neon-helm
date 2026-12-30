"""Verify and prepare a staged gateway upgrade and its rollback. No I/O or cluster mutations.

Use the independently recorded original release lock, never one derived from the
candidate. Read the complete namespace lists again under the release lock before
apply. Retain the original revision and the approved plan for rollback.
"""
from copy import deepcopy
from hashlib import sha256
import json
import re

import yaml


APP = 'app.kubernetes.io/'
CHART = 'compute-management-gateway-0.1.32'
TEMPLATE = 'templates/gateway.yaml'
# Ordered by source change. The same chart version spans three distinct packages.
ORIGINALS = {
    'a0fc4dea1c69042b61199798862d20560851ccdb001f613165bf807bf07f08d0': '1b474cfb7710a68cab2a0de1df591831a23ff5ad',
    '9265ac211abbf11da3ff79500fa27ff3d515ae4f9187da735be95c0aae92d423': '023fe3abd2d7ae34d826223cacff32c9f7ed4f09',
    'e7ee6991083c36880c6c2f10c5b4db9e6d2da8cb377497552cbf041d1d10ddd2': '9fd6ef1e10c64ffd2996b95783004649cf8e1c86',
}
PORTS = {'management-tls': 8443, 'dsga-tls': 8444}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(value):
    raw = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    return sha256(raw).hexdigest()


def chart_digest(files):
    return digest({name: sha256(data).hexdigest() for name, data in files.items()})


def _label_template(source):
    old = b'      labels: {app.kubernetes.io/name: {{ $name }}}\n'
    new = (b'      labels: {app.kubernetes.io/name: {{ $name }}, '
           b'app.kubernetes.io/component: compute-management-gateway, app.kubernetes.io/instance: {{ $name }}}\n')
    require(source.count(old) == 1, 'Expected one original gateway Pod label line')
    return source.replace(old, new)


def _chart(files, expected):
    require(chart_digest(files) == expected and expected in ORIGINALS, 'Unknown or changed original gateway chart')
    return {**files, TEMPLATE: _label_template(files[TEMPLATE])}


def _selector_template(source):
    # Newer binaries enforce their own selector in /readyz. Keep this change
    # separate so the binary can roll back while the new selector is still live.
    old = b'  selector: {app.kubernetes.io/name: {{ $name }}}\n'
    new = (b'  selector: {app.kubernetes.io/component: compute-management-gateway, '
           b'app.kubernetes.io/instance: {{ $name }}}\n')
    require(source.count(old) == 1, 'Expected one original gateway Service selector')
    return source.replace(old, new)


def _selector_chart(dual):
    return {**dual, TEMPLATE: _selector_template(dual[TEMPLATE])}


class _Loader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        require(not self.check_event(yaml.AliasEvent), 'Unexpected manifest alias')
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(key, deep=True) for key, _ in node.value]
        require(all(type(k) is str for k in keys) and len(keys) == len(set(keys)), 'Ambiguous manifest keys')
        return super().construct_mapping(node, deep)


def _objects(manifest, ns):
    docs = {}
    for obj in yaml.load_all(manifest, Loader=_Loader):
        if obj is None:
            continue
        meta = obj['metadata']
        key = obj['apiVersion'], obj['kind'], meta.get('namespace', ns), meta['name']
        require(key not in docs and 'helm.sh/hook' not in (meta.get('annotations') or {}),
                'Duplicate or hooked gateway object')
        docs[key] = obj
    require(docs, 'Empty gateway release')
    return docs


def _manifest_digest(docs):
    return digest([docs[key] for key in sorted(docs)])


def manifest_digest(manifest, namespace):
    return _manifest_digest(_objects(manifest, namespace))


def _labels(release):
    old = {APP + 'name': release}
    target = {APP + 'component': 'compute-management-gateway', APP + 'instance': release}
    return old, target, {**old, **target}


def _ports(rows, service=False):
    require(len(rows) == len(PORTS) and {r['name']: r['port'] for r in rows} == PORTS
            and all(r.get('protocol', 'TCP') == 'TCP' and (not service or r['targetPort'] == r['name'])
                    for r in rows), 'Gateway listener changed')


def _workload(spec, release, image):
    containers = spec['containers']
    require(len(containers) == 1 and not spec.get('initContainers') and not spec.get('ephemeralContainers')
            and spec['serviceAccountName'] == release, 'Gateway workload identity changed')
    c = containers[0]
    get = c['readinessProbe']['httpGet']
    rows = c['ports']
    require(len(rows) == 3 and all(row.get('protocol', 'TCP') == 'TCP' for row in rows)
            and {row['name']: row['containerPort'] for row in rows} == dict(PORTS, health=8081),
            'Gateway workload listener changed')
    require(c['name'] == 'gateway' and c['image'] == image and not c.get('args')
            and c['command'] == ['/opt/neon-control/compute-gateway']
            and get['path'] == '/readyz' and get['port'] == 'health' and get.get('scheme', 'HTTP') == 'HTTP'
            and not get.get('host') and not get.get('httpHeaders'), 'Gateway program or readiness changed')
    require(not any('/opt/neon-control/compute-gateway'.startswith(m['mountPath'].rstrip('/') + '/')
                    or m['mountPath'].rstrip('/') == '/opt/neon-control/compute-gateway'
                    for m in c.get('volumeMounts', [])), 'Gateway program is covered')


def _shape(dep, svc, release, image, labels, *, switched=False):
    old, target, both = _labels(release)
    require(not switched or labels == both, 'Cannot route before the dual-label rollout')
    require(dep['selector'] == {'matchLabels': old} and svc['selector'] == (target if switched else old)
            and dep['template']['metadata']['labels'] == labels and svc['type'] == 'ClusterIP'
            and not any(svc.get(k) for k in ('externalName', 'externalIPs', 'publishNotReadyAddresses'))
            and not dep.get('paused') and type(dep['replicas']) is int and dep['replicas'] > 0
            and digest(dep['strategy']) == digest({'type': 'RollingUpdate', 'rollingUpdate': {
                'maxSurge': 1, 'maxUnavailable': 0}}), 'Unsafe gateway selector, strategy or service')
    _ports(svc['ports'], True)
    _workload(dep['template']['spec'], release, image)


def _expect_original(original, actual):
    # Only the API server adds defaults. Its entire resulting spec is separately
    # frozen, including any fields not present in the original Helm manifest.
    if isinstance(original, dict):
        require(isinstance(actual, dict) and original.keys() <= actual.keys(), 'Missing live gateway field')
        for key, value in original.items():
            _expect_original(value, actual[key])
    elif isinstance(original, list):
        require(isinstance(actual, list) and len(original) == len(actual), 'Changed gateway list')
        for a, b in zip(original, actual):
            _expect_original(a, b)
    else:
        require(digest(original) == digest(actual), 'Changed gateway field')


def _one(rows):
    require(len(rows) == 1, 'Expected one original gateway object')
    return rows[0]


def _owner(obj, parent):
    refs = [r for r in obj['metadata'].get('ownerReferences', []) if r.get('controller') is True]
    p = parent['metadata']
    return len(refs) == 1 and all(refs[0].get(k) == v for k, v in {
        'kind': parent['kind'], 'apiVersion': parent['apiVersion'], 'name': p['name'], 'uid': p['uid']}.items())


def _owned(row, lock):
    m = row['metadata']
    a = m['annotations']
    require(m['name'] == lock['release'] and m['namespace'] == lock['namespace'] and not m.get('ownerReferences')
            and m['uid'] and m['uid'] == lock['uids'][row['kind']] and not m.get('deletionTimestamp')
            and m['labels'].get(APP + 'managed-by') == 'Helm'
            and a.get('meta.helm.sh/release-name') == lock['release']
            and a.get('meta.helm.sh/release-namespace') == lock['namespace'], 'Gateway UID or Helm owner changed')


def _settled(obj, count):
    z, m = obj['status'], obj['metadata']
    fields = ['replicas', 'readyReplicas', 'availableReplicas']
    if obj['kind'] == 'Deployment':
        fields.append('updatedReplicas')
    require(not m.get('deletionTimestamp') and m['generation'] == z['observedGeneration'] > 0
            and obj['spec']['replicas'] == count and all(z.get(k) == count for k in fields)
            and not z.get('unavailableReplicas') and not z.get('terminatingReplicas'),
            'Gateway rollout not fully observed, ready and available')
    revision = m['annotations']['deployment.kubernetes.io/revision']
    require(re.fullmatch('[1-9][0-9]*', revision), 'Missing gateway rollout revision')
    return revision


def _match(selector, labels):
    return bool(selector) and all(labels.get(k) == v for k, v in selector.items())


def _selects(selector, labels):
    require(selector and set(selector) <= {'matchLabels', 'matchExpressions'}, 'Unrecognized controller selector')
    terms = [labels.get(k) == v for k, v in selector.get('matchLabels', {}).items()]
    for expr in selector.get('matchExpressions', []):
        k, op, values = expr['key'], expr['operator'], expr.get('values', [])
        require(op in ('In', 'NotIn', 'Exists', 'DoesNotExist'), 'Unknown selector expression')
        terms.append({'In': labels.get(k) in values, 'NotIn': labels.get(k) not in values,
                      'Exists': k in labels, 'DoesNotExist': k not in labels}[op])
    return all(terms)


def _rows(live, key, version, kind, namespace):
    batch = live[key]
    items = batch['items']
    require(batch['metadata'].get('resourceVersion') and not batch['metadata'].get('continue')
            and type(items) is list and all(v['apiVersion'] == version and v['kind'] == kind
                and v['metadata']['namespace'] == namespace and v['metadata']['uid'] for v in items)
            and len({v['metadata']['uid'] for v in items}) == len(items)
            and len({v['metadata']['name'] for v in items}) == len(items), 'Incomplete gateway inventory')
    return items


def _backend(pod, rs, labels, lock):
    m, spec, z = pod['metadata'], pod['spec'], pod['status']
    require(not m.get('deletionTimestamp') and _owner(pod, rs) and _match(labels, m['labels'])
            and _selects(rs['spec']['selector'], m['labels']) and spec['nodeName'] and z['phase'] == 'Running'
            and _one([c for c in z['conditions'] if c['type'] == 'Ready'])['status'] == 'True',
            'Gateway Pod ownership or readiness changed')
    _workload(spec, lock['release'], lock['image'])
    c = _one(z['containerStatuses'])
    require(c['name'] == 'gateway' and c['ready'] is True and c['state'].get('running') and c['containerID']
            and c['imageID'].removeprefix('docker-pullable://') == lock['image'], 'Unverified running gateway image')
    return c['containerID']


def _endpoints(slices, svc, pods):
    seen = set()
    links = []
    for sl in slices:
        m = sl['metadata']
        require(not m.get('deletionTimestamp') and _owner(sl, svc)
                and m['labels']['kubernetes.io/service-name'] == svc['metadata']['name'],
                'EndpointSlice does not belong to the original Service')
        _ports(sl['ports'])
        for endpoint in sl['endpoints']:
            ref, status = endpoint['targetRef'], endpoint['conditions']
            uid = ref['uid']
            require(uid in pods and status.get('ready') is True and not status.get('terminating')
                    and status.get('serving') is not False, 'Unexpected gateway endpoint')
            p = pods[uid]
            require(ref['kind'] == 'Pod' and ref['namespace'] == p['metadata']['namespace']
                    and ref['name'] == p['metadata']['name'] and endpoint.get('nodeName', p['spec']['nodeName']) == p['spec']['nodeName']
                    and endpoint['addresses'] and set(endpoint['addresses']) <= {r['ip'] for r in p['status']['podIPs']},
                    'Endpoint does not resolve to its ready gateway Pod')
            for address in endpoint['addresses']:
                require(address not in seen, 'Duplicate gateway endpoint address')
                seen.add(address)
                links.append((uid, m['uid'], address))
    require({link[0] for link in links} == set(pods), 'Incomplete gateway Service coverage')
    return sorted(links)


def _traffic(live, lock, dual, deployment_spec_digest, *, selector_stage=None, binary=None):
    ns, name, image = lock['namespace'], lock['release'], lock['image']
    old, target, both = _labels(name)
    labels = both if dual else old
    deps = _rows(live, 'deployments', 'apps/v1', 'Deployment', ns)
    services = _rows(live, 'services', 'v1', 'Service', ns)
    sets = _rows(live, 'replicaSets', 'apps/v1', 'ReplicaSet', ns)
    all_pods = _rows(live, 'pods', 'v1', 'Pod', ns)
    endpoints = _rows(live, 'endpointSlices', 'discovery.k8s.io/v1', 'EndpointSlice', ns)
    dep = _one([v for v in deps if v['metadata']['name'] == name])
    svc = _one([v for v in services if v['metadata']['name'] == name])
    _owned(dep, lock)
    _owned(svc, lock)
    ds, ss = dep['spec'], svc['spec']
    require(live['clusterUID'] == lock['clusterUID'] and lock['clusterUID']
            and live['namespaceUID'] == lock['namespaceUID'] and lock['namespaceUID']
            and digest(ds) == deployment_spec_digest and digest(ss) == (lock if selector_stage is None else selector_stage)['serviceSpecSHA256']
            and ss.get('clusterIP') not in ('', None, 'None'), 'Gateway cluster or live spec changed')
    _shape(ds, ss, name, image, labels, switched=selector_stage is not None)
    count = ds['replicas']
    revision = _settled(dep, count)
    own_sets = [v for v in sets if _owner(v, dep)]
    rs = _one([v for v in own_sets if v['spec']['replicas'] or v.get('status', {}).get('replicas')])
    require(_settled(rs, count) == revision and _match(labels, rs['spec']['template']['metadata']['labels']),
            'ReplicaSet does not correspond to the active rollout')
    _workload(rs['spec']['template']['spec'], name, image)
    pods = {p['metadata']['uid']: p for p in all_pods
            if any(_match(sel, p['metadata'].get('labels', {})) for sel in (old, target)) or _owner(p, rs)}
    require(len(pods) == count, 'Foreign or missing gateway Pods')
    running = {uid: _backend(p, rs, labels, lock) for uid, p in pods.items()}
    # Compare the admitted workloads with the pinned Deployment on both sides
    # of a rollout. Checking only the Deployment misses Pod-level mutations.
    template = ds['template']
    expected = binary if binary is not None else _original_identity(template, lock)
    for row in (template, rs['spec']['template'], *pods.values()):
        _identity(row, lock, expected)
    # Include automatic ReplicaSet and admission labels in addition to the Pod
    # template. The reverse check also protects rollback to the original labels.
    variants = [old, target, both]
    for pod in pods.values():
        extra = {k: v for k, v in pod['metadata']['labels'].items() if k not in both}
        variants.extend([{**extra, **old}, {**extra, **both}])
        require(all(pod['metadata']['labels'].get(k) == labels.get(k) for k in both),
                'Unexpected managed gateway label')
    for other in services:
        if other is not svc:
            require(not any(_match(other['spec'].get('selector'), v) for v in variants),
                    'Gateway labels would overlap another Service')
    for other in deps + sets:
        if other is not dep and not (other['kind'] == 'ReplicaSet' and _owner(other, dep)):
            require(not any(_selects(other['spec']['selector'], v) for v in variants),
                    'Gateway labels would overlap another controller')
    links = _endpoints(endpoints, svc, pods)
    generation = dep['metadata']['generation']
    require(type(generation) is int and len(set(running.values())) == count, 'Invalid gateway generation or runtime')
    route = dict(traffic=digest([generation, revision, rs['metadata']['uid'], running, links]),
                 generation=generation, rollout=int(revision), pods=sorted(digest(k) for k in running),
                 containers=sorted(digest(v) for v in running.values()))
    return ds, ss, route


def _history(live, revision, *, previous=None, rollback_to=None):
    """Bind one completed Helm operation to the last independently accepted history.

    Only the locked original revision may omit previous. Its caller must compare
    the returned digest with the original historySHA256 before accepting it.
    The caller also binds the approved stage, target, manifest, values and route.
    """
    rows = live.get('history') if type(live) is dict else None
    require(type(revision) is int and 0 < revision < 1000000
            and type(rows) is list and len(rows) == revision,
            'Missing or unexpected gateway Helm revisions')
    for number, row in enumerate(rows, 1):
        require(type(row) is dict and type(row.get('revision')) in (int, str)
                and str(row['revision']) == str(number) and type(row.get('chart')) is str and row['chart'],
                'Invalid or out-of-order gateway revision')
        if number < revision:
            # A failed operation can predate the original lock. No new failure
            # can join the chain because every append needs a deployed receipt.
            require(row.get('status') in ('superseded', 'failed'), 'Unsettled gateway history')
    last = rows[-1]
    require(last.get('status') == 'deployed' and last['chart'] == CHART, 'Unexpected gateway release')
    if previous is None:
        require(rollback_to is None, 'Gateway rollback requires the previous receipt')
        return digest(rows)

    require(type(previous) is str and revision > 1 and rows[-2]['status'] == 'superseded'
            and rows[-2]['chart'] == CHART, 'Missing prior deployed gateway revision')
    # Restore only the former head status on a copy. Hash every raw Helm field,
    # including updated, description, app_version and the original revision type.
    before = rows[:-1]
    before[-1] = dict(before[-1], status='deployed')
    require(digest(before) == previous, 'Prior gateway history changed or a revision was skipped')
    if rollback_to is None:
        require(last.get('description') == 'Upgrade complete', 'Expected a completed gateway upgrade')
    else:
        require(type(rollback_to) is int and 1 <= rollback_to <= revision - 2,
                'Invalid gateway rollback target')
        steps, remainder = divmod(revision - rollback_to, 2)
        require(not remainder and 1 <= steps <= 3, 'Gateway rollback skipped a stage')
        target = rows[rollback_to - 1]
        require(last.get('app_version') == target.get('app_version') and
                all(r['chart'] == CHART and r['status'] == 'superseded' for r in rows[rollback_to - 1:-1]),
                'Gateway rollback crossed an unapproved revision')
        # Each rollback reverses one completed upgrade. Check every intervening
        # operation back to the requested revision in the recorded order.
        for offset in range(steps):
            require(rows[rollback_to + offset].get('description') == 'Upgrade complete'
                    and rows[-1 - offset].get('description') == 'Rollback to ' + str(rollback_to + offset),
                    'Gateway rollback did not restore consecutive approved revisions')
    return digest(rows)


def _expected(docs, lock, dep_spec, svc_spec):
    ns, name = lock['namespace'], lock['release']
    old, _, both = _labels(name)
    dep_key = ('apps/v1', 'Deployment', ns, name)
    svc_key = ('v1', 'Service', ns, name)
    require([k for k in docs if k[1] == 'Deployment'] == [dep_key]
            and [k for k in docs if k[1] == 'Service'] == [svc_key], 'Unexpected gateway workload scope')
    dep, svc = docs[dep_key]['spec'], docs[svc_key]['spec']
    _shape(dep, svc, name, lock['image'], old)
    _expect_original(dep, dep_spec)
    _expect_original(svc, svc_spec)
    candidate = deepcopy(docs)
    changed = deepcopy(dep_spec)
    candidate[dep_key]['spec']['template']['metadata']['labels'] = both
    changed['template']['metadata']['labels'] = both
    dual_digest = _manifest_digest(candidate)
    selector = _labels(name)[1]
    candidate[svc_key]['spec']['selector'] = selector
    stage = dict(manifestSHA256=_manifest_digest(candidate),
                 serviceSpecSHA256=digest(dict(svc_spec, selector=selector)))
    return dual_digest, digest(changed), stage


def _plan(release, namespace, revision, values, manifest, rendered, live, lock):
    require((release, namespace, revision) == (lock['release'], lock['namespace'], lock['revision'])
            and type(lock['revision']) is int and type(revision) is int
            and lock['uids']['Deployment'] != lock['uids']['Service']
            and values['image']['reference'] == lock['image']
            and re.fullmatch(r'[^@\s]+@sha256:[a-f0-9]{64}', lock['image'])
            and digest(values) == lock['valuesSHA256'], 'Gateway release or original values changed')
    require(_history(live, revision) == lock['historySHA256'], 'Gateway history differs from the release lock')
    docs = _objects(manifest, namespace)
    require(_manifest_digest(docs) == manifest_digest(rendered, namespace) == lock['manifestSHA256'],
            'Original chart and values do not reproduce the locked gateway release')
    ds, ss, route = _traffic(live, lock, False, lock['deploymentSpecSHA256'])
    target, spec, stage = _expected(docs, lock, ds, ss)
    original = {key: deepcopy(lock[key]) for key in (
        'release', 'namespace', 'revision', 'clusterUID', 'namespaceUID', 'uids', 'image', 'valuesSHA256',
        'historySHA256', 'chartSHA256', 'manifestSHA256', 'deploymentSpecSHA256', 'serviceSpecSHA256')}
    return dict(original=original, originalRouteSHA256=route['traffic'], originalRoute=route,
                manifestSHA256=target, deploymentSpecSHA256=spec, selector=stage)


def prepare(release, namespace, revision, values, manifest, rendered, chart, live, *, lock):
    """Return the single-line chart derivative and the nonsecret plan to pin externally."""
    files = _chart(chart, lock['chartSHA256'])
    plan = _plan(release, namespace, revision, values, manifest, rendered, live, lock)
    plan['selector']['chartSHA256'] = chart_digest(_selector_chart(files))
    return files, dict(plan, chartSHA256=chart_digest(files))


def verify_preview(plan, values, rendered, chart):
    """Check the exact derived chart, unchanged values and every rendered resource."""
    original = plan['original']
    require(chart_digest(chart) == plan['chartSHA256'] and digest(values) == original['valuesSHA256']
            and manifest_digest(rendered, original['namespace']) == plan['manifestSHA256'],
            'Gateway preview changed more than the two Pod labels')


def _binding(plan, stage, binary=None):
    lock = plan['original']
    if stage == 3:
        require(binary and binary['planSHA256'] == digest(plan), 'Unapproved gateway binary')
        return binary
    require(stage in (0, 1, 2) and binary is None, 'Unexpected gateway stage')
    candidate = (lock, plan, plan['selector'])[stage]
    return dict(manifestSHA256=candidate['manifestSHA256'], valuesSHA256=lock['valuesSHA256'],
                deploymentSpecSHA256=(plan if stage else lock)['deploymentSpecSHA256'], image=lock['image'])


def _content(plan, stage, values, manifest, binary=None):
    expected = _binding(plan, stage, binary)
    require(digest(values) == expected['valuesSHA256'] and
            manifest_digest(manifest, plan['original']['namespace']) == expected['manifestSHA256'],
            'Gateway revision values or manifest changed')
    return expected


def _turnover(before, after):
    # A rollback can reuse an old ReplicaSet, never an old serving Pod. The
    # Deployment is retained, so both generation and rollout must advance.
    require(after['generation'] > before['generation'] and after['rollout'] > before['rollout']
            and set(after['pods']).isdisjoint(before['pods'])
            and set(after['containers']).isdisjoint(before['containers']), 'Stale gateway rollout evidence')


def _original_identity(template, lock):
    spec = template['spec']
    cert = _one([v for v in spec['volumes'] if v['name'] == 'dsga-dedicated-tls'])
    env = _one(spec['containers'])['env']
    expected = {}
    for k in ('NEON_KUBE_NAMESPACE', 'NEON_DSGA_AGENT_NAMESPACE', 'NEON_DSGA_AGENT_SERVICE_ACCOUNT',
              'NEON_DSGA_GATEWAY_BIND', 'NEON_DSGA_GATEWAY_CERT_FILE', 'NEON_DSGA_GATEWAY_KEY_FILE'):
        v = _one([e for e in env if e['name'] == k]).get('value')
        require(type(v) is str and v, 'Missing original gateway binding')
        expected[k] = v
    require(expected['NEON_KUBE_NAMESPACE'] == lock['namespace'], 'Original gateway namespace differs')
    return dict(environment=expected, image=lock['image'], tlsSecret=cert['secret']['secretName'],
                elfSHA256=template['metadata']['annotations'][BINARY_ANNOTATION])


def _point(plan, revision, stage, route, history, binary=None):
    # The caller pins these public fields outside the cluster. A receipt is
    # evidence for one phase only, never permission to issue another command.
    return dict(planSHA256=digest(plan), revision=revision, stage=stage, historySHA256=history,
                routeSHA256=route['traffic'], route=route, bindingSHA256=digest(_binding(plan, stage, binary)))


def _read(plan, stage, values, manifest, live, binary=None):
    expected = _content(plan, stage, values, manifest, binary)
    lock = dict(plan['original'], image=expected['image'])
    return _traffic(live, lock, stage > 0, expected['deploymentSpecSHA256'],
                    selector_stage=plan['selector'] if stage >= 2 else None, binary=binary)


def _current(plan, stage, values, manifest, live, confirmed, binary=None):
    revision = confirmed['revision']
    history = _history(live, revision)
    ds, _, route = _read(plan, stage, values, manifest, live, binary)
    require(confirmed == _point(plan, revision, stage, route, history, binary),
            'Gateway receipt no longer matches the live release')
    return ds


def verify_original(plan, values, manifest, live):
    """Use a fresh snapshot immediately before the authorized Helm upgrade."""
    lock = plan['original']
    require(_history(live, lock['revision']) == lock['historySHA256'], 'Original gateway history changed')
    require(_read(plan, 0, values, manifest, live)[2] == plan['originalRoute'],
            'Gateway traffic changed since approval')


def verify_transition(plan, revision, values, manifest, live):
    """Return a receipt only after the entire dual-label rollout is observed."""
    lock = plan['original']
    require(revision == lock['revision'] + 1, 'Unexpected gateway transition revision')
    history = _history(live, revision, previous=lock['historySHA256'])
    route = _read(plan, 1, values, manifest, live)[2]
    _turnover(plan['originalRoute'], route)
    return _point(plan, revision, 1, route, history)


def _forward(plan, confirmed, stage):
    require(confirmed['revision'] == plan['original']['revision'] + stage and
            confirmed == _point(plan, confirmed['revision'], stage, confirmed['route'],
                                confirmed['historySHA256']), 'Not the confirmed forward gateway stage')


def prepare_selector(plan, chart, values, manifest, live, *, confirmed):
    """Check the approved dual-label revision again, then derive a Service-only chart."""
    _forward(plan, confirmed, 1)
    _current(plan, 1, values, manifest, live, confirmed)
    require(chart_digest(chart) == plan['chartSHA256'], 'Gateway dual-label chart changed')
    files = _selector_chart(chart)
    require(chart_digest(files) == plan['selector']['chartSHA256'], 'Gateway selector chart changed')
    return files


def verify_selector_preview(plan, values, rendered, chart):
    """No image, RBAC, workload, release values or unrelated manifest changes."""
    _content(plan, 2, values, rendered)
    require(chart_digest(chart) == plan['selector']['chartSHA256'], 'Gateway selector chart changed')


def verify_selector(plan, revision, values, manifest, live, *, confirmed):
    """Recheck the same serving Pods and endpoint links before changing binaries."""
    _forward(plan, confirmed, 1)
    require(revision == confirmed['revision'] + 1, 'Unexpected gateway selector revision')
    history = _history(live, revision, previous=confirmed['historySHA256'])
    route = _read(plan, 2, values, manifest, live)[2]
    require(route == confirmed['route'], 'Serving backends changed during Service switch')
    return _point(plan, revision, 2, route, history)


BINARY_ANNOTATION = 'neon-control/binary-sha256'
SERVICE_ENV = 'NEON_COMPUTE_GATEWAY_SERVICE'


def _identity(template, lock, binary):
    spec = template['spec']
    container = _one(spec['containers'])
    expected = binary['environment']
    require(SERVICE_ENV in expected or not any(e['name'] == SERVICE_ENV for e in container['env']),
            'Unexpected Service override on the original gateway')
    for k, v in expected.items():
        require([e for e in container['env'] if e['name'] == k] == [dict(name=k, value=v)],
                'Unexpected gateway runtime binding')
    mounts = container['volumeMounts']
    tls = _one([m for m in mounts if m['name'] == 'dsga-dedicated-tls'])
    volume = _one([v for v in spec['volumes'] if v['name'] == tls['name']])
    secret = volume['secret']
    directory = '/etc/neon-dsga/gateway'
    require(binary['image'] == lock['image'] == container['image'] and
            template['metadata']['annotations'][BINARY_ANNOTATION] == binary['elfSHA256'] and
            not container.get('envFrom') and tls == dict(name=tls['name'], mountPath=directory, readOnly=True)
            and secret['secretName'] == binary['tlsSecret'] and not secret.get('optional')
            and len(secret['items']) == 2 and {(r['key'], r['path']) for r in secret['items']} ==
            {('tls.crt', 'tls.crt'), ('tls.key', 'tls.key')}, 'Gateway binary or TLS binding changed')
    for mount in mounts:
        path = mount['mountPath'].rstrip('/')
        if mount is not tls:
            require(path != directory and not path.startswith(directory + '/') and
                    not directory.startswith(path + '/'), 'Gateway TLS directory is covered')


def _replace(template, lock, target, previous_elf, current=None):
    annotations = template['metadata']['annotations']
    container = _one(template['spec']['containers'])
    require(annotations[BINARY_ANNOTATION] == previous_elf and container['image'] == lock['image'],
            'Unexpected source gateway binary')
    if current is None:
        require(not any(e['name'] == SERVICE_ENV for e in container['env']), 'Unexpected Service override')
        container['env'].insert(0, dict(name=SERVICE_ENV, value=lock['release']))
    else:
        # 已完成选择器切换的程序更新只替换镜像和 ELF 注解。原绑定须逐项相符。
        _identity(template, lock, current)
    annotations[BINARY_ANNOTATION] = target['elfSHA256']
    container['image'] = target['image']
    _identity(template, dict(lock, image=target['image']), target)


def binary_artifact(binding):
    return {key: binding[key] for key in ('image', 'chartSHA256', 'elfSHA256')}


def prepare_binary(plan, values, manifest, live, *, confirmed, artifact, chart, binary=None):
    """Derive the only acceptable final manifest from the confirmed selector stage.

    artifact is an independently approved site image, ELF and chart binding.
    Never compute it from an untrusted preview or from a post-apply read.
    """
    selector = confirmed if binary is None else binary['selector']
    _forward(plan, selector, 2)
    lock = plan['original']
    if binary is not None:
        require(set(artifact) == {'image', 'chartSHA256', 'elfSHA256'}
                and confirmed['stage'] == 3 and confirmed['revision'] > selector['revision']
                and binary['chartSHA256'] == artifact['chartSHA256']
                and binary['environment'][SERVICE_ENV] == lock['release'],
                'Gateway refresh requires the verified active chart and Service')
        lock = dict(lock, image=binary['image'])
    ds = deepcopy(_current(plan, 2 if binary is None else 3, values, manifest, live, confirmed, binary))
    ns, name = lock['namespace'], lock['release']
    # Preserve the original user values, including omitted defaults. Only take
    # a missing binding from the already reproduced, locked release manifest.
    docs = _objects(manifest, ns)
    dep = docs[('apps/v1', 'Deployment', ns, name)]['spec']
    template = dep['template']
    workload = template['spec']
    runtime = values.get('runtime', {})
    gateway = deepcopy(values['dsga'])
    old_env = _one(workload['containers'])['env']
    for key, variable in (('agentNamespace', 'NEON_DSGA_AGENT_NAMESPACE'),
                          ('agentServiceAccount', 'NEON_DSGA_AGENT_SERVICE_ACCOUNT')):
        gateway.setdefault(key, _one([e for e in old_env if e['name'] == variable])['value'])
    volume = _one([v for v in workload['volumes'] if v['name'] == 'dsga-dedicated-tls'])
    gateway.setdefault('tlsSecret', volume['secret']['secretName'])
    ref, elf = artifact['image'], artifact['elfSHA256']
    previous = runtime.get('binarySha256', template['metadata']['annotations'][BINARY_ANNOTATION])
    require(chart_digest(chart) == artifact['chartSHA256'] and artifact['chartSHA256'] != plan['selector']['chartSHA256']
            and re.fullmatch(re.escape(lock['image'].split('@')[0]) + r'@sha256:[0-9a-f]{64}', ref)
            and int(ref[-64:], 16) and ref != lock['image'] and re.fullmatch('[0-9a-f]{64}', elf)
            and int(elf, 16) and previous != elf and runtime.get('mode', 'image') == 'image'
            and not runtime.get('binaryHostPath') and gateway['enabled'] is True
            and all(type(gateway[k]) is str and gateway[k] for k in ('tlsSecret', 'agentNamespace', 'agentServiceAccount')),
            'Unqualified gateway binary target or chart')
    env = {SERVICE_ENV: name, 'NEON_KUBE_NAMESPACE': ns, 'NEON_DSGA_GATEWAY_BIND': ':8444',
           'NEON_DSGA_AGENT_NAMESPACE': gateway['agentNamespace'],
           'NEON_DSGA_AGENT_SERVICE_ACCOUNT': gateway['agentServiceAccount'],
           'NEON_DSGA_GATEWAY_CERT_FILE': '/etc/neon-dsga/gateway/tls.crt',
           'NEON_DSGA_GATEWAY_KEY_FILE': '/etc/neon-dsga/gateway/tls.key'}
    target = dict(planSHA256=digest(plan), selector=deepcopy(selector), image=ref, elfSHA256=elf,
                  chartSHA256=artifact['chartSHA256'], environment=env, tlsSecret=gateway['tlsSecret'])
    if binary is not None:
        require(binary['environment'] == env and binary['tlsSecret'] == target['tlsSecret']
                and binary['elfSHA256'] == previous, 'Gateway runtime identity changed')
        target['previousBinary'] = deepcopy(confirmed)
    for spec in (dep, ds):
        _replace(spec['template'], lock, target, previous, binary)
    updated = deepcopy(values)
    updated.setdefault('runtime', {})['binarySha256'] = elf
    updated['image']['reference'] = ref
    target.update(manifestSHA256=_manifest_digest(docs), deploymentSpecSHA256=digest(ds), valuesSHA256=digest(updated))
    return updated, target


def verify_binary_preview(plan, binary, values, rendered, chart):
    _forward(plan, binary['selector'], 2)
    require(chart_digest(chart) == binary['chartSHA256'], 'Gateway binary chart changed')
    _content(plan, 3, values, rendered, binary)


def verify_binary(plan, binary, revision, values, manifest, live):
    """Verify all replicas and every serving endpoint after convergence."""
    _forward(plan, binary['selector'], 2)
    previous = binary.get('previousBinary', binary['selector'])
    if 'previousBinary' in binary:
        require(previous['stage'] == 3 and previous['planSHA256'] == digest(plan)
                and previous['revision'] > binary['selector']['revision'], 'Foreign previous gateway binary')
    require(revision == previous['revision'] + 1, 'Unexpected gateway binary revision')
    history = _history(live, revision, previous=previous['historySHA256'])
    route = _read(plan, 3, values, manifest, live, binary)[2]
    _turnover(previous['route'], route)
    return _point(plan, revision, 3, route, history, binary)


def prepare_rollback(plan, values, manifest, live, *, confirmed, target_revision, target_values,
                     target_manifest, binary=None, target_binary=None):
    """Require a fresh read, a previously confirmed phase and its exact predecessor."""
    base = plan['original']['revision']
    stage = confirmed['stage']
    revision = confirmed['revision']
    require(type(stage) is int and 1 <= stage <= 3 and type(target_revision) is int
            and type(revision) is int, 'Invalid gateway revision')
    if target_binary is None:
        require(target_revision == base + stage - 1 and revision - base in range(stage, 7 - stage, 2),
                'Gateway rollback would skip a stage')
        target_stage = stage - 1
    else:
        before = binary['previousBinary']
        require(stage == 3 and target_revision == revision - 1 and
                before == _point(plan, target_revision, 3, before['route'], before['historySHA256'], target_binary),
                'Gateway rollback target is not the preceding binary')
        target_stage = 3
    _current(plan, stage, values, manifest, live, confirmed, binary)
    _content(plan, target_stage, target_values, target_manifest, target_binary)
    return dict(fromReceipt=deepcopy(confirmed), targetRevision=target_revision,
                targetSHA256=digest(_binding(plan, target_stage, target_binary)))


def verify_rollback(plan, intent, revision, values, manifest, live, binary=None):
    """Compare with the pinned preflight. A Service-only rollback must preserve traffic."""
    before = intent['fromReceipt']
    stage = before['stage'] - 1 if binary is None else 3
    target = intent['targetRevision']
    require(before['planSHA256'] == digest(plan) and revision == before['revision'] + 1
            and (stage in (0, 1, 2) and target == plan['original']['revision'] + stage if binary is None
                 else before['stage'] == 3 and target == before['revision'] - 1)
            and intent['targetSHA256'] == digest(_binding(plan, stage, binary)), 'Unrecognized gateway rollback')
    history = _history(live, revision, previous=before['historySHA256'], rollback_to=target)
    route = _read(plan, stage, values, manifest, live, binary)[2]
    if stage == 1:
        require(route == before['route'], 'Serving backends changed during Service rollback')
    else:
        _turnover(before['route'], route)
    return _point(plan, revision, stage, route, history, binary)
