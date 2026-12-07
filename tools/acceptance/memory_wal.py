"""Observe the original Writer's three Safekeeper WAL positions via Kubernetes."""

import base64
import binascii
import json
import re
import shlex
import time


class WalProofError(RuntimeError):
    """The original WAL evidence is unavailable or inconsistent."""


class _ReadUnavailable(WalProofError):
    """An individual Kubernetes read did not complete."""


_LABEL = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
_NEON_ID = re.compile(r"[0-9a-f]{32}")
_LSN = re.compile(r"[0-9A-Fa-f]{1,8}/[0-9A-Fa-f]{1,8}")
_MAX_READ_SECONDS = 10
_MEMBERSHIP_AND_TERM = ("membershipMode", "generation", "members", "advertisedHosts", "term")


def _require(value, reason):
    if not value:
        raise WalProofError(reason)


def _positive(value, reason):
    _require(type(value) is int and value > 0, reason)
    return value


def _lsn(value):
    _require(isinstance(value, str) and _LSN.fullmatch(value), "invalid_wal_lsn")
    upper, lower = value.split("/")
    return (int(upper, 16) << 32) | int(lower, 16)


def _deadline(seconds):
    _require(type(seconds) in (int, float) and 0 < seconds <= 300, "invalid_wal_deadline")
    return time.monotonic() + seconds


def _read(reader, deadline, *args):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _ReadUnavailable("wal_read_deadline_reached")
    try:
        data = reader(*args, timeout=min(remaining, _MAX_READ_SECONDS))
    except Exception:
        raise _ReadUnavailable("original_kubernetes_read_unavailable") from None
    if time.monotonic() >= deadline:
        raise _ReadUnavailable("wal_read_deadline_reached")
    _require(isinstance(data, dict), "invalid_kubernetes_read")
    return data


def _resource(value, name, namespace):
    metadata = value["metadata"]
    _require(metadata["name"] == name and metadata["namespace"] == namespace
             and isinstance(metadata["uid"], str) and metadata["uid"]
             and not metadata.get("deletionTimestamp"), "kubernetes_resource_identity_changed")
    return metadata["uid"]


def _target(host, port, namespace):
    parts = host.split(".") if isinstance(host, str) else []
    _require(parts and all(_LABEL.fullmatch(part) for part in parts), "invalid_safekeeper_host")
    _require(len(parts) == 1 or (parts[1] == namespace
             and (len(parts) == 2 or parts[2] == "svc")), "safekeeper_host_namespace_changed")
    _require(type(port) is int and 0 < port < 65536, "invalid_safekeeper_pg_port")
    return parts[0], port


def _target_strings(values, namespace, writer_namespace):
    endpoints = set()
    for value in values:
        match = re.fullmatch(r"([.a-z0-9-]+):([0-9]{1,5})", value) if isinstance(value, str) else None
        _require(match, "invalid_safekeeper_pg_address")
        _require("." in match[1] or writer_namespace == namespace, "unqualified_cross_namespace_safekeeper")
        endpoints.add(_target(match[1], int(match[2]), namespace))
    _require(len(values) == 3 and len(endpoints) == 3 and len({host for host, _ in endpoints}) == 3,
             "original_writer_requires_three_distinct_safekeepers")
    return endpoints


def _writer_config(kube, deadline, vm, namespace, project, branch, endpoint):
    meta = vm["metadata"]
    vm_uid = _resource(vm, meta["name"], namespace)
    _require(meta["labels"]["neon-control/project-id"] == project
             and meta["labels"]["neon-control/endpoint-id"] == endpoint, "writer_vm_binding_changed")
    birth = vm["spec"]["dsgaBootstrap"]
    _require(birth["ready"] is True and birth["vmUID"] == vm_uid, "writer_bootstrap_identity_changed")
    secret_name = meta["name"] + "-config"
    config = _read(kube, deadline, "-n", namespace, "get", "secret", secret_name)
    config_uid = _resource(config, secret_name, namespace)
    controllers = [ref for ref in config["metadata"]["ownerReferences"] if ref.get("controller") is True]
    _require(config.get("immutable") is True and config_uid == birth["configSecretUID"]
             and len(controllers) == 1, "writer_config_secret_identity_changed")
    owner = controllers[0]
    _require((owner["apiVersion"], owner["kind"], owner["name"], owner["uid"])
             == ("vm.neon.tech/v1", "VirtualMachine", meta["name"], vm_uid), "writer_config_owner_changed")
    encoded = config["data"]["config.json"]
    _require(isinstance(encoded, str) and len(encoded) <= 1_400_000, "invalid_writer_config")
    spec = json.loads(base64.b64decode(encoded, validate=True))["spec"]
    native = spec["dynamic_shared_buffers"]
    _require(spec["mode"] == "Primary" and native["vm_uid"] == vm_uid
             and native["compute_instance_id"] == birth["computeInstanceID"]
             and (spec["project_id"], spec["branch_id"], spec["endpoint_id"]) == (project, branch, endpoint),
             "writer_config_binding_changed")
    return spec, {"vmName": meta["name"], "vmUID": vm_uid, "configSecretUID": config_uid,
                  "computeInstanceID": birth["computeInstanceID"],
                  "projectID": project, "branchID": branch, "endpointID": endpoint}


