"""Pure records; no DB, service simulation, network or credentials."""
from copy import deepcopy
import json
import unittest

from standard_compute_acceptance import (
    COMMANDS, FIXED_CONTRACT, QUERIES, STEPS, active_receipt, business_checksum, check_sql_step, digest, journal_state, match_selection,
    operation_state, receipt_identity, sql_receipt, verify_receipts,
)
from standard_compute_compact import CONTRACT, REQUEST
from standard_release_profile import encode


def inputs(pg=17):
    actor, org, key = "member", "acme", "pilot-" + "8"*32
    suffix = digest("\0".join((actor, "POST:/organizations/acme/projects", key)).encode())[:16]
    owner = dict(actor=actor, organization=org, requestKey=key, ownerKeyID="org-key",
                 project="prj_"+suffix, projectName="dev", expiresUnix=1900000000)
    site = dict(namespace="scope", release="control", api={"uid":"api"}, worker={"uid":"worker"},
                publicCatalog={"uid":"catalog"}, image="control-image")
    cpu, mem = (500, 1024) if pg == 17 else (750, 1280)
    bounds = dict(min_cpu_milli=cpu, max_cpu_milli=cpu, min_memory_mib=mem, max_memory_mib=mem)
    catalog = '{"version":3}'
    contract = dict(site, **owner, apiVersion=CONTRACT, postgresVersion=pg, region="east", flavor="small",
                    candidateSHA256=digest(catalog.encode()), bounds=bounds, compact={"releaseSHA256":"b"*64})
    request = dict(owner, apiVersion=REQUEST, site=dict(site, apiSecret="api-credentials"),
                   credentialSecret=dict(name="original"), pilotImage="pilot", compactReleaseSHA256="b"*64,
                   candidate=dict(id="small", region="east", postgresVersion=pg), placementSHA256="c"*64)
    values = dict(image="pilot", contract=contract, credentialsSecret="original", candidateJSON=catalog)
    accepted = dict(status="accepted", operation="op_"+"e"*24, project=contract["project"],
                    candidateSHA256=contract["candidateSHA256"], frozenPlanSHA256="d"*64)
    op = dict(id=accepted["operation"], project_id=owner["project"], actor_id=actor, resource_id=owner["project"],
              action="create_project_dsga_v1", state="succeeded", resource_type="project", finished_at="timestamp",
              steps=[dict(ordinal=i, name=name, state="succeeded") for i, name in enumerate(STEPS)])
    runtime = dict(observed_state="active", workload_uid="vm-uid", cpu_milli=cpu, memory_mib=mem,
                   pod_name="runner", phase="Running")
    endpoint = dict(project_id=owner["project"], branch_id="br_"+suffix, id="ep_"+suffix,
                    endpoint_type="read_write", state="active", observed_state="active", workload_kind="neonvm",
                    workload_name="instance", runtime=runtime, sql_admission={"state":"no_recorded_closure"})
    return request, values, accepted, op, endpoint


def results(pg=17):
    rows = ([[pg*10000+1]], [], [], [[10000, 50005000, business_checksum()]])
    names = (["version_num"], [], [], ["records","total","checksum"])
    return [dict(command=cmd, rows=rows[i], columns=names[i], proxy_tls_mode="verify-full", truncated=False)
            for i, cmd in enumerate(COMMANDS)]


