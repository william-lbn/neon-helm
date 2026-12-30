"""Data-only checks for first-birth qualification and fresh installation."""
from copy import deepcopy
from pathlib import Path
import json
import tempfile
import unittest

from standard_compute_compact import CONTRACT, project
from standard_compute_compact_test import inputs
from standard_compute_profiles import POOL, ROLES, canonical_sha, identity, select_profiles, site_row
from standard_compute_promotion import (
    MODE, SOURCES, TEMPLATE, bind_pool, business_checksum, check_facts, check_outcome, check_unique, digest,
    original, reconstruct, verify_package, CHOICES, measured_rows, _live_base, _reader_passed,
)
from standard_release_profile import PLACEHOLDER, encode


def example(pg=17):
    template, choice, material = inputs(pg, 500 if pg == 17 else 750, 1024 if pg == 17 else 1280)
    # Relocation affects only the site. Test the ordinary matrix remains present.
    ordinary, = (r for r in template['releases'] if identity(r) == (pg, 'standard'))
    ordinary['compute_sizing'] = dict(protocol_version=1)
    prefix = 'qualification.invalid/registry/'
    public = json.loads(encode(template).decode().replace(PLACEHOLDER, prefix))
    for item in public['releases']:
        item['region'] = 'site-region'
        c = item['creation']
        c['namespace'] = 'trial-site'
        c['storage']['credential_namespace'] = 'trial-site'
        vm = c['vm']
        names = ['first-host', 'next-host']
        vm['placement']['allowed_node_names'] = names
        vm['generic_guest']['supply']['host_leases'] = [
            dict(namespace=c['namespace'], name='neon-dsga-host-'+n) for n in names]
    for k in ('guest', 'kernel', 'runner', 'qualifier'):
        material[0][k] = material[0][k].replace(PLACEHOLDER, prefix)
    choice['region'] = 'site-region'
    trial, binding = project(public, choice, material)
    extra = trial['releases'][-1]
    vm = extra['creation']['vm']
    vm['placement']['allowed_node_names'] = ['next-host']
    del vm['generic_guest']['supply']['host_leases'][0]
    raw = encode(trial)
    contract = dict(apiVersion=CONTRACT, region=choice['region'], compact=binding,
                    namespace='trial-site', bounds=extra['bounds'], nodes=['next-host'], candidateSHA256=digest(raw),
                    project='project-one', postgresVersion=pg, flavor=choice['id'])
    return template, public, dict(contract=contract, candidateJSON=raw.decode()), choice, material


def binding(lock, template, row):
    pg, flavor = identity(row)
    pool = dict(apiVersion=MODE, baseSHA256=digest(encode(template)), profiles=[dict(
        row=row, qualificationSHA256='b'*64, sources={k:'1'*64 for k in SOURCES.split()},
        originals={k:'2'*64 for k in ROLES})])
    record = dict(apiVersion=MODE, count=1, manifestSHA256='7'*64, parentLockSHA256=digest(encode(lock)),
                  poolSHA256=digest(encode(pool)), effectiveCatalogSHA256=canonical_sha(template),
                  controlCommit=lock['controlPlaneCommit'], apiWorkerImage='api@sha256:'+'6'*64,
                  retainedRowsSHA256={f'{pg}/{flavor}':'c'*64})
    lock['qualifiedComputeProfiles'] = record
    return record, pool


