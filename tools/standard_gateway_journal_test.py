"""In-memory tests for the release journal. No file, Helm or cluster access."""
from copy import deepcopy
import unittest

import standard_gateway_journal as journal
import standard_gateway_transition as gw


class _Memory:
    def __init__(self):
        self.events = []

    def read(self):
        return deepcopy(self.events)

    def append(self, row):
        self.events.append(deepcopy(row))


def _route(n):
    return dict(generation=n, rollout=n, traffic=gw.digest(['route', n]),
                pods=[gw.digest(['pod', n])], containers=[gw.digest(['container', n])])


class GatewayJournal(unittest.TestCase):
    def setUp(self):
        self.store = _Memory()
        self.scope = journal._scope('cluster-test', 'tenant-east', 'gateway-test')
        self.log = journal._Journal(self.scope, self.store)
        route = _route(1)
        origin = dict(self.scope, revision=11, namespaceUID='namespace-test',
                      uids={'Deployment': 'deployment-test', 'Service': 'service-test'},
                      image='example.invalid/gateway@sha256:' + gw.digest('image'),
                      chartSHA256=gw.digest('chart'), valuesSHA256=gw.digest('values'),
                      manifestSHA256=gw.digest('original'), historySHA256=gw.digest('history'),
                      serviceSpecSHA256=gw.digest('service'), deploymentSpecSHA256=gw.digest('deployment'))
        self.plan = dict(original=origin, originalRoute=route, originalRouteSHA256=route['traffic'],
                         chartSHA256=gw.digest('labels-chart'), manifestSHA256=gw.digest('labels'),
                         deploymentSpecSHA256=gw.digest('template'), selector=dict(
                             chartSHA256=gw.digest('selector-chart'), serviceSpecSHA256=gw.digest('switched'),
                             manifestSHA256=gw.digest('selector')))
        self.initial = self.log.state()['head']
        self.start = self.log.start(self.plan, gw.digest('plan approval'), previous=self.initial)

    def begin(self, action, **overrides):
        state = self.log.state()
        args = dict(request_id='%032x' % state['sequence'], action=action, previous=state['head'],
                    approval_sha256=gw.digest(['approve', state['head']]),
                    preview_sha256=gw.digest(['preview', state['head']]))
        args.update(overrides)
        return self.log.intent(**args)

    def point(self, n, binary=None):
        pending = self.log.state()['pending']
        return gw._point(self.plan, pending['revision'], pending['stage'], _route(n),
                         gw.digest(['history', pending['revision']]), binary)

    def record(self, point, **overrides):
        state = self.log.state()
        args = dict(request_id=state['pending']['requestID'], previous=state['head'], receipt=point,
                    evidence_sha256=gw.digest(['observation', state['head']]))
        args.update(overrides)
        return self.log.result(**args)

    def selector(self):
        self.begin('labels')
        self.record(self.point(2))
        self.begin('selector')
        return self.record(self.point(2))

    def rollback(self):
        point = self.log.state()['confirmed']
        stage = point['stage'] - 1
        return dict(fromReceipt=point, targetRevision=self.plan['original']['revision'] + stage,
                    targetSHA256=gw.digest(gw._binding(self.plan, stage)))

    def test_plan_scope_and_nonsecret_fields(self):
        self.assertEqual(self.start['status'], 'READY')
        self.assertEqual(self.start['confirmed']['stage'], 0)
        self.assertEqual(self.start['head'], gw.digest(self.store.events[0]))
        for key in ('clusterUID', 'namespace', 'release'):
            other = dict(self.scope, **{key: 'different'})
            self.assertRaises(ValueError, journal.replay, other, self.store.read())
        self.assertRaises(ValueError, self.log.start, self.plan, gw.digest('new'), previous=self.start['head'])
        self.assertRaises(ValueError, journal._original, self.scope, dict(self.plan, values={}))
        self.start['plan']['original']['revision'] = 12
        self.assertEqual(self.log.state()['plan']['original']['revision'], 11)

    def test_approval_sequence_and_request_identity(self):
        self.assertRaises(ValueError, self.begin, 'selector')
        self.assertRaises(ValueError, self.begin, 'labels', previous=self.initial)
        self.assertRaises(ValueError, self.begin, 'labels', approval_sha256=gw.digest('plan approval'))
        self.assertRaises(ValueError, self.begin, 'labels', preview_sha256='')
        for rid in ('0' * 32, 'A' * 32, 'a' * 31, '../foreign'):
            self.assertRaises(ValueError, self.begin, 'labels', request_id=rid)
        original = self.begin('labels')['pending']
        self.record(self.point(2))
        self.assertRaises(ValueError, self.begin, 'selector', request_id=original['requestID'])
        self.assertRaises(ValueError, self.begin, 'selector', approval_sha256=original['approvalSHA256'])
        self.assertEqual(len(self.store.events), 3)

    def test_crash_and_uncertain_outcome_recover_only_the_original_number(self):
        first = self.begin('labels')
        self.log = journal._Journal(self.scope, self.store)
        self.assertEqual(self.log.state(), first)
        self.assertRaises(ValueError, self.begin, 'labels')
        self.assertRaises(ValueError, self.record, self.point(2), request_id='a' * 32)
        unknown = self.record(None)
        self.assertEqual(unknown['status'], 'CHECK_ORIGINAL')
        self.assertEqual(unknown['pending'], first['pending'])
        self.assertRaises(ValueError, self.begin, 'selector')
        self.assertRaises(ValueError, self.record, self.point(2), previous=first['head'])
        self.assertRaises(ValueError, self.record, self.point(2),
                          evidence_sha256=unknown['lastResult']['evidenceSHA256'])
        signed = self.record(self.point(2))
        self.assertEqual(signed['lastResult']['intentSHA256'], first['head'])
        self.assertIsNone(signed['pending'])
        self.assertEqual(signed['confirmed']['revision'], 12)

    def test_failure_is_terminal_and_cannot_be_reclassified(self):
        self.begin('labels')
        point = self.point(2)
        self.assertRaises(ValueError, self.record, point, failed=True)
        self.assertEqual(self.record(None, failed=True)['status'], 'FAILED')
        self.assertRaises(ValueError, self.record, point)
        self.assertRaises(ValueError, self.begin, 'labels')

    def test_refuse_stale_history_wrong_binding_and_backend_change(self):
        self.begin('labels')
        point = self.point(2)
        for change in (dict(stage=True), dict(revision=13), dict(bindingSHA256=gw.digest('other')),
                       dict(historySHA256=self.plan['original']['historySHA256']), dict(values={})):
            self.assertRaises(ValueError, self.record, dict(point, **change))
        self.assertRaises(ValueError, self.record, self.point(1))
        self.record(point)
        self.begin('selector')
        self.assertRaises(ValueError, self.record, self.point(3))
        self.assertEqual(self.record(self.point(2))['confirmed']['stage'], 2)

    def test_binary_and_reverse_order_with_reloaded_intents(self):
        selected = self.selector()
        target = dict(planSHA256=gw.digest(self.plan), selector=selected['confirmed'],
                      chartSHA256=gw.digest('next'), manifestSHA256=gw.digest('new manifest'),
                      valuesSHA256=gw.digest('new values'), elfSHA256=gw.digest('program'),
                      deploymentSpecSHA256=gw.digest('new deployment'), environment={'test': 'not-recorded'})
        self.assertRaises(ValueError, self.begin, 'binary', binary=dict(target, selector=self.start['confirmed']))
        self.begin('binary', binary=target)
        self.assertNotIn(b'not-recorded', journal._wire(self.store.events))
        self.assertRaises(ValueError, self.record, self.point(3, dict(target, elfSHA256=gw.digest('other'))))
        active = self.record(self.point(3, target))
        self.assertEqual(active['status'], 'ACTIVE')
        self.assertEqual(active['binarySHA256'], gw.digest(target))
        for stage, n, status in ((2, 4, 'REVERSING'), (1, 4, 'REVERSING'), (0, 5, 'ROLLED_BACK')):
            rollback = self.rollback()
            self.assertRaises(ValueError, self.begin, 'rollback', rollback=dict(rollback, targetRevision=10))
            self.begin('rollback', rollback=rollback)
            self.log = journal._Journal(self.scope, self.store)
            self.assertEqual(journal.rollback_intent(self.log.state()), rollback)
            result = self.record(self.point(n))
            self.assertEqual((result['status'], result['confirmed']['stage']), (status, stage))
            self.assertRaises(ValueError, self.begin, 'labels')
        self.assertEqual(result['confirmed']['revision'], 17)
        self.assertEqual(result['sequence'], 13)

    def test_replay_rejects_missing_reordered_and_modified_records(self):
        self.selector()
        records = self.store.read()
        self.assertRaises(ValueError, journal.replay, self.scope, records[:1] + records[2:])
        self.assertRaises(ValueError, journal.replay, self.scope, list(reversed(records)))
        for index, key in ((1, 'fromReceiptSHA256'), (2, 'intentSHA256'), (3, 'planSHA256')):
            modified = deepcopy(records)
            modified[index]['body'][key] = gw.digest('unrelated')
            self.assertRaises(ValueError, journal.replay, self.scope, modified)