class CompactAcceptance(unittest.TestCase):
    def retained_order(self, pg, fixed):
        _, values, accepted, op, endpoint = inputs(pg)
        contract = values["contract"]
        if fixed:
            del contract["compact"]
            contract["apiVersion"] = FIXED_CONTRACT
        order = receipt_identity(contract, accepted, fixed=fixed)
        ready = active_receipt(order, contract, op, endpoint)
        payload = dict(project_id=order["projectID"], branch_id=order["branchID"],
                       endpoint_id=order["endpointID"], endpoint_type="read_write")
        vm = dict(metadata=dict(uid=ready["vmUID"], name=ready["vmName"], namespace=contract["namespace"]),
                  status=dict(podName=ready["podName"]))
        pod = dict(metadata=dict(name=ready["podName"], namespace=contract["namespace"]))
        steps = [check_sql_step(i, reply, pg) for i, reply in enumerate(results(pg))]
        sql = sql_receipt(ready, steps)
        records = [contract, accepted, payload, ready, sql, vm, pod]
        return json.loads(json.dumps(records, sort_keys=True, separators=(",", ":")))

    def test_retained_receipts_ignore_key_order_only(self):
        for pg in (17, 18):
            for fixed in (False, True):
                rows = self.retained_order(pg, fixed)
                original = encode(rows)
                self.assertNotEqual(rows[4]["operationSHA256"], digest(encode(rows[3])))
                verify_receipts(*rows, fixed=fixed)
                self.assertEqual(original, encode(rows))

    def test_retained_receipts_reject_rebound_digest(self):
        rows = self.retained_order(17, True)
        rows[4]["operationSHA256"] = digest(encode(rows[3]))
        with self.assertRaises(ValueError):
            verify_receipts(*rows, fixed=True)

    def test_retained_receipts_reject_changed_shape_or_steps(self):
        for field in ("cpuMilli", "extra", "steps", "vmUID"):
            rows = self.retained_order(18, True)
            if field == "cpuMilli":
                rows[3][field] = float(rows[3][field])
            elif field == "steps":
                rows[3][field].reverse()
            else:
                rows[3][field] = "unrelated"
            with self.assertRaises(ValueError, msg=field):
                verify_receipts(*rows, fixed=True)

    def test_retained_receipts_reject_foreign_or_modified_sql(self):
        for field in ("endpointID", "sumID", "actualVersionNum", "statements"):
            rows = self.retained_order(17, True)
            sql = rows[4]
            if field == "statements":
                sql[field].reverse()
            elif field == "sumID":
                sql[field] = float(sql[field])
            else:
                sql[field] = self.retained_order(18, True)[4][field] if field == "actualVersionNum" else "ep_wrong"
            with self.assertRaises(ValueError, msg=field):
                verify_receipts(*rows, fixed=True)

    def test_actual_major_endpoint_and_first_birth_are_bound_together(self):
        for pg in (17, 18):
            req, values, accepted, op, endpoint = inputs(pg)
            order = match_selection(req, values, accepted)
            self.assertEqual(order, receipt_identity(values["contract"], accepted))
            ready = active_receipt(order, values["contract"], op, endpoint)
            trial = dict(project_id=order["projectID"], branch_id=order["branchID"],
                         endpoint_id=order["endpointID"], endpoint_type="read_write")
            vm = dict(metadata=dict(uid=ready["vmUID"], name=ready["vmName"], namespace="scope"),
                      status=dict(podName=ready["podName"]))
            pod = dict(metadata=dict(name=ready["podName"], namespace="scope"))
            steps = [check_sql_step(i, reply, pg) for i, reply in enumerate(results(pg))]
            sql = sql_receipt(ready, steps)
            args = values["contract"], accepted, trial, ready, sql, vm, pod
            verify_receipts(*args)
            self.assertEqual(sql["operationSHA256"], digest(encode(ready)))
            for i, path in ((1, "operation"), (2, "endpoint_id"), (2, "branch_id"), (2, "endpoint_type"),
                            (3, "vmUID"), (4, "operationSHA256"), (4, "actualVersionNum"),
                            (5, "metadata.uid"), (5, "status.podName"), (6, "metadata.namespace")):
                changed = deepcopy(args)
                target = changed[i]
                parts = path.split(".")
                for field in parts[:-1]:
                    target = target[field]
                target[parts[-1]] = "different"
                with self.assertRaises(ValueError, msg=path):
                    verify_receipts(*changed)

    def test_correct_receipt_may_not_follow_another_request(self):
        req, values, accepted, _, _ = inputs()
        for field, changed in (("organization", "other"), ("ownerKeyID", "another"), ("actor", "different"),
                               ("requestKey", "pilot-"+"e"*32), ("nodes", []), ("compactReleaseSHA256", "f"*64)):
            with self.assertRaises(ValueError, msg=field):
                match_selection(dict(req, **{field:changed}), values, accepted)
        for field, changed in (("status", "pending"), ("operation", "../../other"),
                               ("candidateSHA256", "8"*64), ("frozenPlanSHA256", "0"*64)):
            with self.assertRaises(ValueError, msg=field):
                match_selection(req, values, dict(accepted, **{field:changed}))
        with self.assertRaises(ValueError):
            match_selection(req, dict(values, candidateJSON=values["candidateJSON"]+" "), accepted)

    def test_pending_and_partial_operations_never_enable_sql(self):
        req, values, accepted, op, endpoint = inputs()
        order = match_selection(req, values, accepted)
        for phase in ("queued", "running", "retry_wait", "failed", "cancelled", "canceled"):
            pending = dict(op, state=phase, steps=[])
            self.assertEqual(operation_state(order, req["actor"], pending), phase)
            with self.assertRaises(ValueError):
                active_receipt(order, values["contract"], pending, endpoint)
        for item in (dict(op, actor_id="different"), dict(op, action="resume_endpoint_dsga_v1"),
                     dict(op, steps=op["steps"][:-1]), dict(op, steps=list(reversed(op["steps"]))),
                     dict(op, finished_at=None), dict(op, steps=op["steps"][:-1]+[dict(op["steps"][-1], state="failed")])):
            with self.assertRaises(ValueError):
                operation_state(order, req["actor"], item)

    def test_resumed_closed_or_different_writer_never_passes(self):
        req, values, accepted, op, ep = inputs()
        order = match_selection(req, values, accepted)
        for changes in (dict(id="other"), dict(branch_id="foreign"), dict(endpoint_type="read_only"),
                        dict(state="suspended"), dict(dsga_runtime_operation_id="resume"),
                        dict(sql_admission={"state":"blocked"}), dict(sql_admission={"state":"unknown"}),
                        dict(runtime=dict(ep["runtime"], phase="Starting")),
                        dict(runtime=dict(ep["runtime"], workload_uid="")),
                        dict(runtime=dict(ep["runtime"], cpu_milli=1000)),
                        dict(runtime=dict(ep["runtime"], memory_mib=2048))):
            with self.assertRaises(ValueError):
                active_receipt(order, values["contract"], op, dict(ep, **changes))

    def test_every_statement_requires_live_tls_and_exact_command_result(self):
        for i, data in enumerate(results()):
            for change in (dict(proxy_tls_mode="require"), dict(truncated=True), dict(command="SELECT 2"),
                           dict(columns=["bad"]), dict(rows=[[0]])):
                with self.assertRaises(ValueError):
                    check_sql_step(i, dict(data, **change), 17)
            data.pop("proxy_tls_mode")
            with self.assertRaises(ValueError):
                check_sql_step(i, data, 17)
        with self.assertRaises(ValueError):
            check_sql_step(0, results(18)[0], 17)

    def test_partial_and_substituted_writes_cannot_form_a_receipt(self):
        req, values, accepted, op, ep = inputs()
        ready = active_receipt(match_selection(req, values, accepted), values["contract"], op, ep)
        steps = [check_sql_step(i, value, 17) for i, value in enumerate(results())]
        for invalid in (steps[:-1], list(reversed(steps)), steps[:2]+steps[1:],
                        [dict(steps[0], sqlSHA256="5"*64)]+steps[1:],
                        steps[:-1]+[dict(steps[-1], rows=[[10000,50005000,"0"*32]])]):
            with self.assertRaises(ValueError):
                sql_receipt(ready, invalid)

    def test_interruption_after_any_intent_is_not_permission_to_retry(self):
        req, values, accepted, op, ep = inputs()
        ready = active_receipt(match_selection(req, values, accepted), values["contract"], op, ep)
        files, steps = {}, []
        self.assertEqual(journal_state(ready, None)["sql"], "NOT_STARTED")
        for i, ((name, sql), reply) in enumerate(zip(QUERIES, results(), strict=True)):
            self.assertEqual(journal_state(ready, files), dict(sql="INCOMPLETE", confirmed=i))
            files[name+"-intent.json"] = dict(operationSHA256=digest(encode(ready)),
                                             statementSHA256=digest(sql.encode()), index=i)
            self.assertEqual(journal_state(ready, files), dict(sql="UNCONFIRMED", confirmed=i, step=name))
            files[name+".json"] = check_sql_step(i, reply, 17)
            steps.append(files[name+".json"])
        self.assertEqual(journal_state(ready, files), dict(sql="UNSEALED", confirmed=4))
        files["receipt.json"] = sql_receipt(ready, steps)
        self.assertEqual(journal_state(ready, files)["sql"], "PASS")
        for name in ("identity-intent.json", "create.json", "insert-intent.json", "read.json"):
            with self.assertRaises(ValueError):
                journal_state(ready, {k:v for k,v in files.items() if k != name})
