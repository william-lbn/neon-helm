import test from 'node:test';
import assert from 'node:assert/strict';
import {ciValues} from '../tools/ci-values.mjs';
import {lstatSync, realpathSync, statSync} from 'node:fs';
import {basename, isAbsolute, join} from 'node:path';
import {documents, helm, merge, digest, root} from '../tools/lib.mjs';

const enabled = {
  realtime: {enabled: true, subscriptionLimit: 24, sourceLimit: 4},
  backendCredentials: {enabled: true, existingSecret: 'operator-backend-keys', labHTTP: false},
  api: {cookieSecure: true},
  worker: {enabled: true},
};
function render(overlay = {}, options = {}, chart = 'charts/neon-control-plane') {
  const values = merge(ciValues('neon-control-plane'), overlay);
  return helm(['template', 'entry-ci', chart, '-n', 'entry-ci',
    '--kube-version', '1.36.4', '-f', '-'], {input: JSON.stringify(values), ...options});
}
function config(docs) {
  return docs.find(o => o.kind === 'ConfigMap' && o.metadata.name === 'neon-control-web').data['nginx.conf'];
}

test('Realtime remains disabled without routes, credential namespace or runtime grants', () => {
  const docs = documents(render().stdout);
  assert(!config(docs).includes('location ^~ /realtime/v1/'));
  assert(!docs.some(o => o.kind === 'Namespace'));
  for (const o of docs.filter(o => o.kind === 'Deployment')) {
    for (const c of o.spec.template.spec.containers) {
      assert(!(c.env || []).some(e => e.name.startsWith('NEON_REALTIME_')));
    }
  }
});

test('enabled Realtime binds both processes to isolated least privilege credentials', () => {
  const docs = documents(render(enabled).stdout);
  const namespace = docs.find(o => o.kind === 'Namespace');
  assert.equal(namespace.metadata.name, 'neon-control-rtcred');
  for (const role of ['api', 'worker']) {
    const deployment = docs.find(o => o.kind === 'Deployment' && o.metadata.name === `neon-control-${role}`);
    const env = Object.fromEntries(deployment.spec.template.spec.containers[0].env.map(e => [e.name, e.value]));
    assert.equal(env.NEON_REALTIME_ENABLED, 'true');
    assert.equal(env.NEON_REALTIME_CREDENTIAL_NAMESPACE, namespace.metadata.name);
    assert.equal(env.NEON_REALTIME_SUBSCRIPTION_LIMIT, '24');
    assert.equal(env.NEON_REALTIME_SOURCE_LIMIT, '4');
    const permission = docs.find(o => o.kind === 'Role' && o.metadata.name === `realtime-${role}`);
    assert.equal(permission.metadata.namespace, namespace.metadata.name);
    assert.deepEqual(permission.rules, [{apiGroups: [''], resources: ['secrets'],
      verbs: role === 'api' ? ['get'] : ['get', 'create', 'delete']}]);
    const binding = docs.find(o => o.kind === 'RoleBinding' && o.metadata.name === `realtime-${role}`);
    assert.deepEqual(binding.subjects, [{kind: 'ServiceAccount', name: `neon-control-${role}`, namespace: 'entry-ci'}]);
  }
});

test('site-owned credential namespace isolates otherwise identical chart names', () => {
  for (const name of ['alpha-rtcred', 'beta-rtcred']) {
    const docs = documents(render(merge(enabled, {realtime: {credentialNamespace: name}})).stdout);
    assert(!docs.some(o => o.kind === 'Namespace'));
    assert.equal(docs.filter(o => o.kind === 'Role' && o.metadata.namespace === name).length, 2);
    assert.equal(docs.filter(o => o.kind === 'RoleBinding' && o.metadata.namespace === name).length, 2);
    for (const object of docs.filter(o => o.kind === 'Deployment' && /-(api|worker)$/.test(o.metadata.name))) {
      assert(object.spec.template.spec.containers[0].env.some(e =>
        e.name === 'NEON_REALTIME_CREDENTIAL_NAMESPACE' && e.value === name));
    }
  }
  for (const name of ['entry-ci', 'kube-system', 'cert-manager', 'INVALID']) {
    assert.notEqual(render(merge(enabled, {realtime: {credentialNamespace: name}}), {allowFailure: true}).status, 0);
  }
});

