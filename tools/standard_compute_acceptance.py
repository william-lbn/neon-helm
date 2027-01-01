"""Original Compact order and SQL evidence. Pure data, no network, no secrets."""
from hashlib import md5, sha256
import json
import re

from standard_compute_compact import CONTRACT, REQUEST, keys, positive
from standard_compute_ordinary import OWNER
from standard_release_profile import encode, pinned, require


STEPS = ('create_managed_tenant', 'create_timeline', 'prepare_neonvm_dsga',
         'wait_neonvm_running', 'confirm_native_initialization', 'publish_proxy_route',
         'sql_probe_via_proxy', 'persist_ready_state')
PHASES = ('queued', 'running', 'retry_wait', 'succeeded', 'failed', 'cancelled', 'canceled')
# Same business contract as verify-business-sql.sh. No free-form SQL input.
QUERIES = (
    ("identity", "SELECT current_setting('server_version_num')::integer AS version_num"),
    ("create", "CREATE TABLE public.helm_acceptance (id bigint PRIMARY KEY, payload text NOT NULL)"),
    ("insert", "INSERT INTO public.helm_acceptance SELECT g, md5(g::text) FROM generate_series(1,10000) g"),
    ("read", "SELECT count(*)::integer AS records, sum(id)::bigint AS total, "
             "md5(string_agg(payload, ',' ORDER BY id)) AS checksum FROM public.helm_acceptance"),
)
COMMANDS = ("SELECT 1", "CREATE TABLE", "INSERT 0 10000", "SELECT 1")
TRANSPORT = "verify-full"


def digest(data):
    return sha256(data).hexdigest()


def business_checksum():
    # Reproduce the existing SQL application's data checksum. All custody
    # and release approvals use the SHA-256 of the original bytes.
    def pg_md5(value):
        return md5(value.encode("ascii"), usedforsecurity=False).hexdigest()
    return pg_md5(",".join(pg_md5(str(i)) for i in range(1, 10001)))


FIXED_CONTRACT = "neon-compute-pilot/v1"


def receipt_identity(contract, accepted, *, fixed=False, ordinary=False):
    keys(accepted, "status project operation candidateSHA256 frozenPlanSHA256")
    scope = "POST:/organizations/" + contract["organization"] + "/projects"
    suffix = digest("\0".join((contract["actor"], scope, contract["requestKey"])).encode())[:16]
    project = "prj_" + suffix
    version = FIXED_CONTRACT if fixed else CONTRACT
    if ordinary:
        from standard_compute_ordinary import COMMITTED_CONTRACT
        require(not fixed and contract["flavor"] == "standard", "Expected ordinary CPU trial")
        version = COMMITTED_CONTRACT
    require(contract["apiVersion"] == version
            and (not (fixed or ordinary) or "compact" not in contract) and accepted["status"] == "accepted"
            and re.fullmatch(r"pilot-[a-f0-9]{32}", contract["requestKey"])
            and accepted["project"] == contract["project"] == project
            and re.fullmatch(r"op_[a-f0-9]{24}", accepted["operation"])
            and pinned(accepted["candidateSHA256"]) and pinned(accepted["frozenPlanSHA256"])
            and accepted["candidateSHA256"] == contract["candidateSHA256"]
            and positive(contract["postgresVersion"]) in (17, 18), "Original compute order required")
    return dict(projectID=project, operationID=accepted["operation"], endpointID="ep_"+suffix,
                branchID="br_"+suffix, postgresVersion=contract["postgresVersion"],
                candidateSHA256=contract["candidateSHA256"], frozenPlanSHA256=accepted["frozenPlanSHA256"])


