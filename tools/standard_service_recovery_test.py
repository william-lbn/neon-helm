"""Wire contract tests only. No cluster, Owner, or database is started."""
import base64
import hashlib
import json
import unittest

import standard_service_recovery as handoff


def wire(**fields):
    return json.dumps(fields, separators=(",", ":")).encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def result(status, data):
    return wire(status=status, input_sha256=sha(data))


class HandoffTest(unittest.TestCase):
    def setUp(self):
        generation = dict(project_id="p", branch_id="b", endpoint_id="ep",
                          runtime_operation_id="birth", namespace="compute",
                          vm_uid="vm", compute_instance_id="compute", config_uid="uid",
                          incarnation="1234567890abcdef" * 2)
        self.capture = wire(generation=generation, operation_id="recover", request_id="r")
        self.before = b'{"sequence":"19"}'
        self.old = dict(vm_uid="vm", compute_id="compute", pg_boot_id="9", owner_epoch="7",
                        holder_sha256="d" * 64, sequence="19", journal_sha256=sha(self.before))
        self.selector = "a" * 64
        self.plan = sha(wire(target=self.old, action="recover_service_lifecycle", selector=self.selector))
        self.archive = dict(generation_sha256=sha(wire(**generation)), original=self.old,
                            agent_uid="agent", runner_uid="runner", lease_uid="lease",
                            selection_uid="selection", selection_sha256="e" * 64)
        self.transition = wire(**json.loads(self.capture), archive=self.archive,
                               selector_sha256=self.selector, plan_sha256=self.plan)
        self.next = dict(self.old, sequence="20", journal_sha256="b" * 64)
        self.request = wire(original=self.old, current=self.next,
                            before_base64=base64.b64encode(self.before).decode())
        self.prepared = result("inspection_prepared", self.transition)

    def report(self, status, target):
        return wire(status=status, plan_sha256=self.plan,
                    journal_sha256=target["journal_sha256"], sequence=target["sequence"])

    def reserve(self, capture, original, plan):
        return handoff.prepare_reservation(capture, result("archived", capture),
                                           self.transition, original, plan)

    def test_original_bytes_and_confirmed_result(self):
        original = wire(**self.old)
        self.assertEqual(self.reserve(self.capture, original, self.report("plan", self.old)), self.transition)
        self.assertEqual(handoff.owner_dispatch(self.capture, self.transition,
                         result("reserved", self.transition), result("claimed_once", self.transition)),
                         (self.plan, original))
        self.assertEqual(handoff.inspection_request(self.capture, self.transition,
                         self.prepared, self.request), (self.plan, self.request))
        confirmed = self.report("original_confirmed", self.next)
        data = handoff.settlement(self.capture, self.transition, self.prepared, self.request, confirmed)
        self.assertEqual(json.loads(data), dict(json.loads(self.transition), inspection=json.loads(confirmed)))
        handoff.check_recorded(data, result("original_recorded", data))

    def test_plan_cannot_guard_another_capture(self):
        plan = self.report("plan", self.old)
        original = wire(**self.old)
        for c, b, p in ((self.capture.replace(b'"recover"', b'"later"'), original, plan),
                        (self.capture, original.replace(b'"vm"', b'"other"'), plan),
                        (self.capture, original, self.report("plan", self.next)),
                        (self.capture, original, plan.replace(b'"plan"', b'"owner_serving"'))):
            self.assertRaises(ValueError, self.reserve, c, b, p)

    def test_claim_bound_to_exact_input(self):
        reserved = result("reserved", self.transition)
        for response in (reserved, result("claimed_once", self.transition + b"\n"),
                         result("archived", self.capture)):
            self.assertRaises(ValueError, handoff.owner_dispatch,
                              self.capture, self.transition, reserved, response)

    def test_no_replacement_owner_or_process(self):
        for key in ("vm_uid", "compute_id", "holder_sha256", "owner_epoch", "pg_boot_id",
                    "sequence", "journal_sha256"):
            changed = dict(self.next)
            changed[key] = self.old[key] if key in ("sequence", "journal_sha256") else (
                "9" * 64 if key == "holder_sha256" else "12")
            request = wire(**dict(json.loads(self.request), current=changed))
            self.assertRaises(ValueError, handoff.inspection_request,
                              self.capture, self.transition, self.prepared, request)

    def test_reject_replaced_or_unreadable_history(self):
        for raw in ("###", "AA==", "", 1, None):
            request = wire(**dict(json.loads(self.request), before_base64=raw))
            self.assertRaises(ValueError, handoff.inspection_request,
                              self.capture, self.transition, self.prepared, request)

    def test_immediate_ack_is_never_final(self):
        for status, target in (("owner_serving", self.next), ("inspect_original", self.next),
                               ("original_confirmed", self.old), ("plan", self.old)):
            self.assertRaises(ValueError, handoff.settlement, self.capture, self.transition,
                              self.prepared, self.request, self.report(status, target))

    def test_ambiguous_payload_stops(self):
        original = wire(**self.old)
        for item in (original.replace(b'"vm_uid"', b'"vm_uid":"vm","vm_uid"'),
                     wire(**self.old, extra="x"), original[:-1], b"x" * 4097,
                     original.replace(b'"19"', b'19'), original.replace(b'"19"', b'"019"'),
                     original.replace(b'"19"', b'"18446744073709551616"')):
            self.assertRaises(ValueError, self.reserve, self.capture, item, self.report("plan", self.old))

    def test_recorded_keeps_the_supplied_receipt(self):
        self.assertRaises(ValueError, handoff.check_recorded, self.transition, result("original_recorded", self.capture))
        self.assertRaises(ValueError, handoff.check_recorded, self.transition, result("claimed_once", self.transition))