class CompactChoice(unittest.TestCase):
    """Only data transformations. Private startup and SQL qualification stay mandatory."""

    @staticmethod
    def row(cpu, pg=17, memory=1024):
        catalog, selected, material = inputs(pg, cpu, memory)
        return project(catalog, selected, material)[0]['releases'][-1]

    def test_contiguous_measured_values_only(self):
        for pg in (17, 18):
            rows = [self.row(cpu, pg) for cpu in (750, 1000, 500)]
            frozen = encode(rows)
            key = identity(rows[0])
            offer = measured_rows(CHOICES, rows)[key]
            self.assertEqual(offer, measured_rows(CHOICES, rows[::-1])[key])
            self.assertEqual(offer['bounds'], dict(rows[-1]['bounds'], max_cpu_milli=1000))
            self.assertEqual(offer['compute_sizing']['default_bounds'], rows[-1]['bounds'])
            self.assertEqual(offer['compute_sizing']['runner_floor'],
                             rows[-1]['creation']['vm']['runner_pod_resources'])
            self.assertEqual(offer['creation'], rows[1]['creation'])
            offer['compute_sizing']['runner_floor'].clear()
            offer['creation']['vm'].clear()
            self.assertEqual(encode(rows), frozen)

    def test_no_interpolation_or_disguised_duplicates(self):
        for cpus in ((500, 1000), (500, 500), (500, 750, 750, 1000)):
            rows = [self.row(cpu) for cpu in cpus]
            with self.assertRaises(ValueError):
                measured_rows(CHOICES, rows)

    def test_one_measurement_stays_exact_and_old_format_remains_strict(self):
        first = self.row(750)
        for version in (MODE, CHOICES):
            self.assertEqual(measured_rows(version, [first]), {identity(first): first})
        with self.assertRaises(ValueError):
            measured_rows(MODE, [first, self.row(1000)])
        independent = self.row(500, 18, 1280)
        self.assertEqual(len(measured_rows(CHOICES, [first, independent])), 2)

    def test_inconsistent_quota_or_unqualified_default(self):
        for field in ('cpu', 'max', 'request', 'limit', 'default', 'contract', 'sizing'):
            row = self.row(750)
            vm = row['creation']['vm']
            if field == 'cpu':
                vm['compact_boot']['cpu_millicores'] = 1000
            elif field == 'max':
                row['bounds']['max_cpu_milli'] = 1000
            elif field == 'request':
                vm['runner_pod_resources']['cpu_request_milli'] = 500
            elif field == 'limit':
                vm['runner_pod_resources']['cpu_limit_milli'] = 1000
            elif field == 'default':
                row['default_flavor'] = True
            elif field == 'contract':
                vm['runtime_contract_version'] = True
            else:
                row['compute_sizing'] = {}
            with self.assertRaises(ValueError):
                measured_rows(CHOICES, [row])

    def test_material_budget_placement_and_memory_must_match(self):
        before = self.row(500)
        for field in ('image', 'kernel', 'memory', 'pod', 'selection', 'budget'):
            row = self.row(750, memory=1280 if field == 'memory' else 1024)
            vm = row['creation']['vm']
            if field == 'image':
                row['creation']['image'] += '-different'
            elif field == 'kernel':
                vm['compact_boot']['kernel_sha256'] = '6'*64
            elif field == 'pod':
                vm['runner_pod_resources']['memory_request_bytes'] += 1
                vm['runner_pod_resources']['memory_limit_bytes'] += 1
            elif field == 'selection':
                vm['placement']['allowed_node_names'] = ['unreviewed']
            elif field == 'budget':
                row['creation']['budget']['maximum_buffer_bytes'] += 8192
            with self.assertRaises(ValueError):
                measured_rows(CHOICES, [before, row])

    def test_reopen_uses_verified_measurements_not_last_row(self):
        # Test the package reader with a temporary unit-only catalog. It cannot
        # create receipts, authorize a release or run the private qualification.
        template, _, _ = inputs()
        for r in template['releases']:
            r.pop('compute_sizing', None)
        lock = dict(controlPlaneCommit='a'*40, dualFlavorRelease=dict(
            source=dict(controlPlaneCommit='a'*40), workloadImages=dict(apiWorker='api@sha256:'+'6'*64)))
        approved, pool = binding(lock, template, self.row(750))
        approved['apiVersion'] = pool['apiVersion'] = CHOICES
        extra = deepcopy(pool['profiles'][0])
        extra['row'] = self.row(500)
        for table in ('sources', 'originals'):
            extra[table] = {k:digest(k.encode()) for k in extra[table]}
        pool['profiles'].append(extra)
        approved['poolSHA256'] = digest(encode(pool))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve(strict=True)
            profile = root/'profiles/standard-site'
            profile.mkdir(parents=True)
            for path, value in ((profile/TEMPLATE, template), (profile/POOL, pool),
                                (root/'standard-source-lock.json', lock)):
                path.write_bytes(encode(value))
            verify_package(root, approved['manifestSHA256'], approved)
            selection = dict(postgresVersion=17, id='compact-trial')
            offer = select_profiles(profile, template, [selection])['releases'][-1]
            self.assertEqual(offer['bounds']['max_cpu_milli'], 750)
            self.assertEqual(offer['bounds']['min_cpu_milli'], 500)
            self.assertEqual(offer['compute_sizing']['default_bounds'], extra['row']['bounds'])
        for table, field in [('originals','cpu'), ('originals','pod'), ('sources','operation'), ('sources','sql')]:
            same = deepcopy(pool)
            same['profiles'][1][table][field] = same['profiles'][0][table][field]
            record = dict(approved, poolSHA256=digest(encode(same)))
            with self.assertRaises(ValueError):
                bind_pool(dict(lock, qualifiedComputeProfiles=record), record, template, same)


