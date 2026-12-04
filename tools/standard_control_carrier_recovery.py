"""Evidence for the retained Guest carrier repair of an installed control release."""
import hashlib
import json
import re

from standard_control_upgrade import require


_SHA = re.compile(r'[a-f0-9]{64}')
_IDENTITIES = {'suspension': 'op_', 'project': 'prj_', 'branch': 'br_', 'endpoint': 'ep_'}
_UUID = re.compile(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}')


def recovery_inputs(contract, preview, previous_bytes):
    """Bind the repair to the last verified revision and the same SQL dataset."""
    repair = contract['carrierRecovery']
    require(set(repair) == {'previousReceiptSHA256', 'endpoints'} and preview['scope'] == 'catalog-only'
            and preview['candidateCatalog']['changed'] and not contract['forwardMigrations'],
            'Carrier repair may change only the site runtime Catalog')
    require(hashlib.sha256(previous_bytes).hexdigest() == repair['previousReceiptSHA256'],
            'The last original successful operation receipt differs')
    previous = json.loads(previous_bytes)
    original = preview['original']
    catalog = previous['catalogs']['candidate']
    require(previous['stage'] == 'maintenance-exit-recorded'
            and previous['targetRevision'] == previous['verified']['revision'] == original['revision']
            and previous['verified']['manifestDigest'] == original['manifestDigest']
            and all(previous['original'][key] == original[key] for key in ('clusterUID', 'namespaceUID', 'release'))
            and catalog['uid'] == original['catalogUID'] and catalog['sha256'] == original['catalogSHA256'],
            'Last successful SQL belongs to a different revision, site or Catalog')
    baseline = previous['verified']['sql']
    checks = {item['endpoint']: item for item in contract['businessSQL']}
    require(set(checks) == set(baseline) and len(checks) == len(contract['businessSQL'])
            and baseline == previous['originalSQL'], 'Original protected business SQL scope differs')
    for endpoint, row in baseline.items():
        require(row['rows'] == checks[endpoint]['expectedRows'] and row['tls'] == 'verify-full'
                and _SHA.fullmatch(row['dataSHA256']) and _SHA.fullmatch(row['identitySHA256'])
                and _SHA.fullmatch(row['caSHA256']), 'Unconfirmed historical original TLS SQL record')

    selected = repair['endpoints']
    require(isinstance(selected, list) and selected and len(selected) <= len(baseline), 'Empty or oversized carrier repair scope')
    by_endpoint = {}
    for item in selected:
        require(set(item) == set(_IDENTITIES) | {'vmUID', 'runnerUID'}, 'Carrier repair requires the exact suspended workload')
        require(all(re.fullmatch(prefix+r'[a-f0-9]{16,64}', item[key]) for key, prefix in _IDENTITIES.items())
                and _UUID.fullmatch(item['vmUID']) and _UUID.fullmatch(item['runnerUID']),
                'Invalid original suspension identity')
        ep = item['endpoint']
        require(ep in baseline and ep not in by_endpoint, 'Duplicate or unprotected carrier repair endpoint')
        by_endpoint[ep] = item
    return baseline, by_endpoint


def suspension_query(item):
    """Return the native, finished suspension and its immutable source binding."""
    # The caller uses recovery_inputs first. The only parameters below are
    # bounded identifiers, quoted independently by the caller's psql command.
    for key, prefix in _IDENTITIES.items():
        require(re.fullmatch(prefix+r'[a-f0-9]{16,64}', item[key]), 'Invalid suspension query identity')
    return f"""SELECT json_build_object(
  'operation', o.id, 'endpoint', e.id, 'project', o.project_id, 'branch', e.branch_id,
  'namespace', b.namespace, 'vmName', b.vm_name, 'vmUID', b.vm_uid, 'configUID', b.config_uid,
  'runnerName', i.intent->>'runner_name', 'runnerUID', i.intent->>'runner_uid',
  'tenant', p.tenant_id, 'timeline', br.timeline_id, 'host', i.intent->'host',
  'state', e.state, 'version', e.version, 'drainResourceVersion', r.drain_resource_version)
 FROM operations o JOIN endpoints e ON e.id=o.resource_id AND e.project_id=o.project_id
 JOIN projects p ON p.id=e.project_id
 JOIN branches br ON br.id=e.branch_id AND br.project_id=p.id
 JOIN dsga_suspension_intents i ON i.operation_id=o.id
 JOIN dsga_suspension_retirements r ON r.operation_id=o.id
 JOIN operations c ON c.id=o.payload->>'creation_operation_id' AND c.project_id=p.id
 JOIN dsga_creation_bindings b ON b.operation_id=c.id AND b.vm_uid=r.vm_uid
 WHERE o.id='{item['suspension']}' AND e.id='{item['endpoint']}' AND p.id='{item['project']}' AND e.branch_id='{item['branch']}'
 AND o.action='suspend_endpoint_dsga_v1' AND o.resource_type='endpoint' AND o.state='succeeded'
 AND o.finished_at IS NOT NULL AND o.lease_owner IS NULL AND o.lease_expires_at IS NULL
 AND e.state='suspended' AND e.workload_kind='neonvm' AND e.deleted_at IS NULL
 AND b.vm_uid=o.payload->>'vm_uid' AND b.config_uid IS NOT NULL AND c.state='succeeded'
 AND c.payload->>'tenant_id'=p.tenant_id AND c.payload->>'timeline_id'=br.timeline_id
 AND c.payload->>'endpoint_id'=e.id AND c.payload->>'branch_id'=e.branch_id
 AND EXISTS (SELECT 1 FROM operation_steps WHERE operation_id=o.id AND ordinal=0
             AND name='select_original_compute_for_suspension' AND state='succeeded')
 AND EXISTS (SELECT 1 FROM operation_steps WHERE operation_id=o.id AND ordinal=1
             AND name='drain_and_settle_original_compute' AND state='succeeded')
 AND NOT EXISTS (SELECT 1 FROM operations n WHERE n.project_id=p.id AND n.resource_id=e.id
                 AND n.state IN ('queued','running','retry_wait'));"""