def _ports(ports, name):
    matches = [port for port in ports if port["name"] == name]
    _require(len(matches) == 1 and matches[0].get("protocol", "TCP") == "TCP",
             "original_safekeeper_port_unavailable")
    return matches[0]


def _keeper_binding(kube, deadline, namespace, service_name, pg_port):
    service = _read(kube, deadline, "-n", namespace, "get", "service", service_name)
    service_uid = _resource(service, service_name, namespace)
    spec = service["spec"]
    selector = spec["selector"]
    _require(selector and spec.get("type", "ClusterIP") == "ClusterIP"
             and spec.get("clusterIP") not in (None, "", "None"), "original_safekeeper_service_unavailable")
    pg = _ports(spec["ports"], "pg")
    http = _ports(spec["ports"], "http")
    _require(pg["port"] == pg_port, "safekeeper_sql_port_changed")
    slices = _read(kube, deadline, "-n", namespace, "get", "endpointslices.discovery.k8s.io",
                   "-l", "kubernetes.io/service-name=" + service_name)
    targets = set()
    for item in slices["items"]:
        metadata = item["metadata"]
        _require(metadata["namespace"] == namespace and not metadata.get("deletionTimestamp")
                 and metadata["labels"]["kubernetes.io/service-name"] == service_name
                 and any(ref["kind"] == "Service" and ref["uid"] == service_uid
                         for ref in metadata.get("ownerReferences", [])), "safekeeper_endpoint_slice_identity_changed")
        for endpoint in item["endpoints"]:
            conditions = endpoint["conditions"]
            if conditions.get("ready") is not True or conditions.get("terminating") is True:
                continue
            target = endpoint["targetRef"]
            _require(target["kind"] == "Pod" and target.get("namespace", namespace) == namespace,
                     "safekeeper_endpoint_is_not_an_original_pod")
            targets.add((target["name"], target["uid"]))
    _require(len(targets) == 1, "safekeeper_service_requires_one_ready_original_pod")
    pod_name, target_uid = targets.pop()
    _require(_LABEL.fullmatch(pod_name), "invalid_safekeeper_pod_name")
    pod = _read(kube, deadline, "-n", namespace, "get", "pod", pod_name)
    pod_uid = _resource(pod, pod_name, namespace)
    _require(pod_uid == target_uid and pod["status"]["phase"] == "Running"
             and all(pod["metadata"]["labels"].get(key) == val for key, val in selector.items()),
             "safekeeper_pod_identity_changed")
    pod_spec = pod["spec"]
    containers = [container for container in pod_spec["containers"] if container["name"] == "safekeeper"]
    _require(len(containers) == 1, "safekeeper_container_unavailable")
    container = containers[0]
    args = shlex.split(" ".join(container["args"]))
    _require(not any(arg == "-n" or arg.split("=", 1)[0] == "--no-sync" for arg in args),
             "safekeeper_disk_sync_disabled")
    pod_http = _ports(container["ports"], "http")["containerPort"]
    pod_pg = _ports(container["ports"], "pg")["containerPort"]
    _require(http["targetPort"] in ("http", pod_http) and pg["targetPort"] in ("pg", pod_pg)
             and type(pod_http) is int and 0 < pod_http < 65536, "safekeeper_pod_port_changed")
    mounts = [mount for mount in container["volumeMounts"] if mount["mountPath"] == "/data"]
    _require(len(mounts) == 1 and not mounts[0].get("readOnly"), "original_safekeeper_data_mount_unavailable")
    volumes = [volume for volume in pod_spec["volumes"] if volume["name"] == mounts[0]["name"]]
    _require(len(volumes) == 1, "original_safekeeper_data_volume_unavailable")
    claim = volumes[0]["persistentVolumeClaim"]
    _require(not claim.get("readOnly"), "original_safekeeper_claim_is_read_only")
    pvc_name = claim["claimName"]
    _require(_LABEL.fullmatch(pvc_name), "invalid_safekeeper_pvc_name")
    pvc = _read(kube, deadline, "-n", namespace, "get", "pvc", pvc_name)
    pvc_uid = _resource(pvc, pvc_name, namespace)
    volume_name = pvc["spec"].get("volumeName")
    _require(pvc["status"]["phase"] == "Bound" and volume_name, "original_safekeeper_pvc_unbound")
    states = [state for state in pod["status"]["containerStatuses"] if state["name"] == "safekeeper"]
    _require(len(states) == 1 and states[0]["ready"] is True and states[0]["containerID"]
             and pod_spec["nodeName"], "original_safekeeper_container_not_ready")
    return {
        "serviceName": service_name, "serviceUID": service_uid, "pgPort": pg_port,
        "podName": pod_name, "podUID": pod_uid, "podHTTPPort": pod_http,
        "containerID": states[0]["containerID"], "restartCount": states[0]["restartCount"],
        "pvcName": pvc_name, "pvcUID": pvc_uid, "volumeName": volume_name, "nodeName": pod_spec["nodeName"],
    }


