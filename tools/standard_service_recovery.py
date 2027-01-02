"""Private handoff between control-recovery-transition and dsga-service-recovery.

The site runner transports bytes between independently authenticated jobs. It
must use the original archive, not fields copied out of a command log. Nothing
here grants authority, opens a socket, submits a retry, or authorizes SQL.
"""
import base64
import hashlib
import json
import re

_GENERATION = ("project_id", "branch_id", "endpoint_id", "runtime_operation_id",
               "namespace", "vm_uid", "compute_instance_id", "config_uid", "incarnation")
_TARGET = ("vm_uid", "compute_id", "pg_boot_id", "owner_epoch", "holder_sha256",
           "sequence", "journal_sha256")
_OWNERSHIP = ("lease_uid", "agent_uid", "runner_uid", "selection_uid")
_REPORT = ("status", "plan_sha256", "journal_sha256", "sequence")
_ORIGINAL = ("generation", "archive", "operation_id", "request_id", "selector_sha256", "plan_sha256")
_LIMIT = 4 * 4096  # RecoveryTransitionMaxBytes
_JOURNAL = 1 << 20  # journal.MaxRawBytes


def _require(ok):
    if not ok:
        raise ValueError("inspect original recovery operation")


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _wire(fields):
    # control uses Go struct order and JSON HTML escaping. All identifiers
    # have already been limited to the printable ASCII wire grammar.
    text = json.dumps(fields, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026").encode()


def _unique(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result)
        result[key] = value
    return result


def _fields(value, keys):
    _require(type(value) is dict and value.keys() == set(keys))
    return {k: value[k] for k in keys}


def _load(raw, keys, limit=_LIMIT):
    _require(type(raw) is bytes and 0 < len(raw) <= limit)
    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise ValueError("invalid recovery envelope") from None
    return _fields(obj, keys)


def _id(text):
    _require(isinstance(text, str) and re.fullmatch(r"[!-~]{1,128}", text))


def _hash(text):
    _require(isinstance(text, str) and re.fullmatch("[0-9a-f]{64}", text))


def _positive(text):
    _require(isinstance(text, str) and re.fullmatch("[1-9][0-9]{0,19}", text)
             and int(text) < 1 << 64)
    return int(text)


def _target(obj):
    target = _fields(obj, _TARGET)
    for key in ("vm_uid", "compute_id"):
        _id(target[key])
    for key in ("pg_boot_id", "owner_epoch", "sequence"):
        _positive(target[key])
    for key in ("holder_sha256", "journal_sha256"):
        _hash(target[key])
    return target


def _original(capture, transition):
    requested = _load(capture, ("generation", "operation_id", "request_id"))
    item = _load(transition, _ORIGINAL)
    _require(all(item[key] == val for key, val in requested.items()))
    generation = _fields(item["generation"], _GENERATION)
    for text in (*generation.values(), item["operation_id"], item["request_id"]):
        _id(text)
    namespace = generation["namespace"]
    _require(len(namespace) <= 63 and re.fullmatch("[a-z0-9]([-a-z0-9]*[a-z0-9])?", namespace))
    _require(re.fullmatch("[0-9a-f]{32}", generation["incarnation"])
             and generation["incarnation"] != "0" * 32)
    _require(generation["runtime_operation_id"] != item["operation_id"])
    index = _fields(item["archive"], ("generation_sha256", "original", *_OWNERSHIP, "selection_sha256"))
    _require(index["generation_sha256"] == _digest(_wire(generation)))
    for key in _OWNERSHIP:
        _id(index[key])
    _hash(index["selection_sha256"])
    _hash(item["selector_sha256"])
    target = _target(index["original"])
    _require(target["vm_uid"] == generation["vm_uid"] and target["compute_id"] == generation["compute_instance_id"])
    intent = dict(target=target, action="recover_service_lifecycle", selector=item["selector_sha256"])
    _require(_digest(_wire(intent)) == item["plan_sha256"])
    return item, target


def _report(raw, expected, plan, target):
    row = _load(raw, _REPORT, 4096)
    _require(row == dict(status=expected, plan_sha256=plan,
                         journal_sha256=target["journal_sha256"], sequence=target["sequence"]))
    return row


def _status(raw, expected, sent):
    _require(_load(raw, ("status", "input_sha256"), 4096) ==
             dict(status=expected, input_sha256=_digest(sent)))


def prepare_reservation(capture, archived, transition, original, planned):
    """Return the exact archived bytes for reserve, never a re-encoded plan."""
    _status(archived, "archived", capture)
    item, target = _original(capture, transition)
    _require(_target(_load(original, _TARGET, 4096)) == target)
    _report(planned, "plan", item["plan_sha256"], target)
    return transition


def owner_dispatch(capture, transition, reserved, claimed):
    """Used once after the control plane durably consumes its claim."""
    item, target = _original(capture, transition)
    _status(reserved, "reserved", transition)
    _status(claimed, "claimed_once", transition)
    return item["plan_sha256"], _wire(target)


def _inspection(capture, transition, prepared, inspector_input):
    """Read-only reconciliation works even if the apply response was lost."""
    _status(prepared, "inspection_prepared", transition)
    item, target = _original(capture, transition)
    reading = _load(inspector_input, ("original", "current", "before_base64"),
                    (_JOURNAL + 2) // 3 * 4 + 2 * 4096 + 256)
    _require(_target(reading["original"]) == target)
    current = _target(reading["current"])
    _require(int(current["sequence"]) > int(target["sequence"]) and
             current["journal_sha256"] != target["journal_sha256"] and
             all(current[k] == target[k] for k in _TARGET if k not in ("journal_sha256", "sequence")))
    data = reading["before_base64"]
    _require(isinstance(data, str) and data.isascii())
    try:
        before = base64.b64decode(data, validate=True)
    except ValueError:
        raise ValueError("invalid recovery evidence") from None
    _require(0 < len(before) <= _JOURNAL and base64.b64encode(before).decode() == data
             and _digest(before) == target["journal_sha256"])
    return item, current


def inspection_request(capture, transition, prepared, inspector_input):
    """Return the original private payload only after matching the preimage."""
    item, _ = _inspection(capture, transition, prepared, inspector_input)
    return item["plan_sha256"], inspector_input


def settlement(capture, transition, prepared, inspector_input, inspected):
    """Supply only an independent inspector result to settle or recorded."""
    item, current = _inspection(capture, transition, prepared, inspector_input)
    item["inspection"] = _report(inspected, "original_confirmed", item["plan_sha256"], current)
    payload = _wire(item)
    _require(len(payload) <= _LIMIT)
    return payload


def check_recorded(payload, response):
    """Metadata settlement alone does not demonstrate SQL availability."""
    _status(response, "original_recorded", payload)


class RecoveryUnconfirmed(RuntimeError):
    """Restricted operation stage only. Never surface transport payloads."""


def _invoke(stage, call, *args):
    try:
        return call(*args)
    except Exception:
        # The caller must use the original durable intent for reconciliation.
        # Do not include a credential, journal, or exception chain in diagnostics.
        pass
    raise RecoveryUnconfirmed(stage)


def dispatch_once(capture, archived, transition, original, *, control, owner):
    """Submit only the original closed Owner intent, once per durable claim.

    The site runner supplies authenticated, deadline-bound transports. It must
    persist the original inputs and never retry a write after a lost reply.
    """
    _status(archived, "archived", capture)
    item, target = _original(capture, transition)
    _require(_target(_load(original, _TARGET, 4096)) == target)
    planned = _invoke("plan", owner, ("plan",), original)
    body = prepare_reservation(capture, archived, transition, original, planned)
    reserved = _invoke("reserve", control, "reserve", body)
    _status(reserved, "reserved", body)
    claimed = _invoke("claim", control, "claim", body)
    plan, request = owner_dispatch(capture, body, reserved, claimed)
    _require(plan == item["plan_sha256"])
    # Even an affirmative apply response is not evidence for settlement.
    _invoke("apply", owner, ("apply", plan), request)


def inspect_original(capture, transition, prepared, inspector_input, *, owner):
    """After apply or an ambiguous reply, only inspect the original intent."""
    plan, body = inspection_request(capture, transition, prepared, inspector_input)
    observed = _invoke("inspect", owner, ("inspect", plan), body)
    settlement(capture, transition, prepared, inspector_input, observed)
    return observed


def record_original(capture, transition, prepared, inspector_input, inspected, *, control, read_only):
    """Commit once or reconcile an ambiguous settlement with a read only."""
    _require(type(read_only) is bool)
    payload = settlement(capture, transition, prepared, inspector_input, inspected)
    mode = "recorded" if read_only else "settle"
    check_recorded(payload, _invoke(mode, control, mode, payload))


_INSPECT = "control-recovery-inspect"
_CONTROL = "control-recovery-transition"
_OWNER = "dsga-service-recovery"


def _component(value):
    _require(type(value) is str and len(value) <= 63
             and re.fullmatch("[a-z0-9]([-a-z0-9]*[a-z0-9])?", value))
    return value


def command_container(role, image, arguments, *, user, database=None, timeout=None,
                      actor=None, socket_name=None):
    """Build the single command for a private, non-restarting recovery Pod.

    The installer supplies release-bound images, validated Volume sources,
    resource limits, identities and deadlines. Bind only the listed volumes.
    Deliver the request on stdin after matching the Pod UID, never in the
    manifest. Do not replay a command on an ambiguous attach.
    """
    _require(type(arguments) is tuple and all(type(a) is str for a in arguments))
    _require(type(user) is int and 0 <= user < 1 << 31)
    _require(type(image) is str and len(image) <= 512 and
             re.fullmatch(r"[a-z0-9][-a-z0-9.]*(:[0-9]+)?(/[a-z0-9][a-z0-9._-]*)+@sha256:[0-9a-f]{64}", image))
    _require(role in (_CONTROL, _INSPECT, _OWNER))
    env, mounts = [], []

    def variable(name, value):
        env.append(dict(name=name, value=value))

    def mount(name, path, writable=False):
        mounts.append(dict(name=name, mountPath=path, readOnly=not writable))

    if role == _OWNER:
        _require(database is None and timeout is None and actor is None)
        _require(type(socket_name) is str and re.fullmatch(r"[A-Za-z0-9_][-A-Za-z0-9_.]*", socket_name))
        socket = "/run/owner/" + socket_name
        _require(len(socket) <= 100)
        _require(arguments == ("plan",) or
                 len(arguments) == 2 and arguments[0] in ("apply", "inspect"))
        if len(arguments) == 2:
            _hash(arguments[1])
            mount("owner-evidence", "/run/evidence", arguments[0] == "apply")
            variable("DSGA_RECOVERY_EVIDENCE_DIR", "/run/evidence")
        mount("owner-control", "/run/owner")
        variable("DSGA_CONTROL_SOCKET", socket)
    else:
        _require(socket_name is None and user > 0 and type(timeout) is int and 0 < timeout <= (2**63-1)//10**9)
        _require(type(database) is tuple and len(database) == 2)
        secret, key = database
        _require(type(secret) is str and len(secret) <= 253 and all(_component(s) for s in secret.split(".")))
        _require(type(key) is str and len(key) <= 253 and re.fullmatch(r"[A-Za-z0-9_.-]+", key)
                 and key != "." and not key.startswith(".."))
        ref = dict(name=secret, key=key, optional=False)
        env.append(dict(name="NEON_V2_DATABASE_URL", valueFrom=dict(secretKeyRef=ref)))
        if role == _INSPECT:
            _require(not arguments and actor is None)
            variable("NEON_DSGA_INSPECTION_TIMEOUT", str(timeout) + "s")
        else:
            _require(len(arguments) == 1 and arguments[0] in
                     ("archive", "reserve", "claim", "prepare-inspection", "settle", "recorded"))
            _id(actor)
            _require("$" not in actor)
            variable("NEON_DSGA_RECOVERY_TIMEOUT", str(timeout) + "s")
            variable("NEON_DSGA_RECOVERY_ACTOR_ID", actor)
            variable("NEON_DSGA_RECOVERY_ARCHIVE", "/run/archive")
            mount("control-archive", "/run/archive", arguments[0] in ("archive", "prepare-inspection"))
            mount("control-identity", "/var/run/secrets/kubernetes.io/serviceaccount")
    security = dict(runAsUser=user, runAsGroup=user, runAsNonRoot=user != 0,
                    readOnlyRootFilesystem=True, allowPrivilegeEscalation=False,
                    capabilities=dict(drop=["ALL"]), seccompProfile=dict(type="RuntimeDefault"))
    return dict(name=role, image=image, command=["/usr/bin/" + role], args=list(arguments),
                securityContext=security, env=env, volumeMounts=mounts,
                stdin=True, stdinOnce=True, tty=False)


def _cluster_name(text):
    _require(isinstance(text, str) and len(text) <= 253 and all(_component(s) for s in text.split(".")))
    return text


def _private_storage(name, claim, path, writable):
    # Only a dedicated, pre-provisioned per-operation directory may be mounted.
    # The commands verify its ownership and private mode inside the container.
    _cluster_name(claim)
    _require(type(path) is str and path and not path.startswith("/") and
             all(_component(s) for s in path.split("/")))
    return dict(name=name, persistentVolumeClaim=dict(claimName=claim, readOnly=not writable))


def _agent_socket(agent, reference, socket):
    # Resolve the live Agent's declared command channel. Never mount its host
    # directory, an arbitrary socket or the narrower resource-observation port.
    from pathlib import PurePosixPath
    _fields(reference, ("namespace", "uid", "node", "container", "controlSocketPath", "hostDirectory"))
    _component(reference["namespace"])
    _component(reference["container"])
    _id(reference["uid"])
    meta, spec = agent["metadata"], agent["spec"]
    _require(agent["status"]["phase"] == "Running" and not meta.get("deletionTimestamp")
             and meta["uid"] == reference["uid"] and meta["namespace"] == reference["namespace"]
             and spec["nodeName"] == _cluster_name(reference["node"]))
    container, = [c for c in spec["containers"] if c["name"] == reference["container"]]
    # The site resolves the path from the running Agent's release-bound
    # config.json (dsga.controlSocketPath), not from the command's environment.
    path = PurePosixPath(reference["controlSocketPath"])
    _require(path.root == "/" and path.as_posix() == reference["controlSocketPath"]
             and ".." not in path.parts and path.parent.name and path.name == socket)
    mount, = [v for v in container["volumeMounts"] if v["mountPath"] == str(path.parent)]
    _require(mount["name"] == "dsga-owner-control")
    _require(not any(k in mount for k in ("subPath", "subPathExpr", "mountPropagation")))
    volume, = [v for v in spec["volumes"] if v["name"] == mount["name"]]
    host = volume["hostPath"]
    directory = PurePosixPath(host["path"])
    _require(host.get("type") == "Directory" and host["path"] == reference["hostDirectory"] and directory.root == "/"
             and str(directory) == host["path"] and ".." not in directory.parts and directory.name)
    return dict(name="owner-control", hostPath=dict(type="Socket", path=str(directory / socket)))


def recovery_pod(name, namespace, role, image, args, *, user, resources, deadline, account=None,
                 database=None, timeout=None, actor=None, agent=None, owner=None, socket_name=None, storage=None):
    """Render a one-shot Pod. The installer provides the reviewed site inputs.

    Use a private per-operation volume, a serving API service account for the
    transition command only, and the original Lease holder for the Owner.
    No input payload or journal bytes may be placed in the Pod manifest.
    """
    _component(name)
    _component(namespace)
    _require(type(deadline) is int and 0 < deadline < 1 << 63 and
             (timeout is None or type(timeout) is int and timeout < deadline))
    _fields(resources, ("requests", "limits"))
    for entry in resources.values():
        _fields(entry, ("cpu", "memory"))
        _require(all(type(s) is str and s and s == s.strip() for s in entry.values()))
    command = command_container(role, image, args, user=user, database=database,
                                timeout=timeout, actor=actor, socket_name=socket_name)
    command["resources"] = {key: dict(value) for key, value in resources.items()}
    volumes = []
    spec = dict(containers=[command], restartPolicy="Never", activeDeadlineSeconds=deadline,
                automountServiceAccountToken=False, enableServiceLinks=False, volumes=volumes)
    if role == _OWNER:
        _require(type(agent) is dict and type(owner) is dict and account is None and
                 owner.get("namespace") == namespace)
        try:
            volumes.append(_agent_socket(agent, owner, socket_name))
        except (KeyError, TypeError, ValueError):
            raise ValueError("original Owner channel unavailable") from None
        # A scheduler-enforced match keeps taints, resources and admission in effect.
        spec["affinity"] = {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {
            "nodeSelectorTerms": [{"matchFields": [
                dict(key="metadata.name", operator="In", values=[owner["node"]])]}]}}}
    else:
        _require(agent is None and owner is None)
    if role == _CONTROL:
        spec["serviceAccountName"] = _cluster_name(account)
        volumes.append(dict(name="control-identity", projected=dict(sources=[
            dict(serviceAccountToken=dict(path="token")),
            dict(configMap=dict(name="kube-root-ca.crt", items=[dict(key="ca.crt", path="ca.crt")]))
        ])))
    else:
        _require(account is None)
    persistent = [m for m in command["volumeMounts"] if m["name"] in ("control-archive", "owner-evidence")]
    if persistent:
        path, = persistent
        _fields(storage, ("claim", "directory"))
        volumes.append(_private_storage(path["name"], storage["claim"], storage["directory"], not path["readOnly"]))
        path["subPath"] = storage["directory"]
    else:
        _require(storage is None)
    for mount in command["volumeMounts"]:
        if mount["name"] == "owner-control":
            mount["mountPath"] += "/" + socket_name
    _require({v["name"] for v in volumes} == {m["name"] for m in command["volumeMounts"]})
    return dict(apiVersion="v1", kind="Pod", metadata=dict(name=name, namespace=namespace), spec=spec)
