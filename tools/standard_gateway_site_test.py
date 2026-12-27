"""Site binding cases for the standard chart CI. No real cluster commands."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import standard_gateway_flow as flow
import standard_gateway_helm as helm
import standard_gateway_site as adapter
import standard_gateway_transition as gw
import standard_contract as standard


class InstalledGateway(unittest.TestCase):
    def test_initial_install_requires_complete_original_inputs(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            state = root / 'install'
            state.mkdir(mode=0o700)
            tools = root / 'original' / 'tools'
            tools.mkdir(parents=True)
            tool = tools / 'standard-site.py'
            tool.write_bytes(b'# initial tool')
            for name in ('kubeconfig', 'catalog', 'values'):
                (root/name).write_bytes(b'{}')
            chart = root / 'chart'
            chart.mkdir()
            (chart/'Chart.yaml').write_bytes(b'name: gateway')
            config = dict(apiVersion='neon-standard-site/v1', name='example', namespaces=dict(workload='area'),
                          kubeconfig=str(root/'kubeconfig'), catalogTemplate='catalog',
                          releases=dict(gateway=dict(release='gateway', values='values', chart='chart')))
            site_file = root / 'site.json'
            site_file.write_text(json.dumps(config))
            report = dict(apiVersion='neon-standard-site-receipt/v1', site='example', status='installed',
                          clusterUID='cluster', inputSHA256=helm._digest_file(site_file),
                          inputSet=standard.input_manifest(site_file, config, tools=tool))
            receipt = state / 'receipt.json'
            receipt.write_text(json.dumps(report))
            doc = dict(receiptSHA256=helm._digest_file(receipt), state=str(state), originalTools=str(tool),
                       site=str(site_file), tools=dict(kubeconfigSHA256=helm._digest_file(root/'kubeconfig')),
                       lock=dict(release='gateway', namespace='area', clusterUID='cluster'))
            with self.assertRaises(ValueError), adapter._installed(doc):
                self.fail('A read initialized a missing lock')
            self.assertFalse((state/'lock').exists())
            with adapter._installed(doc, initialize=True) as (site, check):
                self.assertTrue(site.readonly)
                check()
                with self.assertRaises(BlockingIOError), adapter._site_lock(state, initialize=True):
                    self.fail('Reentrant site lock')
            with adapter._installed(doc) as (_, check):
                check()
            (root/'values').write_bytes(b'{"changed":true}')
            with self.assertRaises(RuntimeError), adapter._installed(doc):
                self.fail('Changed original values accepted')

    def test_reject_replaced_or_linked_lock(self):
        with TemporaryDirectory() as directory:
            state = Path(directory).resolve()
            with self.assertRaises(ValueError), adapter._site_lock(state, initialize=True):
                (state/'lock').rename(state/'moved')
                (state/'lock').touch(mode=0o600)
            (state/'lock').unlink()
            (state/'lock').symlink_to(state/'moved')
            with self.assertRaises(ValueError), adapter._site_lock(state, initialize=True):
                self.fail('Alias accepted')

    def test_independent_outcome_only_matches_original_claim(self):
        rid, intent, claim = 'a'*32, 'b'*64, 'c'*64
        row = dict(requestID=rid, intentSHA256=intent, claimSHA256=claim,
                   status='SUCCEEDED', evidenceSHA256='d'*64)
        req = dict(requestID=rid, previous='e'*64)
        self.assertRaises(ValueError, adapter._lookup, row, 'preview', req)
        lookup = adapter._lookup(row, 'recover', req)
        self.assertEqual(lookup(rid, intent, claim), row)
        self.assertRaises(ValueError, lookup, '1'*32, intent, claim)
        self.assertRaises(ValueError, lookup, rid, '1'*64, claim)
        self.assertRaises(ValueError, lookup, rid, intent, '1'*64)


class SiteGateway(unittest.TestCase):
    def _rollout(self):
        scope = dict(clusterUID='cluster', namespace='ns', release='gateway')
        lock = dict(scope, revision=2)
        plan = dict(original=lock)
        approval = gw.digest(dict(scope=scope, action='plan', previous='b'*64, planSHA256=gw.digest(plan)))
        event = dict(sequence=1, kind='plan', previous='b'*64, body=dict(plan=plan, approvalSHA256=approval))
        checkpoint = dict(sequence=2, previous='c'*64, kind='checkpoint', body=event)
        envelope = dict(schema='standard-gateway-site/v2', previousContract='/review/original.json',
                        previousContractSHA256='a'*64, planSHA256=gw.digest(plan), planApprovalSHA256=approval,
                        planHeadSHA256=gw.digest(event), witnessSHA256=gw.digest(checkpoint),
                        readTimeoutSeconds=12, writeTimeoutSeconds=123)
        return envelope, lock, dict(state=dict(scope=scope, plan=plan)), [event], [checkpoint]

    def test_rollout_contract_has_no_inherited_or_implicit_budget(self):
        doc, *_ = self._rollout()
        pin = adapter._rollout_pin(doc)
        self.assertEqual(pin, adapter.sha256(helm._wire(doc) + b'\n').hexdigest())
        self.assertNotEqual(pin, adapter._rollout_pin(dict(doc, writeTimeoutSeconds=124)))
        for field in ('writeTimeoutSeconds', 'readTimeoutSeconds'):
            self.assertRaises(ValueError, adapter._rollout_pin, {k: v for k, v in doc.items() if k != field})
            for value in (False, 1.5, '60', 0, -1, None):
                self.assertRaises(ValueError, adapter._rollout_pin, dict(doc, **{field: value}))
        self.assertRaises(ValueError, adapter._rollout_pin, dict(doc, witness='/alternate'))
        self.assertRaises(ValueError, adapter._rollout_pin, dict(doc, previousContractSHA256='0'*64))

    def test_rollout_binds_confirmed_plan_and_external_checkpoint(self):
        doc, lock, cursor, history, rows = self._rollout()
        adapter._lineage(doc, lock, cursor, history, rows)
        for key in ('planHeadSHA256', 'planSHA256', 'planApprovalSHA256', 'witnessSHA256'):
            self.assertRaises(ValueError, adapter._lineage, dict(doc, **{key: '1'*64}), lock, cursor, history, rows)
        self.assertRaises(ValueError, adapter._lineage, doc, dict(lock, revision=3), cursor, history, rows)
        self.assertRaises(ValueError, adapter._lineage, doc, lock, cursor, history, [])
        self.assertRaises(ValueError, adapter._lineage, doc, lock, cursor, history, rows + rows)

    def test_recorded_intent_cannot_switch_contract_or_budget(self):
        doc, lock, cursor, history, rows = self._rollout()
        body = dict(action='labels', requestID='1'*32, previewSHA256='e'*64)
        review = dict(body, previous=doc['planHeadSHA256'], scope=cursor['state']['scope'])
        entry = dict(kind='intent', previous=doc['planHeadSHA256'], sequence=2,
                     body=dict(body, approvalSHA256=gw.digest(review)))
        self.assertRaises(ValueError, adapter._lineage, doc, lock, cursor, history + [entry], rows)
        reviewed = dict(review, rolloutContractSHA256=adapter._rollout_pin(doc))
        bound = dict(entry, body=dict(body, approvalSHA256=gw.digest(reviewed)))
        adapter._lineage(doc, lock, cursor, history + [bound], rows)
        for change in (dict(writeTimeoutSeconds=124), dict(readTimeoutSeconds=13),
                       dict(previousContractSHA256='2'*64)):
            self.assertRaises(ValueError, adapter._lineage, dict(doc, **change), lock, cursor, history + [bound], rows)

    def test_recovery_requires_claim_and_exact_independent_outcome(self):
        rid = '4'*32
        req = dict(requestID=rid, previous='5'*64)
        cursor = dict(request=rid, intent='6'*64, claim='7'*64, returned=None,
                      state=dict(status='CHECK_ORIGINAL', head=req['previous']), observation=None)
        evidence = dict(requestID=rid, intentSHA256=cursor['intent'], claimSHA256=cursor['claim'],
                        status='SUCCEEDED', evidenceSHA256='8'*64)
        check = adapter._recovery_reference
        self.assertRaises(ValueError, check, cursor, req)
        self.assertRaises(ValueError, check, dict(cursor, claim=None), req, evidence)
        self.assertRaises(ValueError, check, cursor, dict(req, previous=cursor['intent']), evidence)
        self.assertRaises(ValueError, check, cursor, dict(req, requestID='a'*32), evidence)
        for drift in (dict(requestID='f'*32), dict(intentSHA256='2'*64), dict(claimSHA256='e'*64),
                      dict(evidenceSHA256='0'*64), dict(status='UNKNOWN'), dict(manifest='unused')):
            self.assertRaises(ValueError, check, cursor, req, dict(evidence, **drift))
        self.assertEqual(check(cursor, req, evidence), check(cursor))
        self.assertEqual(check(cursor, req, dict(evidence, status='FAILED')), check(cursor))
        returned = dict(cursor, returned='9'*64)
        self.assertEqual(check(returned, req), check(returned))
        self.assertRaises(ValueError, check, returned, req, evidence)
        observed = dict(cursor, observation=dict(body=dict(status='SUCCEEDED')))
        self.assertEqual(check(observed, req), check(observed))
        self.assertRaises(ValueError, check, observed, req, evidence)

    def test_preview_has_no_authority(self):
        request = dict(requestID='f'*32, action='labels')
        adapter._request('preview', request, None)
        for operation, doc, authorization in [
            ('preview', request, gw.digest(request)),
            ('authorize', request, None),
            ('authorize', dict(request, action='binary'), gw.digest(request)),
            ('recover', request, None),
            ('preview', dict(request, install=True), None),
            ('status', request, None),
            ('plan', request, None),
            ('preview', dict(request, action='replace'), None),
            ('authorize', {}, '1'*64),
        ]:
            with self.subTest(operation=operation, doc=doc), self.assertRaises(ValueError):
                adapter._request(operation, doc, authorization)

    def test_explicit_approval_recomputes_full_request(self):
        request = dict(requestID='a'*32, previous='b'*64, action='selector')
        pin = gw.digest(request)
        adapter._request('authorize', request, pin)
        with self.assertRaises(ValueError):
            adapter._request('authorize', dict(request, previous='c'*64), pin)

    def test_recovery_rejects_replacement_request_and_writer(self):
        old = '3'*32
        previous = '4'*64
        state = dict(head=previous, pending=dict(action='labels',requestID=old))
        log = SimpleNamespace(state=lambda: state)
        site = SimpleNamespace(readonly=True)
        with patch.object(flow, 'step') as writer, patch.object(flow, 'recover') as recover:
            for request in [dict(previous=previous,requestID='1'*32), dict(previous='2'*64,requestID=old)]:
                with self.assertRaises(ValueError):
                    adapter._dispatch(site, log, None, {}, 'recover', request, None)
            recover.assert_not_called()
            writer.assert_not_called()
        self.assertTrue(site.readonly)

    def test_previous_intent_never_becomes_a_new_preview(self):
        log = SimpleNamespace(state=lambda:dict(pending={'requestID':'3'*32}))
        with self.assertRaises(ValueError):
            adapter._dispatch(None,log,None,{},'preview',dict(action='labels',requestID='6'*32),None)

    def test_writer_restored_after_unconfirmed_return(self):
        site = SimpleNamespace(readonly=True, state=None)
        log = SimpleNamespace(state=lambda:dict(pending=None,plan=dict(original={})))
        request = dict(action='selector', requestID='7'*32)
        with patch.object(flow, 'step', side_effect=RuntimeError) as writer:
            with self.assertRaises(RuntimeError):
                adapter._dispatch(site, log, SimpleNamespace(archives=None), dict(lock={},artifact={}),
                                  'authorize', request, gw.digest(request))
            writer.assert_called_once()
        self.assertTrue(site.readonly)

    def test_binary_recovery_cannot_change_a_saved_binding(self):
        data = dict(environment={'TEST':'allowed'}, tlsSecret='bundle')
        pin = gw.digest(data)
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(adapter._binding(root, pin, data), data)
            self.assertEqual(adapter._binding(root, pin), data)
            with self.assertRaises(ValueError):
                adapter._binding(root, pin, dict(data, tlsSecret='other'))
            saved, = root.iterdir()
            saved.write_bytes(b'{}')
            with self.assertRaises(ValueError):
                adapter._binding(root, pin, data)
            self.assertEqual(saved.read_bytes(), b'{}')

    def test_status_omits_environment_and_credentials(self):
        row = adapter._status(dict(head='0'*64, pending=None, confirmed=dict(stage=3,revision=12),
                                   status='ACTIVE', sequence=7, runtime={'do-not-print':True}))
        self.assertEqual(set(row), {'head','sequence','status','stage','revision','unresolvedRequest'})

    def test_contract_and_original_tool_are_both_required(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            file = root/'tool'
            file.write_bytes(b'{}')
            pin = helm._digest_file(file)
            self.assertEqual(adapter._document(file,pin), {})
            link = root/'alias'
            link.symlink_to(file)
            with self.assertRaises((ValueError,RuntimeError)):
                adapter._path(str(link))
            file.write_bytes(b'{"unexpected":true}')
            with self.assertRaises(ValueError):
                adapter._document(file,pin)
            with self.assertRaises(ValueError):
                adapter._contract({})