def _safekeeper_observation(read_raw, deadline, namespace, tenant, timeline, keeper):
    # Kubernetes assigns no direct listener to the verifier. Proxy the exact
    # Pod and original HTTP port over the authenticated kubeconfig connection.
    path = "/api/v1/namespaces/{}/pods/{}:{}/proxy/v1/".format(
        namespace, keeper["podName"], keeper["podHTTPPort"])
    node_id = _positive(_read(read_raw, deadline, path + "status")["id"], "invalid_safekeeper_node_id")
    status = _read(read_raw, deadline, path + "tenant/" + tenant + "/timeline/" + timeline)
    _require(status["tenant_id"] == tenant and status["timeline_id"] == timeline,
             "safekeeper_timeline_identity_changed")
    membership = status["mconf"]
    generation = membership["generation"]
    current_members = membership["members"]
    _require(type(generation) is int and generation >= 0, "invalid_safekeeper_generation")
    _require(membership["new_members"] is None and isinstance(current_members, list),
             "safekeeper_membership_not_original_three")
    members = []
    if generation == 0:
        _require(not current_members, "invalid_static_walproposer_membership")
        mode = "static_walproposer"
    else:
        _require(len(current_members) == 3, "safekeeper_membership_not_original_three")
        mode = "generation_membership"
        members = sorted((_positive(member["id"], "invalid_safekeeper_member_id"),
                          *_target(member["host"], member["pg_port"], namespace), member["host"])
                         for member in current_members)
        _require(len({entry[0] for entry in members}) == 3
                 and any(entry[:3] == (node_id, keeper["serviceName"], keeper["pgPort"]) for entry in members),
                 "safekeeper_member_does_not_match_original_pod")
    term = _positive(status["acceptor_state"]["term"], "invalid_safekeeper_term")
    flush, commit = status["flush_lsn"], status["commit_lsn"]
    _require(_lsn(flush) >= _lsn(commit), "safekeeper_commit_exceeds_durable_wal")
    return {"nodeID": node_id, "membershipMode": mode, "generation": generation,
            "members": [list(member[:3]) for member in members],
            "advertisedHosts": [member[3] for member in members], "term": term,
            "flushLSN": flush, "commitLSN": commit}


def _bind(kube, read_raw, core_namespace, vm, sql_identity, project_id, branch_id, endpoint_id, deadline):
    _require(_LABEL.fullmatch(core_namespace), "invalid_original_core_namespace")
    writer_ns = vm["metadata"]["namespace"]
    _require(isinstance(writer_ns, str) and _LABEL.fullmatch(writer_ns), "invalid_writer_namespace")
    ns = core_namespace
    spec, writer = _writer_config(kube, deadline, vm, writer_ns, project_id, branch_id, endpoint_id)
    tenant, timeline = spec["tenant_id"], spec["timeline_id"]
    _require(all(isinstance(value, str) and _NEON_ID.fullmatch(value) for value in (tenant, timeline)),
             "invalid_original_tenant_or_timeline")
    _require((sql_identity["project_id"], sql_identity["branch_id"], sql_identity["endpoint_id"],
              sql_identity["tenant_id"], sql_identity["timeline_id"])
             == (project_id, branch_id, endpoint_id, tenant, timeline), "public_writer_sql_binding_changed")
    _require(sql_identity["in_recovery"] is False and sql_identity["fsync"] == "on"
             and sql_identity["synchronous_commit"] == "on"
             and sql_identity["synchronous_standby_names"] == "walproposer", "public_writer_not_synchronous")
    config_targets = _target_strings(spec["safekeeper_connstrings"], ns, writer_ns)
    active = sql_identity["safekeepers"]
    _require(isinstance(active, str) and 1 <= len(active) <= 1024, "invalid_live_writer_safekeepers")
    prefix = re.match(r"g#([1-9][0-9]{0,9}):", active)
    sql_generation = int(prefix[1]) if prefix else None
    targets = _target_strings((active[prefix.end():] if prefix else active).split(","), ns, writer_ns)
    _require(config_targets == targets, "sql_safekeepers_differ_from_original_config")
    keepers = []
    for service, port in sorted(targets):
        keeper = _keeper_binding(kube, deadline, ns, service, port)
        keeper["baseline"] = _safekeeper_observation(read_raw, deadline, ns, tenant, timeline, keeper)
        keepers.append(keeper)
    for field in ("serviceUID", "podUID", "containerID", "pvcUID", "volumeName"):
        _require(len({keeper[field] for keeper in keepers}) == 3, "safekeeper_storage_members_not_distinct")
    origin = keepers[0]["baseline"]
    _require(len({keeper["baseline"]["nodeID"] for keeper in keepers}) == 3,
             "safekeeper_membership_differs_from_original_writer")
    for keeper in keepers:
        baseline = keeper["baseline"]
        _require(all(baseline[field] == origin[field] for field in _MEMBERSHIP_AND_TERM),
                 "safekeeper_membership_or_term_differs")
    mode = origin["membershipMode"]
    if mode == "static_walproposer":
        # The standard controller disables membership-managed timeline creation.
        # The actual Writer settings and frozen Kubernetes members define this set.
        _require(sql_generation is None, "static_walproposer_sql_generation_must_be_absent")
    else:
        _require({tuple(member[1:]) for member in origin["members"]} == targets
                 and sql_generation in (None, origin["generation"]),
                 "safekeeper_membership_differs_from_original_writer")
    return {"namespace": ns, "writerNamespace": writer_ns, "tenantID": tenant, "timelineID": timeline, "writer": writer, "keepers": keepers,
            "membershipMode": mode}