def check_suspension(item, witness, check):
    require(witness and witness['operation'] == item['suspension']
            and all(witness[key] == item[key] for key in ('project', 'branch', 'endpoint', 'vmUID', 'runnerUID'))
            and witness['state'] == 'suspended' and witness['drainResourceVersion']
            and all(witness[key] == check[key] for key in ('tenant', 'timeline')),
            'Current native drain, workload binding or original timeline is unconfirmed')
    return witness


def resume_query(item):
    for key, prefix in _IDENTITIES.items():
        require(re.fullmatch(prefix+r'[a-f0-9]{16,64}', item[key]), 'Invalid resume query identity')
    return f"""SELECT json_build_object(
  'operation', o.id, 'suspension', o.payload->>'resume_from', 'endpoint', e.id,
  'tenant', p.tenant_id, 'timeline', br.timeline_id, 'vmUID', b.vm_uid, 'namespace', b.namespace,
  'vmName', b.vm_name, 'disk', o.payload #>> '{{dsga_creation,image}}',
  'runner', o.payload #>> '{{dsga_creation,vm,runner_image}}', 'flavor', o.payload #>> '{{dsga_creation,flavor_id}}',
  'pg', p.postgres_version, 'state', e.state)
 FROM operations o JOIN endpoints e ON e.id=o.resource_id AND e.project_id=o.project_id
 JOIN projects p ON p.id=e.project_id JOIN branches br ON br.id=e.branch_id AND br.project_id=p.id
 JOIN dsga_creation_bindings b ON b.operation_id=o.id
 JOIN operations gone ON gone.id=o.payload->>'resume_from' AND gone.resource_id=e.id AND gone.project_id=p.id
 JOIN operations previous ON previous.id=gone.payload->>'creation_operation_id' AND previous.project_id=p.id
 WHERE o.payload->>'resume_from'='{item['suspension']}' AND e.id='{item['endpoint']}'
 AND p.id='{item['project']}' AND e.branch_id='{item['branch']}' AND o.action='resume_endpoint_dsga_v1'
 AND o.state='succeeded' AND o.finished_at IS NOT NULL AND o.lease_owner IS NULL AND o.lease_expires_at IS NULL
 AND e.state='active' AND e.workload_kind='neonvm' AND e.deleted_at IS NULL AND b.config_uid IS NOT NULL
 AND e.dsga_runtime_operation_id=o.id
 AND o.payload->>'tenant_id'=p.tenant_id AND o.payload->>'timeline_id'=br.timeline_id
 AND o.payload #> '{{dsga_creation,resume_generation}}'='true'::jsonb
 AND o.payload #> '{{dsga_creation,retain_catalog}}'='true'::jsonb
 AND o.payload #> '{{dsga_creation,storage}}'=previous.payload #> '{{dsga_creation,storage}}'
 AND o.payload #> '{{dsga_creation,credentials}}'=previous.payload #> '{{dsga_creation,credentials}}'
 AND NOT EXISTS (SELECT 1 FROM operations n WHERE n.project_id=p.id AND n.resource_id=e.id
                 AND n.state IN ('queued','running','retry_wait'));"""


def check_resume(item, witness, original, catalog):
    require(witness and witness['suspension'] == item['suspension'] and witness['endpoint'] == item['endpoint']
            and witness['vmUID'] != original['vmUID'] and _UUID.fullmatch(witness['vmUID'])
            and all(witness[key] == original[key] for key in ('tenant', 'timeline', 'namespace', 'vmName'))
            and witness['state'] == 'active', 'Fresh native resume of the exact suspended endpoint is unconfirmed')
    wanted = [r['creation'] for r in catalog['releases'] if r['creation']['postgres_version'] == witness['pg']
              and (r['creation']['flavor_id'] == witness['flavor'] if witness['flavor'] else r['default_flavor'])
              and r['creation']['namespace'] == witness['namespace']]
    require(len(wanted) == 1 and wanted[0]['image'] == witness['disk']
            and wanted[0]['vm']['runner_image'] == witness['runner'], 'Resume froze a different Guest or Runner carrier')
    return witness