def match_selection(request, values, accepted):
    contract = values["contract"]
    site = request["site"]
    keys(request["candidate"], "id postgresVersion region")
    require(request["apiVersion"] == REQUEST and "nodes" not in request
            and pinned(request["placementSHA256"]) and pinned(request["compactReleaseSHA256"])
            and values["credentialsSecret"] == request["credentialSecret"]["name"] != site["apiSecret"]
            and all(contract[k] == request[k] for k in OWNER)
            and all(contract[k] == site[k] for k in ("release", "namespace", "api", "worker", "image", "publicCatalog"))
            and values["image"] == request["pilotImage"]
            and contract["candidateSHA256"] == digest(values["candidateJSON"].encode())
            and contract["compact"]["releaseSHA256"] == request["compactReleaseSHA256"]
            and request["candidate"] == dict(id=contract["flavor"], postgresVersion=contract["postgresVersion"],
                                             region=contract["region"]), "Original pilot selection differs")
    return receipt_identity(contract, accepted)


def operation_state(order, actor, actual):
    require(actual["id"] == order["operationID"] and actual["actor_id"] == actor
            and actual["project_id"] == actual["resource_id"] == order["projectID"]
            and actual["action"] == "create_project_dsga_v1" and actual["resource_type"] == "project"
            and actual["state"] in PHASES, "Unrelated operation")
    if actual["state"] == "succeeded":
        require(actual.get("finished_at") and len(actual["steps"]) == len(STEPS)
                and all(type(s["ordinal"]) is int and (s["ordinal"], s["name"], s["state"]) == (i, name, "succeeded")
                        for i, (s, name) in enumerate(zip(actual["steps"], STEPS, strict=True))),
                "Creation steps incomplete")
    return actual["state"]


def active_receipt(order, contract, operation, endpoint):
    require(operation_state(order, contract["actor"], operation) == "succeeded", "Creation is not complete")
    runtime = endpoint["runtime"]
    bounds = contract["bounds"]
    cpu, memory = positive(runtime["cpu_milli"]), positive(runtime["memory_mib"])
    require(endpoint["project_id"] == order["projectID"] and endpoint["id"] == order["endpointID"]
            and endpoint["branch_id"] == order["branchID"] and endpoint["endpoint_type"] == "read_write"
            and not endpoint.get("dsga_runtime_operation_id") and not endpoint.get("deleted_at")
            and endpoint["workload_kind"] in ("vm", "neonvm")
            and endpoint["state"] == endpoint["observed_state"] == runtime["observed_state"] == "active"
            and endpoint["sql_admission"] == {"state":"no_recorded_closure"}
            and runtime["phase"] == "Running"
            and all(isinstance(value, str) and value for value in
                    (endpoint["workload_name"], runtime["workload_uid"], runtime["pod_name"]))
            and cpu == positive(bounds["min_cpu_milli"]) == positive(bounds["max_cpu_milli"])
            and memory == positive(bounds["min_memory_mib"]) == positive(bounds["max_memory_mib"]),
            "Original active writer, SQL admission or physical shape differs")
    return dict(order, operationStatus="succeeded", vmName=endpoint["workload_name"], vmUID=runtime["workload_uid"],
                podName=runtime["pod_name"], cpuMilli=cpu, memoryMiB=memory, steps=list(STEPS))