class LiveProfileInput(unittest.TestCase):
    """Only file and value contracts. Real programs and birth evidence stay on the cluster."""

    def test_round_trip_uses_the_whole_placement_pool(self):
        _, public, values, choice, material = example()
        raw = encode(public)
        retained, template = _live_base(raw, digest(raw))
        _, full = reconstruct(template, retained, values, choice, material)
        ordinary, = [r for r in public['releases'] if identity(r) == (choice['postgresVersion'], 'standard')]
        hosts = lambda r: r['creation']['vm']['placement']['allowed_node_names']
        self.assertEqual(hosts(full), hosts(ordinary))
        self.assertGreater(len(hosts(full)), len(values['contract']['nodes']))
        self.assertEqual(raw, encode(retained))
        self.assertEqual(full['bounds'], values['contract']['bounds'])
        self.assertFalse(full['default_flavor'])

    def test_exact_catalog_even_if_json_is_equivalent(self):
        _, public, *_ = example()
        raw = encode(public)
        with self.assertRaises(ValueError):
            _live_base(raw + b' ', digest(raw))

    def test_incomplete_or_already_extended_catalog_fails(self):
        _, public, *_ = example()
        for rows in (public['releases'][:-1], public['releases'] + public['releases'][:1],
                     public['releases'][1:] + public['releases'][1:2]):
            raw = encode(dict(public, releases=rows))
            with self.subTest(length=len(rows)), self.assertRaises(ValueError):
                _live_base(raw, digest(raw))

    def test_no_change_of_pull_project(self):
        _, public, *_ = example()
        vm = public['releases'][0]['creation']['vm']
        vm['kernel_image'] = 'other.invalid/changed/' + vm['kernel_image'].rsplit('/', 1)[-1]
        raw = encode(public)
        with self.assertRaises(ValueError):
            _live_base(raw, digest(raw))

    def test_no_empty_or_skipped_reader_success(self):
        case = 'TestOriginalCompactComputeRelease'
        for message in ('PASS\n', 'testing: warning: no tests to run\nPASS\n',
                        f'=== RUN   {case}\n--- SKIP: {case} (0.00s)\nPASS\n',
                        f'=== RUN   {case}\n--- FAIL: {case} (0.00s)\nFAIL\n',
                        f'=== RUN   {case}\n--- PASS: {case}Extra (0.00s)\nPASS\n'):
            with self.subTest(message=message):
                self.assertFalse(_reader_passed(message.encode(), case))