def bind_wal(kube, read_raw, core_namespace, vm, sql_identity, *, project_id, branch_id, endpoint_id):
    """Bind exact current Writer, SQL and the three original members before the test."""
    try:
        return _bind(kube, read_raw, core_namespace, vm, sql_identity, project_id, branch_id, endpoint_id,
                     _deadline(90))
    except (KeyError, TypeError, ValueError, binascii.Error):
        raise WalProofError("invalid_original_writer_or_safekeeper_binding") from None


def _check_original_resources(kube, deadline, binding):
    ns, writer = binding["namespace"], binding["writer"]
    writer_ns = binding.get("writerNamespace", ns)
    vm = _read(kube, deadline, "-n", writer_ns, "get", "virtualmachine.vm.neon.tech", writer["vmName"])
    spec, current = _writer_config(kube, deadline, vm, writer_ns, writer["projectID"], writer["branchID"], writer["endpointID"])
    _require(writer == current and (spec["tenant_id"], spec["timeline_id"])
             == (binding["tenantID"], binding["timelineID"]), "original_writer_wal_identity_changed")
    for keeper in binding["keepers"]:
        fresh = _keeper_binding(kube, deadline, ns, keeper["serviceName"], keeper["pgPort"])
        _require(all(keeper[field] == current for field, current in fresh.items()),
                 "original_safekeeper_kubernetes_identity_changed")


def _verify(kube, read_raw, binding, insert_lsn, flush_lsn, seconds):
    inserted, threshold = _lsn(insert_lsn), _lsn(flush_lsn)
    _require(0 < inserted < threshold, "invalid_original_commit_wal_bound")
    deadline = _deadline(seconds)
    ns, tenant, timeline = binding["namespace"], binding["tenantID"], binding["timelineID"]
    _check_original_resources(kube, deadline, binding)
    while time.monotonic() < deadline:
        try:
            observations = []
            for keeper in binding["keepers"]:
                observed = _safekeeper_observation(read_raw, deadline, ns, tenant, timeline, keeper)
                original = keeper["baseline"]
                _require(all(observed[field] == original[field] for field in ("nodeID", *_MEMBERSHIP_AND_TERM)),
                         "original_safekeeper_membership_or_term_changed")
                _require(all(_lsn(observed[field]) >= _lsn(original[field]) for field in ("flushLSN", "commitLSN")),
                         "original_safekeeper_wal_moved_backwards")
                observations.append(observed)
            if all(_lsn(row["flushLSN"]) >= threshold and _lsn(row["commitLSN"]) >= threshold
                   for row in observations):
                _check_original_resources(kube, deadline, binding)
                return {"status": "PASS", "binding": binding, "membershipMode": binding["membershipMode"],
                        "preCommitInsertLSN": insert_lsn,
                        "postCommitFlushLSN": flush_lsn, "observations": observations}
        except _ReadUnavailable:
            pass
        time.sleep(min(2, max(0, deadline - time.monotonic())))
    raise WalProofError("original_three_safekeepers_did_not_reach_commit_bound")


def verify_wal(kube, read_raw, binding, insert_lsn, flush_lsn, *, seconds=120):
    """Require all three original members to cover the frozen post-commit bound."""
    try:
        return _verify(kube, read_raw, binding, insert_lsn, flush_lsn, seconds)
    except (KeyError, TypeError, ValueError, binascii.Error):
        raise WalProofError("invalid_original_safekeeper_observation") from None
