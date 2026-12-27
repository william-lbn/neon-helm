"""In-memory coverage of the coordinator, transition rules and journal. No service I/O."""
from copy import deepcopy
import unittest
from unittest.mock import patch

import standard_gateway_flow as flow
import standard_gateway_journal as journal
import standard_gateway_journal_test as ledger
import standard_gateway_transition as gw
import standard_gateway_transition_test as examples


class _IO:
    def __init__(self, rows):
        self.rows = rows
        self.number = min(rows)
        self.saved = []
        self.sent = []
        self.previews = []
        self.reads = []
        self.outcome = 'SUCCEEDED'
        self.stop_at = self.wrong_id = None
        self.disconnect = self.drift = self.unstable = False
        self.changed_preview = self.changed_proof = False
        self.after_readback = 0

    def inspect(self, revision=None):
        if revision is not None:
            return deepcopy({k: self.rows[revision][k] for k in ('revision', 'chart', 'manifest', 'values')})
        row = deepcopy(self.rows[self.number])
        if self.reads:
            self.after_readback += 1
        if self.drift or self.unstable and self.after_readback == 2:
            row['live']['services']['items'][0]['metadata']['uid'] = 'foreign'
        return row

    def checkpoint(self, state):
        if self.stop_at == state['status']:
            raise RuntimeError('private checkpoint details')
        self.saved.append(deepcopy(state))

    def preview(self, action, chart, values, *, target_revision=None):
        self.previews.append(action)
        target = self.rows[target_revision or self.number + 1]
        if target['chart'] != chart or target['values'] != values:
            raise AssertionError('Wrong preview inputs')
        evidence = gw.digest([action, target_revision, gw.chart_digest(chart), values, self.changed_proof])
        return dict(manifest=b'wrong' if self.changed_preview else target['manifest'], evidenceSHA256=evidence)

    def _submit(self, request_id, action, target=None):
        intent = self.saved[-1]['pending']
        if (request_id, action, target) != (intent['requestID'], intent['action'], intent['targetRevision']):
            raise AssertionError('Missing intent')
        self.sent.append((request_id, action, target))
        self.number += 1
        if self.disconnect:
            raise RuntimeError('private client response')

    def apply(self, request_id, action, chart, values):
        expected = self.rows[self.number + 1]
        if (chart, values) != (expected['chart'], expected['values']):
            raise AssertionError('Wrong apply inputs')
        self._submit(request_id, action)

    def rollback(self, request_id, target_revision):
        self._submit(request_id, 'rollback', target_revision)

    def readback(self, request_id):
        self.reads.append(request_id)
        self.after_readback = 0
        status = self.outcome if any(row[0] == request_id for row in self.sent) else 'UNKNOWN'
        return dict(requestID=self.wrong_id or request_id, status=status,
                    evidenceSHA256=gw.digest([request_id, status]))