test('packaged NGINX routes SSE with isolated Console identity and rendered config rollout', () => {
  const docs = documents(render(enabled).stdout);
  const nginx = config(docs);
  const route = nginx.match(/location \^~ \/realtime\/v1\/ \{([\s\S]*?)\n    \}/)?.[1];
  assert(route, 'public Realtime must reach API rather than SPA fallback');
  for (const directive of ['proxy_pass http://neon-control-api:8788;', 'proxy_http_version 1.1;',
    'proxy_set_header Connection "";', 'proxy_set_header Cookie "";', 'proxy_set_header X-CSRF-Token "";',
    'proxy_set_header X-Neon-Console-Ticket "";', 'proxy_hide_header Set-Cookie;', 'proxy_buffering off;',
    'proxy_next_upstream off;', 'error_log /dev/null;']) assert(route.includes(directive), directive);
  assert(!route.includes('proxy_set_header Authorization'), 'application bearer identity must be forwarded');
  assert(!route.includes('proxy_set_header Last-Event-ID'), 'original reconnect cursor must be forwarded');
  const checksum = docs.find(o => o.kind === 'Deployment' && o.metadata.name === 'neon-control-web')
    .spec.template.metadata.annotations['checksum/config'];
  assert.equal(checksum, digest(nginx));
  const disabled = documents(render().stdout).find(o => o.kind === 'Deployment' && o.metadata.name === 'neon-control-web');
  assert.notEqual(checksum, disabled.spec.template.metadata.annotations['checksum/config']);
});

test('Ingress uses operator supplied class, hostname and external certificate reference', () => {
  const docs = documents(render(merge(enabled, {ingress: {enabled: true, className: 'operator-entry',
    host: 'console.example.invalid', tls: [{hosts: ['console.example.invalid'], secretName: 'operator-tls'}]}})).stdout);
  const ingress = docs.find(o => o.kind === 'Ingress');
  assert.equal(ingress.spec.ingressClassName, 'operator-entry');
  assert.equal(ingress.spec.rules[0].host, 'console.example.invalid');
  assert.deepEqual(ingress.spec.tls, [{hosts: ['console.example.invalid'], secretName: 'operator-tls'}]);
  assert.deepEqual(ingress.spec.rules[0].http.paths[0].backend.service, {name: 'neon-control-web', port: {name: 'http'}});
  assert(!docs.some(o => ['Secret', 'IngressClass', 'Gateway', 'GatewayClass', 'HTTPRoute'].includes(o.kind)));
});

for (const [name, overlay] of [
  ['missing Backend credentials', {backendCredentials: {enabled: false}}],
  ['missing separated Worker', {worker: {enabled: false}}],
  ['zero subscription limit', {realtime: {subscriptionLimit: 0}}],
  ['zero source limit', {realtime: {sourceLimit: 0}}],
]) test(`Realtime rejects ${name}`, () => {
  assert.notEqual(render(merge(enabled, overlay), {allowFailure: true}).status, 0);
});

// Ordinary CI only needs neon-helm. A release job can add its independently
// verified control-plane checkout or the chart from the reopened site package.
const maintained = realpathSync(join(root, 'charts', 'neon-control-plane'));
const startupCharts = new Map([['maintained', maintained]]);
const supplied = process.env.NEON_TEST_CONTROL_PLANE_CHART;
if (supplied !== undefined) {
  assert(isAbsolute(supplied), 'supply an absolute local control-plane chart directory');
  const source = realpathSync(supplied);
  assert.notEqual(source, maintained, 'expected a separate control-plane source');
  assert.equal(basename(source), 'neon-control-plane');
  assert(statSync(source).isDirectory());
  for (const name of ['Chart.yaml', 'values.yaml', 'values.schema.json']) {
    assert(lstatSync(join(source, name)).isFile(), 'missing control-plane chart input');
  }
  startupCharts.set('control-plane', source);
}