def check_sql_step(index, response, pg):
    label, sql = QUERIES[index]
    require(response.get("proxy_tls_mode") == TRANSPORT and response["truncated"] is False
            and response["command"] == COMMANDS[index], "Unverified transport or unexpected SQL result")
    rows = response["rows"]
    if index == 0:
        require(response["columns"] == ["version_num"] and len(rows) == len(rows[0]) == 1
                and positive(rows[0][0]) // 10000 == pg, "Wrong server version")
    elif index == 3:
        require(response["columns"] == ["records", "total", "checksum"] and len(rows) == 1
                and len(rows[0]) == 3 and positive(rows[0][0]) == 10000 and positive(rows[0][1]) == 50005000
                and rows[0][2] == business_checksum(), "Persisted customer data differs")
    else:
        require(response["columns"] == [] and rows == [], "Unexpected result from a write")
    return dict(step=label, sqlSHA256=digest(sql.encode()), command=COMMANDS[index],
                proxyTLSMode=TRANSPORT, rows=rows, columns=response["columns"], truncated=False)


def sql_receipt(operation, steps):
    """Recheck each statement after independent readback, without contacting the database."""
    require(type(steps) is list and len(steps) == len(QUERIES), "Incomplete SQL receipt")
    for i, item in enumerate(steps):
        raw = {k:item[k] for k in ("command", "rows", "columns", "truncated")}
        checked = check_sql_step(i, dict(raw, proxy_tls_mode=item["proxyTLSMode"]), operation["postgresVersion"])
        require(checked == item, "Statement changed")
    count, total, checksum = steps[-1]["rows"][0]
    return dict(status="completed", sql="PASS", postgresVersion=operation["postgresVersion"],
                projectID=operation["projectID"], operationID=operation["operationID"],
                endpointID=operation["endpointID"], vmUID=operation["vmUID"],
                operationSHA256=digest(encode(operation)), pgTLSMode=TRANSPORT, proxyClientTLSMode=TRANSPORT,
                actualVersionNum=steps[0]["rows"][0][0], rowCount=count, sumID=total,
                dataChecksum=checksum, statements=steps)


def journal_state(operation, files):
    """Classify an interrupted run without inferring success from a directory."""
    if files is None:
        return dict(sql="NOT_STARTED", confirmed=0)
    prefix, confirmed = set(), []
    for index, (name, statement) in enumerate(QUERIES):
        intent, result = name+"-intent.json", name+".json"
        if intent not in files:
            require(set(files) == prefix, "Result without its original intent")
            return dict(sql="INCOMPLETE", confirmed=index)
        expected = dict(operationSHA256=digest(encode(operation)),
                        statementSHA256=digest(statement.encode()), index=index)
        require(encode(files[intent]) == encode(expected), "SQL intent changed")
        prefix.add(intent)
        if result not in files:
            require(set(files) == prefix, "Non-contiguous results")
            return dict(sql="UNCONFIRMED", confirmed=index, step=name)
        value = files[result]
        response = dict(command=value["command"], rows=value["rows"], columns=value["columns"],
                        truncated=value["truncated"], proxy_tls_mode=value["proxyTLSMode"])
        require(value == check_sql_step(index, response, operation["postgresVersion"]), "Step differs")
        confirmed.append(value)
        prefix.add(result)
    require(set(files) in (prefix, prefix | {"receipt.json"}), "Unexpected SQL artifacts")
    if "receipt.json" not in files:
        return dict(sql="UNSEALED", confirmed=len(confirmed))
    raw = encode(files["receipt.json"])
    require(encode(sql_receipt(operation, confirmed)) == raw, "SQL readback differs")
    return dict(sql="PASS", confirmed=len(confirmed), sqlSHA256=digest(raw))


def _record_bytes(value):
    """Compare decoded evidence without depending on object key order."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def verify_receipts(contract, accepted, payload, operation, sql, vm, pod, *, fixed=False, ordinary=False):
    """Join the API observation, SQL and independently captured first birth."""
    order = receipt_identity(contract, accepted, fixed=fixed, ordinary=ordinary)
    expected = dict(order, operationStatus="succeeded", vmName=vm["metadata"]["name"],
                    vmUID=vm["metadata"]["uid"], podName=pod["metadata"]["name"],
                    cpuMilli=positive(contract["bounds"]["min_cpu_milli"]),
                    memoryMiB=positive(contract["bounds"]["min_memory_mib"]), steps=list(STEPS))
    # Site archives sort JSON keys. The SQL receipt, however, binds the exact
    # writer schema emitted by active_receipt. Reconstruct that order from
    # the independently verified first birth. Never re-sign the input.
    require(_record_bytes(expected) == _record_bytes(operation)
            and payload["project_id"] == order["projectID"] and payload["endpoint_id"] == order["endpointID"]
            and payload["branch_id"] == order["branchID"] and payload["endpoint_type"] == "read_write"
            and vm["metadata"]["namespace"] == pod["metadata"]["namespace"] == contract["namespace"]
            and vm["status"]["podName"] == expected["podName"]
            and _record_bytes(sql_receipt(expected, sql["statements"])) == _record_bytes(sql),
            "SQL, endpoint, operation and original VM or Runner do not match")