class GatewayFlow(unittest.TestCase):
    def setUp(self):
        example = examples.GatewayTransition()
        example.setUp()
        binary, chart, values, manifest, deployed = example.binary_example()
        self.artifact = {k: binary[k] for k in ('chartSHA256', 'elfSHA256', 'image')}
        self.chart = chart
        original = {gw.TEMPLATE: (b'      labels: {app.kubernetes.io/name: {{ $name }}}\n'
                                  b'  selector: {app.kubernetes.io/name: {{ $name }}}\n')}
        # Scope the synthetic package to this in-memory fixture. Exercise the
        # real byte transformations and all manifest, history and traffic checks.
        test_hash = gw.chart_digest(original)
        allowed = patch.dict(gw.ORIGINALS, {test_hash: 'unit-fixture'}, clear=True)
        allowed.start()
        self.addCleanup(allowed.stop)
        labels = gw._chart(original, test_hash)
        selected = gw._selector_chart(labels)
        serving, routed = example.switched()

        def row(number, files, text, live, inputs):
            return dict(revision=number, chart=files, manifest=text.encode(), live=live, values=inputs)

        rows = {7: row(7, original, example.original, example.live, example.values),
                8: row(8, labels, example.target, example.next, example.values),
                9: row(9, selected, routed, serving, example.values),
                10: row(10, chart, manifest, deployed, values)}
        rows[7]['rendered'] = rows[7]['manifest']
        targets = []
        for number, target in ((11, 9), (12, 8), (13, 7)):
            targets.append(target)
            restore = deepcopy(rows[target])
            restore['revision'] = number
            restore['live']['history'] = example.history_rows(number, *targets)
            example.rolled(restore['live'], 3 if target > 7 else 4)
            rows[number] = restore
        self.lock = dict(example.lock, chartSHA256=test_hash)
        scope = journal._scope(self.lock['clusterUID'], example.ns, example.name)
        self.store = ledger._Memory()
        self.log = journal._Journal(scope, self.store)
        self.io = _IO(rows)
        statement = flow.prepare_plan(self.log, self.io, lock=self.lock)
        self.initial = flow.start(self.log, self.io, lock=self.lock, approval=statement,
                                  approval_sha256=gw.digest(statement))

    def prepare(self, action='labels', **kwargs):
        request_id = '%032x' % self.log.state()['sequence']
        return flow.prepare_step(self.log, self.io, action=action, request_id=request_id, **kwargs)

    def submit(self, approval, **kwargs):
        return flow.step(self.log, self.io, approval=approval, approval_sha256=gw.digest(approval), **kwargs)

    def recover(self, **kwargs):
        state = self.log.state()
        return flow.recover(self.log, self.io, previous=state['head'],
                            request_id=state['pending']['requestID'], **kwargs)

    def select(self):
        for action in ('labels', 'selector'):
            proposal, _ = self.prepare(action)
            self.submit(proposal)
        return dict(artifact=self.artifact, chart=self.chart)

    def test_rollout_requires_new_preview_statement_and_retains_original_recovery(self):
        old, _ = self.prepare()
        self.io.rollout_contract_sha256 = '1'*64
        self.assertRaises(ValueError, self.submit, old)
        self.assertFalse(self.io.sent)
        current, _ = flow.prepare_step(self.log, self.io, request_id='a'*32, action='labels')
        self.assertEqual(current, dict(old, requestID='a'*32, rolloutContractSHA256='1'*64))
        self.io.rollout_contract_sha256 = '2'*64
        self.assertRaises(ValueError, self.submit, current)
        self.assertEqual(self.log.state(), self.initial)
        self.io.rollout_contract_sha256 = '1'*64
        self.io.disconnect = True
        self.assertRaises(ValueError, self.submit, current)
        sent = list(self.io.sent)
        self.assertEqual(len(sent), 1)
        self.io.outcome = 'SUCCEEDED'
        recovered = self.recover()
        self.assertEqual(recovered['confirmed']['stage'], 1)
        self.assertEqual(self.io.after_readback, 2)
        self.assertEqual(self.io.sent, sent)
        reverse, _ = self.prepare('rollback')
        self.assertEqual(reverse['rolloutContractSHA256'], '1'*64)
        self.assertEqual(reverse['targetRevision'], self.initial['confirmed']['revision'])

    def test_one_operation_per_approval_and_exact_reverse_order(self):
        self.assertFalse(self.io.sent)
        inputs = self.select()
        proposal, binary = self.prepare('binary', **inputs)
        active = self.submit(proposal, **inputs)
        self.assertEqual(active['status'], 'ACTIVE')
        self.assertEqual(active['binarySHA256'], gw.digest(binary))
        self.assertRaises(ValueError, self.prepare, 'rollback', binary=dict(binary, tlsSecret='other'))
        for stage, number in ((2, 9), (1, 8), (0, 7)):
            proposal, target = self.prepare('rollback', binary=binary)
            self.assertIsNone(target)
            self.assertEqual(proposal['targetRevision'], number)
            final = self.submit(proposal, binary=binary)
            binary = None
            self.assertEqual(final['confirmed']['stage'], stage)
        self.assertEqual(final['status'], 'ROLLED_BACK')
        self.assertEqual([x[1:] for x in self.io.sent], [
            ('labels', None), ('selector', None), ('binary', None),
            ('rollback', 9), ('rollback', 8), ('rollback', 7)])
        self.assertEqual(self.io.saved[-1], self.log.state())
        for marker in (b'tls-gateway', b'NEON_DSGA_', b'agentNamespace', b'kind"', b'binarySha256"'):
            self.assertNotIn(marker, journal._wire(self.io.saved))

    def test_independent_approval_and_every_binding_required(self):
        statement, _ = self.prepare()
        self.assertRaises(ValueError, flow.step, self.log, self.io, approval=statement,
                          approval_sha256=gw.digest('other approval'))
        for change in (dict(scope={}), dict(previous=gw.digest('old')), dict(planSHA256=gw.digest('other')),
                       dict(fromReceiptSHA256=gw.digest('other')), dict(requestID='0' * 32),
                       dict(action='binary'), dict(stage=True), dict(revision=9), dict(targetRevision=7),
                       dict(previewSHA256=gw.digest('other')), dict(bindingSHA256=gw.digest('other')),
                       dict(extra=True)):
            self.assertRaises(ValueError, self.submit, dict(statement, **change))
        self.assertEqual(self.log.state(), self.initial)
        self.assertFalse(self.io.sent)

    def test_plan_must_match_independent_original_lock_and_scope(self):
        log = journal._Journal(self.initial['scope'], ledger._Memory())
        proposal = flow.prepare_plan(log, self.io, lock=self.lock)
        self.assertRaises(ValueError, flow.prepare_plan, log, self.io, lock=dict(self.lock, clusterUID='other'))
        self.assertRaises(ValueError, flow.prepare_plan, log, self.io,
                          lock=dict(self.lock, valuesSHA256=gw.digest('other')))
        self.assertRaises(ValueError, flow.start, log, self.io, lock=self.lock, approval=proposal,
                          approval_sha256=gw.digest('other'))
        altered = dict(proposal, planSHA256=gw.digest('other'))
        self.assertRaises(ValueError, flow.start, log, self.io, lock=self.lock, approval=altered,
                          approval_sha256=gw.digest(altered))
        self.assertEqual(log.state()['status'], 'EMPTY')
        self.assertFalse(self.io.sent)

    def test_preview_must_repeat_exactly_and_release_must_reproduce(self):
        statement, _ = self.prepare()
        self.io.changed_proof = True
        self.assertRaises(ValueError, self.submit, statement)
        self.io.changed_proof = False
        self.io.changed_preview = True
        self.assertRaises(ValueError, self.submit, statement)
        self.io.changed_preview = False
        self.io.rows[7]['rendered'] = self.io.rows[8]['manifest']
        self.assertRaises(ValueError, self.submit, statement)
        self.assertEqual(self.log.state(), self.initial)
        self.assertFalse(self.io.sent)

    def test_missing_intent_checkpoint_stops_before_submission(self):
        statement, _ = self.prepare()
        self.io.stop_at = 'PENDING'
        self.assertRaises(ValueError, self.submit, statement)
        self.assertEqual(self.log.state()['status'], 'PENDING')
        self.io.stop_at = None
        self.assertRaises(ValueError, self.submit, statement)
        self.assertEqual(self.recover()['status'], 'CHECK_ORIGINAL')
        self.assertFalse(self.io.sent)

    def test_unconfirmed_external_result_blocks_next_step(self):
        proposal, _ = self.prepare()
        save = self.io.checkpoint

        def checkpoint(state):
            if state['lastResult'] is not None:
                raise RuntimeError('unconfirmed external result')
            save(state)

        self.io.checkpoint = checkpoint
        self.assertRaises(ValueError, self.submit, proposal)
        self.assertEqual(self.log.state()['confirmed']['stage'], 1)
        self.assertEqual(self.io.saved[-1]['status'], 'PENDING')
        following, _ = self.prepare('selector')
        self.assertRaises(ValueError, self.submit, following)
        self.assertRaises(ValueError, self.submit, proposal)
        self.assertEqual(len(self.io.sent), 1)
        self.io.checkpoint = save
        self.assertEqual(self.submit(following)['confirmed']['stage'], 2)
        self.assertEqual([row[1] for row in self.io.sent], ['labels', 'selector'])

    def test_fresh_read_blocks_changes_between_preview_and_apply(self):
        statement, _ = self.prepare()
        save = self.io.checkpoint

        def checkpoint(state):
            save(state)
            self.io.drift = state['status'] == 'PENDING'

        self.io.checkpoint = checkpoint
        self.assertRaises(ValueError, self.submit, statement)
        self.assertEqual(self.log.state()['status'], 'PENDING')
        self.assertFalse(self.io.sent)

    def test_lost_response_original_id_only_no_redispatch(self):
        statement, _ = self.prepare()
        self.io.disconnect = True
        with self.assertRaises(ValueError) as error:
            self.submit(statement)
        self.assertNotIn('private', str(error.exception))
        pending = self.log.state()
        self.assertEqual(pending['status'], 'PENDING')
        old_previews = list(self.io.previews)
        self.assertRaises(ValueError, self.submit, statement)
        self.assertRaises(ValueError, flow.recover, self.log, self.io,
                          previous=pending['head'], request_id='a' * 32)
        self.assertRaises(ValueError, flow.recover, self.log, self.io,
                          previous=statement['previous'], request_id=statement['requestID'])
        self.assertFalse(self.io.reads)
        self.io.wrong_id = 'f' * 32
        self.assertRaises(ValueError, self.recover)
        self.io.wrong_id = None
        self.io.outcome = 'UNKNOWN'
        check = self.recover()
        self.assertEqual(check['status'], 'CHECK_ORIGINAL')
        self.assertEqual(check, self.recover())
        self.io.outcome = 'SUCCEEDED'
        recovered = self.recover()
        self.assertEqual(recovered['lastResult']['intentSHA256'], pending['head'])
        self.assertEqual(self.io.after_readback, 2)
        self.assertEqual(self.io.previews, old_previews)
        self.assertEqual(len(self.io.sent), 1)

    def test_failed_original_is_terminal_even_if_observed_release_advanced(self):
        statement, _ = self.prepare()
        self.io.outcome = 'FAILED'
        failed = self.submit(statement)
        self.assertEqual(failed['status'], 'FAILED')
        self.assertEqual(failed['confirmed'], self.initial['confirmed'])
        self.assertRaises(ValueError, self.recover)
        self.assertRaises(ValueError, self.prepare, 'selector')
        self.assertEqual(len(self.io.sent), 1)

    def test_binary_recovery_needs_exact_binding_and_two_live_observations(self):
        inputs = self.select()
        proposal, target = self.prepare('binary', **inputs)
        self.io.unstable = True
        self.assertRaises(ValueError, self.submit, proposal, **inputs)
        self.assertEqual(self.log.state()['status'], 'PENDING')
        self.io.unstable = False
        self.assertRaises(ValueError, self.recover)
        self.assertRaises(ValueError, self.recover, binary=dict(target, elfSHA256=gw.digest('other')))
        self.assertEqual(self.recover(binary=target)['status'], 'ACTIVE')
        self.assertEqual(len(self.io.sent), 3)

    def test_bad_historical_content_does_not_retarget_rollback(self):
        self.select()
        statement, _ = self.prepare('rollback')
        self.assertRaises(ValueError, self.submit, dict(statement, targetRevision=7))
        self.io.rows[8]['manifest'] = self.io.rows[7]['manifest']
        self.assertRaises(ValueError, self.submit, statement)
        self.assertEqual(len(self.io.sent), 2)

    def test_rollback_after_lost_response_reads_only_original_revision(self):
        inputs = self.select()
        proposal, binary = self.prepare('binary', **inputs)
        self.submit(proposal, **inputs)
        rollback, _ = self.prepare('rollback', binary=binary)
        self.io.disconnect = True
        self.assertRaises(ValueError, self.submit, rollback, binary=binary)
        self.assertRaises(ValueError, self.submit, rollback, binary=binary)
        result = self.recover()
        self.assertEqual(result['status'], 'REVERSING')
        self.assertEqual(result['confirmed']['stage'], 2)
        self.assertEqual(self.io.reads[-1], rollback['requestID'])
        self.assertEqual(self.io.sent[3:], [(rollback['requestID'], 'rollback', 9)])