const budgetKey = 'NEON_DSGA_COMPUTE_STARTUP_TIMEOUT_SECONDS';
function assertStartup(docs, split, seconds, credentialNamespace) {
  const deployments = docs.filter(o => o.kind === 'Deployment');
  const processes = deployments.filter(o => /^neon-control-(api|worker)$/.test(o.metadata.name));
  const target = split ? 'worker' : 'api';
  const roles = split ? ['api', 'worker'] : ['api'];
  assert.deepEqual(processes.map(o => o.metadata.name).sort(), roles.map(r => 'neon-control-' + r));
  // Reject a second copy even on a sidecar, another workload or the wrong role.
  const assignments = deployments.flatMap(o => {
    const pod = o.spec.template.spec;
    return [...(pod.initContainers || []), ...pod.containers].flatMap(c =>
      (c.env || []).filter(e => e.name === budgetKey).map(e => [o.metadata.name, c.name, e]));
  });
  assert.deepEqual(assignments, [['neon-control-' + target, target, {name: budgetKey, value: String(seconds)}]]);
  const grants = docs.filter(o => ['Role', 'RoleBinding'].includes(o.kind) && o.metadata.name.startsWith('realtime-'));
  assert.equal(grants.length, credentialNamespace ? 4 : 0);
  assert(!docs.some(o => o.kind === 'Namespace'), 'never create a site-owned credential namespace');
  for (const role of roles) {
    const pod = processes.find(o => o.metadata.name === 'neon-control-' + role).spec.template.spec;
    assert.deepEqual(pod.nodeSelector, {'kubernetes.io/os': 'linux', 'ci.example.invalid/pool': role});
    const env = pod.containers.find(c => c.name === role).env;
    assert.deepEqual(env.filter(e => e.name === 'NEON_CONTROL_PROCESS_ROLE').map(e => e.value),
      [split ? role : 'all']);
    if (!credentialNamespace) {
      assert(!env.some(e => e.name.startsWith('NEON_REALTIME_')));
      continue;
    }
    assert.deepEqual(env.filter(e => e.name === 'NEON_REALTIME_ENABLED').map(e => e.value), ['true']);
    assert.deepEqual(env.filter(e => e.name === 'NEON_REALTIME_CREDENTIAL_NAMESPACE').map(e => e.value),
      [credentialNamespace]);
    const name = 'realtime-' + role;
    const permission = grants.find(o => o.kind === 'Role' && o.metadata.name === name);
    const binding = grants.find(o => o.kind === 'RoleBinding' && o.metadata.name === name);
    assert.equal(permission.metadata.namespace, credentialNamespace);
    assert.equal(binding.metadata.namespace, credentialNamespace);
    assert.deepEqual(permission.rules, [{apiGroups: [''], resources: ['secrets'],
      verbs: role === 'api' ? ['get'] : ['get', 'create', 'delete']}]);
    assert.deepEqual(binding.roleRef, {apiGroup: 'rbac.authorization.k8s.io', kind: 'Role', name});
    assert.deepEqual(binding.subjects, [{kind: 'ServiceAccount', name: 'neon-control-' + role, namespace: 'entry-ci'}]);
  }
}

for (const [origin, chart] of startupCharts) {
  for (const split of [true, false]) {
    const mode = split ? 'split' : 'combined';
    const prefix = 'control startup ' + origin + ' ' + mode;
    const placement = {
      nodeSelector: {'kubernetes.io/os': 'linux', 'ci.example.invalid/pool': 'generic'},
      api: {nodeSelector: {'ci.example.invalid/pool': 'api'}},
      worker: {enabled: split, nodeSelector: {'ci.example.invalid/pool': 'worker'}},
    };
    for (const seconds of [undefined, 1, 720, 2147483647]) {
      test(prefix + ' budget ' + (seconds ?? 'default'), () => {
        // Omit the key completely in the default case. Do not inject the expected value.
        const namespace = split && seconds >= 720 ? (seconds === 720 ? 'alpha-rtcred' : 'beta-rtcred') : null;
        const overlay = merge(namespace ? enabled : {}, placement);
        if (namespace) overlay.realtime.credentialNamespace = namespace;
        if (seconds !== undefined) overlay.worker.computeStartupTimeoutSeconds = seconds;
        const docs = documents(render(overlay, {}, chart).stdout);
        assertStartup(docs, split, seconds ?? 300, namespace);
      });
    }
    for (const value of [true, 0, 2147483648, 1.5, '720']) {
      test(prefix + ' rejects ' + JSON.stringify(value), () => {
        const overlay = merge(placement, {worker: {computeStartupTimeoutSeconds: value}});
        const result = render(overlay, {allowFailure: true}, chart);
        assert.equal(result.status, 1);
        assert.match(result.stderr, /worker\.computeStartupTimeoutSeconds\b/);
      });
    }
  }
  for (const namespace of ['entry-ci', 'kube-system']) {
    test('control startup ' + origin + ' rejects credential namespace ' + namespace, () => {
      const overlay = merge(enabled, {worker: {computeStartupTimeoutSeconds: 720},
        realtime: {credentialNamespace: namespace}});
      const result = render(overlay, {allowFailure: true}, chart);
      assert.equal(result.status, 1);
      assert.match(result.stderr, /Realtime credential namespace must differ/);
    });
  }
}
