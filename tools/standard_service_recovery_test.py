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

    def run_dispatch(self, calls, stop=None):
        def control(mode, data):
            calls.append(mode)
            self.assertEqual(data, self.transition)
            if mode == stop:
                return result("reserved", self.capture)
            return result({"reserve": "reserved", "claim": "claimed_once"}[mode], data)

        def owner(args, data):
            calls.append(args[0])
            self.assertEqual(json.loads(data), self.old)
            if args == ("plan",):
                return self.report("plan", self.old)
            self.assertEqual(args, ("apply", self.plan))
            if stop == "apply":
                raise TimeoutError("private transport diagnostic")
            return b""

        return handoff.dispatch_once(self.capture, result("archived", self.capture),
                                     self.transition, wire(**self.old), control=control, owner=owner)

    def test_apply_does_not_settle(self):
        calls = []
        self.assertIsNone(self.run_dispatch(calls))
        self.assertEqual(calls, ["plan", "reserve", "claim", "apply"])

    def test_bad_reservation_stops_before_claim(self):
        calls = []
        self.assertRaises(ValueError, self.run_dispatch, calls, "reserve")
        self.assertEqual(calls, ["plan", "reserve"])

    def test_bad_claim_stops_before_apply(self):
        calls = []
        self.assertRaises(ValueError, self.run_dispatch, calls, "claim")
        self.assertEqual(calls, ["plan", "reserve", "claim"])

    def test_ambiguous_apply_stops_and_redacts(self):
        calls = []
        with self.assertRaises(handoff.RecoveryUnconfirmed) as exc:
            self.run_dispatch(calls, "apply")
        self.assertIsNone(exc.exception.__context__)
        self.assertEqual(str(exc.exception), "apply")
        self.assertEqual(calls, ["plan", "reserve", "claim", "apply"])

    def test_inspection_can_only_read(self):
        calls = []
        observed = self.report("original_confirmed", self.next)

        def owner(args, data):
            calls.append((args, data))
            return observed

        result_bytes = handoff.inspect_original(self.capture, self.transition, self.prepared, self.request, owner=owner)
        self.assertEqual(result_bytes, observed)
        self.assertEqual(calls, [(("inspect", self.plan), self.request)])

    def test_resume_never_reissues_settlement(self):
        calls = []

        def control(mode, payload):
            calls.append(mode)
            return result("original_recorded", payload)

        handoff.record_original(self.capture, self.transition, self.prepared, self.request,
                                self.report("original_confirmed", self.next), control=control, read_only=True)
        self.assertEqual(calls, ["recorded"])

    def test_no_settlement_from_immediate_reply(self):
        calls = []
        self.assertRaises(ValueError, handoff.record_original, self.capture, self.transition,
                          self.prepared, self.request, self.report("owner_serving", self.next),
                          control=lambda *args: calls.append(args), read_only=False)
        self.assertEqual(calls, [])

    def test_settlement_timeout_never_retries(self):
        calls = []

        def control(mode, payload):
            calls.append(mode)
            raise TimeoutError("private response")

        self.assertRaises(handoff.RecoveryUnconfirmed, handoff.record_original, self.capture,
                          self.transition, self.prepared, self.request, self.report("original_confirmed", self.next),
                          control=control, read_only=False)
        self.assertEqual(calls, ["settle"])

    def command(self, name, args, **kwargs):
        return handoff.command_container(name, "registry.example.org:5000/neon/" + name + "@sha256:" +
                                         sha(name.encode()), args, **kwargs)

    def test_owner_readonly_plan(self):
        c = self.command("dsga-service-recovery", ("plan",), user=0, socket_name="control.sock")
        self.assertEqual(c["volumeMounts"], [dict(name="owner-control", mountPath="/run/owner", readOnly=True)])
        self.assertEqual(c["env"], [dict(name="DSGA_CONTROL_SOCKET", value="/run/owner/control.sock")])
        self.assertTrue(c["stdinOnce"] and c["stdin"] and not c["tty"])
        self.assertEqual(c["securityContext"]["capabilities"], dict(drop=["ALL"]))

    def test_owner_evidence_write_only_during_apply(self):
        for mode in ("apply", "inspect"):
            c = self.command("dsga-service-recovery", (mode, self.plan), user=0, socket_name="o.sock")
            self.assertEqual({v["name"]: v["readOnly"] for v in c["volumeMounts"]},
                             {"owner-evidence": mode != "apply", "owner-control": True})
            self.assertEqual(c["args"], [mode, self.plan])
            self.assertNotIn("NEON_V2_DATABASE_URL", json.dumps(c))

    def test_owner_rejects_cross_role_arguments(self):
        for arg in (("apply",), ("apply", "x"), ("claim", self.plan), ("plan", self.plan), ()):
            self.assertRaises(ValueError, self.command, "dsga-service-recovery", arg,
                              user=0, socket_name="o.sock")
        for extra in (dict(database=("db", "dsn")), dict(timeout=12), dict(actor="owner")):
            self.assertRaises(ValueError, self.command, "dsga-service-recovery", ("plan",),
                              user=0, socket_name="o.sock", **extra)

    def test_owner_forbids_socket_escape(self):
        for p in (None, "", ".", "..", "/tmp/sock", "../../sock", "x/y", "x$(TOKEN)", "x"*98):
            self.assertRaises(ValueError, self.command, "dsga-service-recovery", ("plan",),
                              user=0, socket_name=p)

    def test_observer_only_receives_dsn_reference(self):
        c = self.command("control-recovery-inspect", (), user=405, timeout=28, database=("metadata.db", "database_url"))
        self.assertFalse(c["volumeMounts"])
        actual = {v["name"]:v for v in c["env"]}
        self.assertEqual(actual["NEON_DSGA_INSPECTION_TIMEOUT"]["value"], "28s")
        self.assertEqual(actual["NEON_V2_DATABASE_URL"]["valueFrom"]["secretKeyRef"],
                         dict(name="metadata.db", key="database_url", optional=False))
        self.assertTrue(c["securityContext"]["runAsNonRoot"])

    def test_control_archive_access(self):
        for stage in ("archive", "reserve", "claim", "prepare-inspection", "settle", "recorded"):
            c = self.command("control-recovery-transition", (stage,), actor="operator_1", user=317,
                             timeout=91, database=("private", "URL"))
            access = {v["name"]: v["readOnly"] for v in c["volumeMounts"]}
            self.assertEqual(access, {"control-identity":True, "control-archive":stage not in ("archive", "prepare-inspection")})
            self.assertTrue(c["securityContext"]["readOnlyRootFilesystem"])
            self.assertFalse(c["securityContext"]["allowPrivilegeEscalation"])

    def test_control_rejects_injected_input(self):
        good = dict(actor="operator", user=24, timeout=77, database=("tenant", "DSN"))
        for changes in (dict(socket_name="other"), dict(timeout=0), dict(user=0), dict(user=True),
                        dict(actor="$(NEON_V2_DATABASE_URL)"), dict(database=("x", "..")), dict(database=("a/../b", "url"))):
            self.assertRaises(ValueError, self.command, "control-recovery-transition", ("archive",), **(good | changes))
        self.assertRaises(ValueError, self.command, "control-recovery-transition", ("plan",), **good)
        self.assertRaises(ValueError, self.command, "control-recovery-inspect", (), **good)

    def test_command_rejects_tag_and_incomplete_digest(self):
        for image in ("local:latest", "reg/repo:canary", "reg/repo@sha256:55", "reg/repo@sha256:" + "X"*64):
            self.assertRaises(ValueError, handoff.command_container, "dsga-service-recovery", image,
                              ("plan",), user=0, socket_name="test.sock")

    def pod(self, name, args, **kwargs):
        limit = dict(cpu="100m", memory="64Mi")
        return handoff.recovery_pod("observe", "ops", name,
            "registry.example.org/neon/" + name + "@sha256:" + "c"*64,
            args, resources=dict(requests=limit, limits=limit), deadline=70, **kwargs)["spec"]

    def location(self):
        ref = dict(namespace="ops", uid="prior", node="worker.example", container="agent",
                   controlSocketPath="/control/agent.sock", hostDirectory="/host/control")
        mount = dict(name="dsga-owner-control", mountPath="/control")
        volume = dict(name=mount["name"], hostPath=dict(type="Directory", path=ref["hostDirectory"]))
        agent = dict(metadata=dict(namespace="ops", uid="prior"), status=dict(phase="Running"),
                     spec=dict(nodeName=ref["node"], volumes=[volume],
                               containers=[dict(name="agent", volumeMounts=[mount])]))
        return dict(user=0, agent=agent, owner=ref, socket_name="agent.sock")

    def test_pod_original_socket_only(self):
        spec = self.pod("dsga-service-recovery", ("plan",), **self.location())
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertFalse(spec["enableServiceLinks"])
        self.assertNotIn("nodeName", spec)
        self.assertEqual(spec["restartPolicy"], "Never")
        self.assertEqual(spec["volumes"], [dict(name="owner-control", hostPath=dict(
            type="Socket", path="/host/control/agent.sock"))])
        term, = spec["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
        self.assertEqual(term["matchFields"][0]["values"], ["worker.example"])
        command, = spec["containers"]
        self.assertEqual(command["volumeMounts"][0]["mountPath"], "/run/owner/agent.sock")
        self.assertTrue(command["volumeMounts"][0]["readOnly"] and command["stdinOnce"])

    def test_pod_refuses_changed_owner(self):
        for field in ("namespace", "uid", "node", "container", "controlSocketPath", "hostDirectory"):
            loc = self.location()
            loc["owner"][field] += "x"
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.pod("dsga-service-recovery", ("plan",), **loc)

    def test_pod_refuses_other_channels(self):
        for extra in [dict(subPath="other"), dict(mountPropagation="HostToContainer"),
                      dict(name="dsga-resource-read"), dict(subPathExpr="$(POD_NAME)")]:
            loc = self.location()
            loc["agent"]["spec"]["containers"][0]["volumeMounts"][0].update(extra)
            with self.assertRaises(ValueError):
                self.pod("dsga-service-recovery", ("plan",), **loc)
        loc = self.location()
        loc["agent"]["metadata"]["deletionTimestamp"] = "now"
        self.assertRaises(ValueError, self.pod, "dsga-service-recovery", ("plan",), **loc)

    def test_pod_private_evidence_per_command(self):
        for stage in ("apply", "inspect"):
            spec = self.pod("dsga-service-recovery", (stage, self.plan), **self.location(),
                            storage=dict(claim="proof.data", directory="actions/attempt-1"))
            evidence, = [v for v in spec["volumes"] if "persistentVolumeClaim" in v]
            self.assertEqual(evidence["persistentVolumeClaim"]["readOnly"], stage == "inspect")
            mounts = spec["containers"][0]["volumeMounts"]
            self.assertEqual([v.get("subPath") for v in mounts if "subPath" in v], ["actions/attempt-1"])
        for path in ("", "../a", "/a", "a//b", "a/../b", "a/."):
            self.assertRaises(ValueError, self.pod, "dsga-service-recovery", ("apply", self.plan),
                              **self.location(), storage=dict(claim="proof", directory=path))

    def test_pod_role_scoped_identity(self):
        env = dict(user=405, timeout=20, database=("metadata.db", "dsn"))
        spec = self.pod("control-recovery-inspect", (), **env)
        self.assertEqual(spec["volumes"], [])
        self.assertNotIn("serviceAccountName", spec)
        self.assertRaises(ValueError, self.pod, "control-recovery-inspect", (), **env, account="api")
        spec = self.pod("control-recovery-transition", ("reserve",), **env, account="api",
                        actor="operator", storage=dict(claim="vault", directory="archive"))
        self.assertEqual(spec["serviceAccountName"], "api")
        self.assertEqual([v["name"] for v in spec["volumes"]], ["control-identity", "control-archive"])
        self.assertTrue(spec["volumes"][1]["persistentVolumeClaim"]["readOnly"])
        self.assertFalse(spec["automountServiceAccountToken"])

    def test_pod_socket_and_deadline_boundaries(self):
        for size in (100, 101):
            name = "a" * (size-len("/run/owner/"))
            if size == 100:
                self.command("dsga-service-recovery", ("plan",), user=0, socket_name=name)
            else:
                self.assertRaises(ValueError, self.command, "dsga-service-recovery", ("plan",),
                                  user=0, socket_name=name)
        self.assertRaises(ValueError, self.pod, "control-recovery-inspect", (), user=405,
                          timeout=70, database=("metadata.db", "dsn"))
