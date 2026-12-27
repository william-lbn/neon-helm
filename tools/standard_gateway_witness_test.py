"""Witness contracts for CI. No Helm command, product service or cluster."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import standard_gateway_journal as journal
import standard_gateway_journal_test as ledger
import standard_gateway_transition as gw
import standard_gateway_witness as witness


def _plan():
    example = ledger.GatewayJournal()
    example.setUp()
    return example.scope, example.plan


def _start(log, evidence, plan):
    state = log.start(plan, gw.digest('approved plan'), previous=log.state()['head'])
    if evidence.checkpoint(state) != state['head']:
        raise AssertionError('plan head')
    return state


def _intent(log, evidence, *, reverse=False, checkpoint=True):
    state = log.state()
    plan, before = state['plan'], state['confirmed']
    lock = plan['original']
    stage = 0 if reverse else 1
    action = 'rollback' if reverse else 'labels'
    target = lock['revision'] if reverse else None
    content = lock if reverse else plan
    rid = '%032x' % state['sequence']
    proof = dict(action=action, historySHA256=before['historySHA256'], revision=before['revision']+1,
                 chartSHA256=content['chartSHA256'], manifestSHA256=content['manifestSHA256'],
                 valuesSHA256=lock['valuesSHA256'], targetRevision=target, clusterUID=lock['clusterUID'],
                 namespaceUID=lock['namespaceUID'], release=lock['release'], helmSHA256=gw.digest('helm'))
    rollback = None
    if reverse:
        rollback = dict(fromReceipt=before, targetRevision=target, targetSHA256=gw.digest(gw._binding(plan, stage)))
    updated = log.intent(rid, action, previous=state['head'], approval_sha256=gw.digest(['approve', rid]),
                         preview_sha256=gw.digest(proof), rollback=rollback)
    if checkpoint:
        evidence.checkpoint(updated)
    return rid, updated['pending'], proof


def _result(log, observed):
    state = log.state()
    pending = state['pending']
    point = None
    if observed['status'] == 'SUCCEEDED':
        point = gw._point(state['plan'], pending['revision'], pending['stage'],
                          ledger._route(state['confirmed']['route']['generation']+1),
                          gw.digest(['verified history', pending['revision']]))
    return log.result(observed['requestID'], previous=state['head'], receipt=point,
                      evidence_sha256=observed['evidenceSHA256'], failed=observed['status'] == 'FAILED')


class GatewayWitness(unittest.TestCase):
    def setUp(self):
        self.scope, self.plan = _plan()
        self.log = journal._Journal(self.scope, ledger._Memory())
        self.external = ledger._Memory()
        self.receipts = ledger._Memory()
        self.store = self.open(nonce=gw.digest('opening'))
        self.ready = _start(self.log, self.store, self.plan)

    def open(self, **kwargs):
        return witness._Witness(self.log, self.external, self.receipts, **kwargs)

    def test_return_does_not_verify_release_or_advance_journal(self):
        args = _intent(self.log, self.store)
        request = args[0]
        self.assertIs(self.store.claim(*args), True)
        self.assertRaises(ValueError, self.store.claim, *args)
        self.store.returned(request)
        self.assertRaises(ValueError, self.store.returned, request)
        recorded = self.store.readback(request)
        self.assertEqual(recorded['status'], 'SUCCEEDED')
        self.assertEqual(self.open().readback(request), recorded)
        self.assertEqual(self.log.state()['status'], 'PENDING')
        self.assertEqual(self.log.state()['confirmed'], self.ready['confirmed'])
        result = _result(self.log, recorded)
        self.assertEqual(self.store.checkpoint(result), result['head'])
        self.assertRaises(ValueError, self.store.readback, request)
        self.assertEqual([r['kind'] for r in self.external.events],
                         ['open', 'checkpoint', 'checkpoint', 'claim', 'returned', 'readback', 'checkpoint'])

    def test_rollback_uses_its_own_claim_and_historical_revision(self):
        for reverse in (False, True):
            args = _intent(self.log, self.store, reverse=reverse)
            self.store.claim(*args)
            self.store.returned(args[0])
            event = _result(self.log, self.store.readback(args[0]))
            self.store.checkpoint(event)
        self.assertEqual(event['status'], 'ROLLED_BACK')
        self.assertEqual(len({r['body']['requestID'] for r in self.external.events if r['kind'] == 'claim'}), 2)

    def test_pending_at_open_never_rearms_even_when_checkpoint_was_missing(self):
        args = _intent(self.log, self.store, checkpoint=False)
        reopened = self.open()
        reopened.checkpoint(self.log.state())
        self.assertRaises(ValueError, reopened.claim, *args)
        self.assertRaises(ValueError, reopened.returned, args[0])
        response = reopened.readback(args[0])
        self.assertEqual(response['status'], 'UNKNOWN')
        reopened.checkpoint(_result(self.log, response))
        self.assertEqual(self.open().readback(args[0]), response)
        self.assertEqual(self.log.state()['status'], 'CHECK_ORIGINAL')

    def test_claim_survives_restart_and_only_authenticated_original_can_finish(self):
        args = _intent(self.log, self.store)
        self.store.claim(*args)
        reopened = self.open()
        reopened.checkpoint(self.log.state())
        self.assertRaises(ValueError, reopened.claim, *args)
        self.assertRaises(ValueError, reopened.returned, args[0])
        unknown = reopened.readback(args[0])
        self.assertEqual(unknown['status'], 'UNKNOWN')
        reopened.checkpoint(_result(self.log, unknown))

        def original(rid, intent, claim):
            return dict(requestID=rid, intentSHA256=intent, claimSHA256=claim,
                        status='FAILED', evidenceSHA256=gw.digest('verified original outcome'))

        wrong = self.open(lookup=lambda *ids: dict(original(*ids), requestID='e'*32))
        self.assertRaises(ValueError, wrong.readback, args[0])
        recovered = self.open(lookup=original)
        known = recovered.readback(args[0])
        self.assertEqual(known['status'], 'FAILED')
        self.assertNotEqual(known['evidenceSHA256'], unknown['evidenceSHA256'])
        recovered.checkpoint(_result(self.log, known))
        self.assertEqual(self.log.state()['status'], 'FAILED')


    def test_preview_scope_and_no_plaintext(self):
        rid, pending, proof = _intent(self.log, self.store)
        self.assertRaises(ValueError, self.store.claim, rid, pending, dict(proof, values='private-data'))
        self.assertRaises(ValueError, self.store.claim, rid, pending, proof)
        self.assertNotIn(b'private-data', journal._wire(self.external.events))
        self.assertNotIn(b'helmSHA256', journal._wire(self.external.events))
        self.assertRaises(ValueError, self.store.readback, 'a'*32)

    def test_reject_a_different_local_plan_or_missing_journal_step(self):
        self.assertRaises(ValueError, self.store.checkpoint, dict(self.ready, sequence=True))
        self.log._store.events[0]['body']['approvalSHA256'] = gw.digest('fork')
        self.assertRaises(ValueError, self.open)
        self.log._store.events.clear()
        self.assertRaises(ValueError, self.open)

    def test_release_receipt_must_reference_the_exact_external_observation(self):
        args = _intent(self.log, self.store)
        self.store.claim(*args)
        self.store.returned(args[0])
        report = self.store.readback(args[0])
        end = _result(self.log, dict(report, evidenceSHA256=gw.digest('unrelated')))
        self.assertRaises(ValueError, self.store.checkpoint, end)
        self.assertEqual(self.external.events[-1]['kind'], 'readback')

    def test_lost_tail_in_either_store_stops_recovery(self):
        self.store.claim(*_intent(self.log, self.store))
        for store in (self.external, self.receipts):
            saved = store.events.pop()
            self.assertRaises(ValueError, self.open)
            store.events.append(saved)
        duplicate = deepcopy(self.external.events[-1])
        duplicate.update(sequence=duplicate['sequence'] + 1, previous=gw.digest(self.external.events[-1]))
        self.external.append(duplicate)
        self.receipts.append(witness._commitment(duplicate))
        self.assertRaises(ValueError, self.open)

    def test_same_head_is_idempotent_and_an_unconfirmed_tail_can_be_checked(self):
        self.store.checkpoint(self.ready)
        self.assertEqual(len(self.external.events), 2)
        args = _intent(self.log, self.store)
        self.store.claim(*args)
        self.store.returned(args[0])
        end = _result(self.log, self.store.readback(args[0]))
        reopened = self.open()
        self.assertEqual(reopened.checkpoint(end), end['head'])
        self.assertRaises(ValueError, reopened.checkpoint, self.ready)
        self.assertRaises(ValueError, reopened.claim, *args)


class GatewayWitnessFiles(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.local, self.remote = root / 'local', root / 'operations'
        for path in (self.local, self.remote):
            path.mkdir(mode=0o700)
        self.scope, self.plan = _plan()
        self.name = 'witness-' + gw.digest(self.scope)

    def log(self):
        return journal.locked(self.local, self.scope['clusterUID'], self.scope['namespace'], self.scope['release'])

    def test_reject_nested_shared_alias_and_public_directories(self):
        child = self.local / 'nested'
        child.mkdir(mode=0o700)
        alias = self.local.parent / 'alias'
        alias.symlink_to(self.remote, target_is_directory=True)
        self.remote.chmod(0o755)
        with self.log() as log:
            for bad in (self.local, self.local.parent, child, alias, self.remote):
                with self.assertRaises(ValueError):
                    with witness.locked(bad, log):
                        self.fail('Unsafe root was admitted')

    def test_durable_claim_and_missing_checksum(self):
        with self.log() as log, witness.locked(self.remote, log) as store:
            _start(log, store, self.plan)
            args = _intent(log, store)
            store.claim(*args)
        with self.log() as log, witness.locked(self.remote, log) as other:
            self.assertRaises(ValueError, other.claim, *args)
            self.assertEqual(other.readback(args[0])['status'], 'UNKNOWN')
        (self.remote / self.name / '00000005.sha256').unlink()
        with self.log() as log, self.assertRaises(ValueError):
            with witness.locked(self.remote, log):
                self.fail('Partial external record was accepted')

    def test_observe_then_checkpoint_an_interrupted_intent_without_replaying(self):
        with self.log() as log, self.assertRaises(ValueError):
            with witness.locked(self.remote, log) as store:
                _start(log, store, self.plan)
                args = _intent(log, store, checkpoint=False)
        with self.log() as log, witness.locked(self.remote, log, inspect_only=True) as view:
            self.assertTrue(view.needs_checkpoint())
            self.assertFalse(hasattr(view, 'claim'))
            self.assertEqual(log.state()['pending']['requestID'], args[0])
        with self.log() as log, witness.locked(self.remote, log) as store:
            self.assertTrue(store.needs_checkpoint())
            store.checkpoint(log.state())
            self.assertFalse(store.needs_checkpoint())
            self.assertRaises(ValueError, store.claim, *args)
        with self.log() as log, witness.locked(self.remote, log, inspect_only=True) as view:
            self.assertFalse(view.needs_checkpoint())

    def test_inspection_does_not_initialize_a_missing_witness(self):
        with self.log() as log, self.assertRaises(ValueError):
            with witness.locked(self.remote, log, inspect_only=True):
                self.fail('Inspection created a witness')
        self.assertFalse((self.remote / self.name).exists())

    def test_refuse_missing_mount_instead_of_reinitializing_it(self):
        with self.log() as log, witness.locked(self.remote, log) as store:
            _start(log, store, self.plan)
        alternative = self.remote.parent / 'another'
        alternative.mkdir(mode=0o700)
        with self.log() as log, self.assertRaises(ValueError):
            with witness.locked(alternative, log):
                self.fail('Missing witness was replaced')
        self.assertFalse((alternative / self.name).exists())
