import fs from 'node:fs';
import {execFileSync} from 'node:child_process';
import path from 'node:path';
import {root,readJSON,validatePlan,validateControlImagesLock,pinned,digest,documents} from './lib.mjs';
import {checkChartCatalog} from './chart-catalog.mjs';
const failures=[];
// 目录忽略规则不能掩盖 Git 已跟踪的依赖链接；校验真实索引，阻止构建机路径进入发行。
const tracked=execFileSync('git',['ls-files','-z'],{cwd:root,encoding:'utf8'}).split('\0').filter(Boolean);
for(const name of tracked)if(/(^|\/)node_modules(\/|$)|\.pyc$|\.private\./.test(name))failures.push('Git 跟踪了运行或私有材料 '+name);
// Reviewed operator entry points and offline validators are source.
// Runtime Proxy/Storage remain compiled Go; new Python requires explicit review.
const allowedPython = new Set([
  'tools/standard-site.py',
  'tools/standard_pod_protection.py',
  'tools/standard_pod_protection_test.py',
  'tools/standard_contract.py',
  'tools/standard_cache_capacity.py',
  'tools/standard_cache_capacity_test.py',
  'tools/standard_guest_huge_pool.py',
  'tools/standard_guest_huge_pool_test.py',
  'tools/standard_partial.py',
  'tools/standard_partial_test.py',
  'tools/standard_agent_ca.py',
  'tools/standard_agent_sites_test.py',
  'tools/standard_control_sdk.py',
  'tools/standard_control_sdk_test.py',
  'tools/standard_contract_test.py',
  'tools/standard-init.py',
  'tools/standard-doctor.py',
  'tools/standard-uninstall.py',
  'tools/standard_site_test.py',
  'tools/package-standard-site.py',
  'tools/host-decommission/context.py',
  'tools/acceptance/prepare-standard-acceptance.py',
  'tools/acceptance/verify-lifecycle.py',
  'tools/acceptance/read-root-resource.py',
  'charts/neon-core/files/compute_resizer.py',
  'charts/neon-core/files/proxy_api.py',
  'tools/check-pg17-helm.py',
  'tools/check-pg17-dsga.py',
  'tools/test-agent-resource-read-socket.py',
  'tools/acceptance/guest_huge_observation.py',
  'tools/acceptance/guest_huge_observation_test.py',
  'tools/acceptance/memory_app_probe.py',
  'tools/acceptance/memory_cycle.py',
  'tools/acceptance/memory_wal.py',
  'tools/acceptance/memory_wal_receipt.py',
  'tools/acceptance/test_memory_wal.py',
  'tools/acceptance/test_memory_wal_receipt.py',
  'tools/acceptance/verify-memory-cycle-witness.py',
  'tools/package-control-successor.py',
  'tools/package-controller-successor.py',
  'tools/package-fixed-full-birth.py',
  'tools/package-guest-clock-successor.py',
  'tools/package-guest-successor.py',
  'tools/package-init-control-successor.py',
  'tools/package-object-storage-successor.py',
  'tools/package-relay-domain.py',
  'tools/package-single-target-agent.py',
  'tools/standard-branch-services.py',
  'tools/standard-compute-catalog.py',
  'tools/standard-compute-pilot.py',
  'tools/standard-console-certificate.py',
  'tools/standard-console-contract.py',
  'tools/standard-control-preview.py',
  'tools/standard-control-upgrade.py',
  'tools/standard-guest-catalog.py',
  'tools/standard-host-cpu-preview.py',
  'tools/standard-neonvm-crd.py',
  'tools/standard-storage-maintenance.py',
  'tools/standard_b3_release.py',
  'tools/package-qualified-site-successor.py',
  'tools/standard_acceptance_catalog.py',
  'tools/standard_acceptance_catalog_test.py',
  'tools/standard_branch_activation.py',
  'tools/standard_branch_activation_test.py',
  'tools/standard_branch_issuer.py',
  'tools/standard_branch_issuer_test.py',
  'tools/standard_branch_relay.py',
  'tools/standard_branch_relay_test.py',
  'tools/standard_business_flavor.py',
  'tools/standard_business_flavor_test.py',
  'tools/standard_compute_candidate.py',
  'tools/standard_compute_candidate_test.py',
  'tools/standard_compute_compact.py',
  'tools/standard_compute_compact_test.py',
  'tools/standard_compute_promotion.py',
  'tools/standard_compute_promotion_test.py',
  'tools/standard-compact-acceptance.py',
  'tools/standard_compute_acceptance.py',
  'tools/standard_compute_acceptance_test.py',
  'tools/standard_compute_ordinary.py',
  'tools/standard_compute_ordinary_test.py',
  'tools/standard_compute_pilot_schema_test.py',
  'tools/standard_compute_pilot_test.py',
  'tools/standard_compute_range_reports.py',
  'tools/standard_compute_range_reports_test.py',
  'tools/standard_service_recovery.py',
  'tools/standard_service_recovery_test.py',
  'tools/standard_compute_profiles.py',
  'tools/standard_compute_profiles_test.py',
  'tools/standard_compute_sizing.py',
  'tools/standard_compute_sizing_test.py',
  'tools/standard_console.py',
  'tools/standard_console_activation.py',
  'tools/standard_console_activation_test.py',
  'tools/standard_console_test.py',
  'tools/standard_control_carrier_recovery.py',
  'tools/standard_control_carrier_recovery_test.py',
  'tools/standard_control_migrations.py',
  'tools/standard_control_migrations_test.py',
  'tools/standard_previous_console.py',
  'tools/standard_previous_console_test.py',
  'tools/standard_scheduler_parent.py',
  'tools/standard_scheduler_parent_test.py',
  'tools/standard_control_relay_release.py',
  'tools/standard_existing_bindings.py',
  'tools/standard_existing_bindings_test.py',
  'tools/standard_control_upgrade.py',
  'tools/standard_control_upgrade_apply_test.py',
  'tools/standard_control_upgrade_test.py',
  'tools/standard_gateway_archive.py',
  'tools/standard_gateway_archive_test.py',
  'tools/standard_gateway_flow.py',
  'tools/standard_gateway_flow_test.py',
  'tools/standard_gateway_helm.py',
  'tools/standard_gateway_helm_test.py',
  'tools/standard_gateway_journal.py',
  'tools/standard_gateway_journal_test.py',
  'tools/standard_gateway_site.py',
  'tools/standard_gateway_site_test.py',
  'tools/standard_gateway_witness.py',
  'tools/standard_gateway_witness_test.py',
  'tools/standard_gateway_transition.py',
  'tools/standard_gateway_transition_test.py',
  'tools/standard_guest_clock.py',
  'tools/standard_guest_clock_test.py',
  'tools/standard_guest_successor.py',
  'tools/standard_guest_successor_test.py',
  'tools/standard_host_cpu_preview_test.py',
  'tools/standard_neonvm_crd.py',
  'tools/standard_neonvm_crd_test.py',
  'tools/standard_node_stop_access.py',
  'tools/standard_node_stop_access_test.py',
  'tools/standard_object_entries.py',
  'tools/standard_object_entries_test.py',
  'tools/standard_object_tls.py',
  'tools/standard_object_tls_test.py',
  'tools/standard_pitr_test.py',
  'tools/standard_functions.py',
  'tools/standard_functions_test.py',
  'tools/standard_realtime.py',
  'tools/standard_realtime_test.py',
  'tools/standard_release_profile.py',
  'tools/standard_sql_publication_test.py',
  'tools/standard_sql_service_test.py',
  'tools/standard_sql_wake_artifacts.py',
  'tools/standard_sql_wake_artifacts_test.py',
  'tools/standard_storage_maintenance_test.py',
  'tools/standard_storage_material.py',
  'tools/standard_storage_observation.py',
  'tools/standard_storage_transition.py',
  'tools/test_existing_console.py',
  'charts/dsga-platform-qualifier/tests/check_render.py',
  'charts/dsga-runner-access/tests/render-rbac.py',
  'charts/neon-autoscaler/tests/full-control-uds.py',
  'charts/neon-autoscaler/tests/pod-protection-rbac.py',
  'charts/neon-compute/tests/major-selection.py',
  'charts/neon-compute/tests/pod-resources.py',
  'docs/validation/controller-retirement-rbac-focused.py',
  'docs/validation/helm-init-memory-limits-20261103/check.py',
  'docs/validation/host-kubernetes-budget-helm-20261103/check.py',
  'docs/validation/minio-shellless-job-20261103/check-minio-shellless.py',
  'docs/validation/pg17-core-controller-proxy-20261103/focused-render.py',
  'docs/validation/pg17-primary-only-network-20261103/focused-render.py',
  'docs/validation/pg17-scheduler-placement-20261103/focused-render.py',
  'docs/validation/runtime-prepare-retire-20261102/final-25356e/worker.py',
  'docs/validation/runtime-prepare-retire-20261102/first-test-compile-failure-24883e/worker.py',
]);
function walk(dir) {
  return fs.readdirSync(dir,{withFileTypes:true}).flatMap(e => {
    if(['.git','node_modules','artifacts','.local','dist'].includes(e.name))return [];
    const file=path.join(dir,e.name);
    if(e.isSymbolicLink())throw new Error('Source symlinks are not allowed');
    return e.isDirectory()?walk(file):[file];
  });
}
const files=walk(root);
for(const file of files) {
  const name=path.relative(root,file).replaceAll('\\','/');
  if(/\.(pem|key|dump|etl|db|pyc|ps1|tgz)$/.test(name)||/\.private\.|(^|\/)\.env/.test(name))failures.push('Private artifact '+name);
  // Two disabled legacy laboratory compatibility tools remain for old deployments.
  // The active Proxy/Storage adapter must be the compiled, source-locked Go image.
  if(name.endsWith('.py')&&!allowedPython.has(name))failures.push('Unreviewed Python '+name);
  const value=fs.readFileSync(file,'utf8');
  if(/-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9]{24,}|sk-[A-Za-z0-9]{32,}/.test(value))failures.push('Credential pattern '+name);
}
const plan=validatePlan(readJSON('stack/stack.json'));
const catalog=checkChartCatalog();
if(!/^locks\/control-plane-[a-f0-9]{7}\.json$/.test(plan.controlImagesLock||''))failures.push('Missing current control image lock');
else {
  const control=readJSON('profiles/lab/neon-control-plane.json');
  try{validateControlImagesLock(readJSON(plan.controlImagesLock),{
    api:control.api.image.reference,web:control.web.image.reference,auth:control.managedAuth.runtimeImage,ai:control.aiGateway.image,
    dataapi:control.dataAPI.gatewayImage,postgrest:control.dataAPI.postgrestImage,
    gateway:readJSON('profiles/lab/compute-management-gateway.json').image.reference,
    adapter:readJSON('profiles/lab/neon-adapter.json').image,
  });}catch{failures.push('Control source/image lock disagrees with active profiles');}
}
if(readJSON('package.json').version!==plan.version)failures.push('Release package/stack version drift');
const charts=fs.readdirSync(path.join(root,'charts')).sort();
for(const chart of charts) {
  for(const name of ['Chart.yaml','values.yaml','values.schema.json','.helmignore'])if(!fs.existsSync(path.join(root,'charts',chart,name)))failures.push('Missing '+chart+'/'+name);
  const meta=documents(fs.readFileSync(path.join(root,'charts',chart,'Chart.yaml'),'utf8'))[0];
  if(meta.name!==chart||meta.version!==plan.version)failures.push('Chart identity/version drift '+chart);
}
for(const name of fs.readdirSync(path.join(root,'profiles/lab'))) {
  const profile=readJSON('profiles/lab/'+name);
  const refs=JSON.stringify(profile).match(/[^"\s]+@sha256:[a-f0-9]{64}/g)||[];
  if(!refs.length||refs.some(ref=>!pinned.test(ref)||ref.includes('example.invalid')))failures.push('Invalid image lock '+name);
}
const adapter=readJSON('locks/adapter.json');
if(adapter.language!=='go'||adapter.source!=='https://github.com/william-lbn/control-plane'||!/^([a-f0-9]{40})$/.test(adapter.source_commit)||!pinned.test(adapter.image)||adapter.image!==readJSON('profiles/lab/neon-adapter.json').image)failures.push('Go adapter source/image drift');
if(failures.length)throw new Error(failures.join('\n'));
console.log(JSON.stringify({result:'pass',files:files.length,charts:charts.length,catalog,productionQualified:false}));