class CompactPromotion(unittest.TestCase):
    def test_portable_profiles_do_not_retain_the_trial_host(self):
        for pg in (17, 18):
            args = example(pg)
            template, public, values, _, _ = args
            snapshot = encode(args)
            portable, installed = reconstruct(*args)
            self.assertEqual(encode(args), snapshot)
            self.assertNotIn('compute_sizing', portable)
            for token in (b'trial-site', b'qualification.invalid', b'next-host', b'first-host', b'site-region'):
                self.assertNotIn(token, encode(portable))
            self.assertEqual(installed['creation']['vm']['placement']['allowed_node_names'],
                             ['first-host', 'next-host'])
            self.assertEqual(values['contract']['nodes'], ['next-host'])
            regular, = (r for r in public['releases'] if identity(r) == (pg, 'standard'))
            self.assertEqual(site_row(portable, regular), installed)
            self.assertEqual(identity(portable), (pg, 'compact-trial'))
            self.assertEqual(len(template['releases']), 4)

    def test_original_wiring_and_contract_must_agree(self):
        for key in ('placement', 'digest', 'issuer', 'cpu', 'template', 'image', 'binding', 'budget'):
            args = example()
            template, public, values, _, material = args
            if key == 'placement':
                values['contract']['nodes'] = ['first-host']
            elif key == 'digest':
                values['candidateJSON'] += '\n'
            elif key == 'issuer':
                public['releases'][0]['creation']['vm']['service_account'] = 'other'
            elif key == 'cpu':
                material[0]['shape']['cpuMilli'] = 750
            elif key == 'template':
                template['releases'][0]['creation']['vm']['scheduler_name'] = 'other'
            elif key == 'image':
                material[0]['kernel'] = 'other/project/kernel@sha256:' + '5'*64
            elif key == 'binding':
                values['contract']['compact']['nativeSHA256'] = 'e'*64
            else:
                values['contract']['bounds']['min_memory_mib'] += 1
            with self.assertRaises(ValueError, msg=key):
                reconstruct(*args)

    def test_actual_pod_and_native_measurements_are_required(self):
        args = example(18)
        _, row = reconstruct(*args)
        c = row['creation']
        plan = dict(c, compute_instance_id='original', incarnation='original-generation')
        vm = c['vm']
        facts = dict(cpu=750, memory=1280<<20, slot=16<<20, podMemory=4352<<20, podMemoryLimit=4352<<20,
                     compute=plan['compute_instance_id'], incarnation=plan['incarnation'], namespace=c['namespace'],
                     guest=c['image'], kernel=vm['kernel_image'], runner=vm['runner_image'], limits=vm['resource_limits'],
                     initialBuffers=256, maxBuffers=16384, qualificationSHA256='8'*64)
        check_facts(args[3], row, plan, facts)
        for k, v in facts.items():
            changed = v+1 if type(v) is int else ({} if type(v) is dict else 'other')
            with self.assertRaises(ValueError, msg=k):
                check_facts(args[3], row, plan, dict(facts, **{k:changed}))

    def test_no_cross_order_sql_or_accepted_only(self):
        args = example()
        contract = args[2]['contract']
        plan = dict(postgres_version=17, flavor_id='compact-trial', namespace='trial-site', credentials={'uid':'ref'})
        raw = encode(plan)
        accepted = dict(project=contract['project'], operation='op', status='accepted',
                        frozenPlanSHA256=digest(raw), candidateSHA256=contract['candidateSHA256'])
        payload = dict(project_id=accepted['project'], endpoint_id='endpoint', dsga_creation=plan)
        operation = dict(projectID=accepted['project'], operationID='op', operationStatus='succeeded')
        sql = dict(projectID=accepted['project'], endpointID='endpoint', postgresVersion=17,
                   status='completed', sql='PASS', actualVersionNum='170002', pgTLSMode='verify-full',
                   proxyClientTLSMode='verify-full', rowCount=10000, sumID=50005000, dataChecksum=business_checksum())
        params = (args[3], contract, plan, raw, accepted, payload, operation, sql)
        check_outcome(*params)
        for index, key, value in (
            (4, 'project', 'other'), (4, 'frozenPlanSHA256', 'a'*64), (5, 'dsga_creation', {}),
            (6, 'operationID', 'other'), (6, 'operationStatus', 'running'), (7, 'endpointID', 'other'),
            (7, 'sql', 'NOT_COMPLETE'), (7, 'actualVersionNum', '180001'), (7, 'proxyClientTLSMode', 'require'),
            (7, 'dataChecksum', '0'*32), (7, 'sumID', 49995000)):
            changed = list(params)
            changed[index] = dict(changed[index], **{key:value})
            with self.assertRaises(ValueError, msg=key):
                check_outcome(*changed)

    def test_no_reuse_of_original_objects(self):
        witness = dict(project='p', operation='o', compute='c', plan='a', nonce='n', vm='v', pod='q', profile='r')
        seen = set()
        check_unique(seen, witness)
        for key in witness:
            another = {k:v+'2' for k,v in witness.items()}
            another[key] = witness[key]
            with self.assertRaises(ValueError, msg=key):
                check_unique(seen, another)

    def test_pool_rejects_changed_release_and_missing_provenance(self):
        args = example()
        row, _ = reconstruct(*args)
        lock = dict(controlPlaneCommit='a'*40)
        approved, pool = binding(lock, args[0], row)
        bind_pool(lock, approved, args[0], pool)
        for mutation in ('parent', 'selection', 'original', 'sizing', 'count', 'legacy'):
            l, b, t, p = deepcopy((lock, approved, args[0], pool))
            if mutation == 'parent':
                l['helmCommit'] = 'b'*40
            elif mutation == 'selection':
                p['profiles'][0]['row']['creation']['flavor_id'] = 'other'
            elif mutation == 'original':
                del p['profiles'][0]['originals']['pod']
            elif mutation == 'sizing':
                del t['releases'][0]['compute_sizing']
            elif mutation == 'count':
                b['count'] = True
            else:
                p['apiVersion'] = 'neon-qualified-compute-pool/v1'
            with self.assertRaises(ValueError, msg=mutation):
                bind_pool(l, b, t, p)

    def test_private_manifest_cannot_escape_its_evidence_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve(strict=True)
            doc = encode({'release': 'a'})
            (root/'original.json').write_bytes(doc)
            pin = digest(doc)
            ref = dict(path='original.json', sha256=pin)
            self.assertEqual(original(root, ref)[2], doc)
            for name in ('../original.json', '/original.json', './original.json', 'a//original.json', 'a\\original.json'):
                with self.assertRaises(ValueError):
                    original(root, dict(path=name, sha256=pin))
            with self.assertRaises(ValueError):
                original(root, dict(ref, sha256=None))

    def test_reopen_and_select_by_version_and_id(self):
        args = example(18)
        row, _ = reconstruct(*args)
        # Package the portable baseline instead of the private site snapshot.
        template = deepcopy(args[0])
        for r in template['releases']:
            r.pop('compute_sizing', None)
        lock = dict(controlPlaneCommit='a'*40, dualFlavorRelease=dict(
            source=dict(controlPlaneCommit='a'*40), workloadImages=dict(apiWorker='api@sha256:'+'6'*64)))
        approved, pool = binding(lock, template, row)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve(strict=True)
            profile = root/'profiles/standard-site'
            profile.mkdir(parents=True)
            for path, value in ((profile/TEMPLATE, template), (profile/POOL, pool), (root/'standard-source-lock.json', lock)):
                path.write_bytes(encode(value))
            verify_package(root, approved['manifestSHA256'], approved)
            selection = dict(postgresVersion=18, id='compact-trial')
            result = select_profiles(profile, template, [selection])
            self.assertEqual(result['releases'], template['releases']+[row])
            for invalid in ([selection, selection], [dict(selection, postgresVersion=17)]):
                with self.assertRaises(ValueError):
                    select_profiles(profile, template, invalid)
            (profile/POOL).write_bytes(encode(pool) + b' ')
            with self.assertRaises(ValueError):
                verify_package(root, approved['manifestSHA256'], approved)
