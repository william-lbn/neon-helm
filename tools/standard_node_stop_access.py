"""Authorize the installed Scheduler to read one trusted immutable node-stop claim."""
import hashlib
import json
import re


NAMESPACE = "kube-system"
SCHEDULER = "autoscale-scheduler"
SOURCE_KEY = "ordinary-stop.json"
SOURCE_MARKER = "internal.autoscaling.neon.tech/dsga-ordinary-stop-source-kind"
SOURCE_FINALIZER = "autoscaling.neon.tech/dsga-ordinary-stop-source-protection"
RBAC = "rbac.authorization.k8s.io"
SCOPES = {"ordinary-pod-node-stop-v1", "managed-pre-birth-node-stop-v1", "managed-unpublished-boot-node-stop-v1"}
IDENTITY = re.compile(r"[a-z0-9](?:[-.a-z0-9]{0,251}[a-z0-9])?")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def identity(value, keys):
    return isinstance(value, dict) and set(value) == set(keys) and all(
        isinstance(v, str) and IDENTITY.fullmatch(v) for v in value.values()
    )


def validate_reference(reference):
    required = {"apiVersion", "scope", "clusterUID", "node", "pod", "claim", "sha256"}
    require(isinstance(reference, dict) and set(reference) == required and
            reference["apiVersion"] == "neon-dsga-node-stop-access/v1" and reference["scope"] in SCOPES and
            isinstance(reference["clusterUID"], str) and IDENTITY.fullmatch(reference["clusterUID"]) and
            identity(reference["node"], ("name", "uid")) and identity(reference["pod"], ("namespace", "name", "uid")) and
            identity(reference["claim"], ("namespace", "name", "uid")) and
            reference["claim"]["namespace"] == NAMESPACE and
            isinstance(reference["sha256"], str) and re.fullmatch(r"[a-f0-9]{64}", reference["sha256"]),
            "Original node-stop access reference is malformed")
    scope, uid = reference["scope"], reference["pod"]["uid"]
    key = scope + ":" + uid if scope == "managed-unpublished-boot-node-stop-v1" else uid
    require(reference["claim"]["name"] == "dsga-os-" + hashlib.sha256(key.encode()).hexdigest()[:55],
            "Source name is not bound to the original Pod and stop scope")


def validate_claim(obj, reference):
    claim = reference["claim"]
    node, pod, scope = reference["node"], reference["pod"], reference["scope"]
    require(isinstance(obj, dict) and obj.get("kind") == "ConfigMap" and obj.get("apiVersion") == "v1",
            "Original immutable source is missing")
    meta, data = obj.get("metadata", {}), obj.get("data", {})
    owners = meta.get("ownerReferences", [])
    require(all(meta.get(key) == claim[key] for key in ("namespace", "name", "uid")) and
            meta.get("resourceVersion") and not meta.get("deletionTimestamp") and obj.get("immutable") is True and
            set(data) == {SOURCE_KEY} and isinstance(data[SOURCE_KEY], str) and not obj.get("binaryData") and
            meta.get("annotations", {}).get(SOURCE_MARKER) == scope and SOURCE_FINALIZER in meta.get("finalizers", []) and
            owners == [{"apiVersion": "v1", "kind": "Node", "name": node["name"], "uid": node["uid"],
                        "controller": True, "blockOwnerDeletion": True}],
            "Original immutable source namespace, UID, owner or protection changed")
    raw = data[SOURCE_KEY].encode()
    require(len(raw) <= 950000 and hashlib.sha256(raw).hexdigest() == reference["sha256"],
            "Original immutable source digest changed")
    body = json.loads(raw)
    binding, placement = body.get("binding", {}), body.get("placement", {})
    require(body.get("scope") == scope and binding.get("node_name") == node["name"] and
            binding.get("node_uid") == node["uid"] and placement.get("namespace") == pod["namespace"] and
            placement.get("pod_name") == pod["name"] and placement.get("pod_uid") == pod["uid"],
            "Source facts differ from the original Node or Pod")


def plans_for(claim):
    name = claim["name"]
    metadata = {"name": name, "namespace": NAMESPACE, "ownerReferences": [
        {"apiVersion": "v1", "kind": "ConfigMap", "name": name, "uid": claim["uid"]}]}
    role = {"apiVersion": RBAC + "/v1", "kind": "Role", "metadata": metadata,
            "rules": [{"apiGroups": [""], "resources": ["configmaps"], "resourceNames": [name], "verbs": ["get"]}]}
    binding = {"apiVersion": RBAC + "/v1", "kind": "RoleBinding", "metadata": metadata,
               "roleRef": {"apiGroup": RBAC, "kind": "Role", "name": name},
               "subjects": [{"kind": "ServiceAccount", "name": SCHEDULER, "namespace": NAMESPACE}]}
    return role, binding


def verify_plan(actual, planned):
    fields = ("rules",) if planned["kind"] == "Role" else ("roleRef", "subjects")
    meta = actual.get("metadata", {})
    require(actual.get("apiVersion") == planned["apiVersion"] and actual.get("kind") == planned["kind"] and
            meta.get("uid") and meta.get("resourceVersion") and not meta.get("deletionTimestamp") and
            all(meta.get(key) == value for key, value in planned["metadata"].items()) and
            all(actual.get(key) == planned[key] for key in fields),
            "Existing source-reader resource differs from the exact original claim")


def scheduler_identity(site):
    deployment = site.get("deployment", SCHEDULER, NAMESPACE)
    account = site.get("serviceaccount", SCHEDULER, NAMESPACE)
    require(deployment and account and not deployment["metadata"].get("deletionTimestamp") and
            deployment["metadata"].get("uid") and account["metadata"].get("uid") and
            not account["metadata"].get("deletionTimestamp") and
            deployment["spec"]["template"]["spec"]["serviceAccountName"] == SCHEDULER,
            "Original Scheduler service account is unavailable")
    return deployment["metadata"]["uid"], account["metadata"]["uid"]


def authorize(site, reference):
    validate_reference(reference)
    require(site.kube("get", "namespace", NAMESPACE)["metadata"]["uid"] == reference["clusterUID"],
            "Original source belongs to a different cluster")
    name = reference["claim"]["name"]
    scheduler = scheduler_identity(site)
    plans = plans_for(reference["claim"])

    def verify_source():
        validate_claim(site.get("configmap", name, NAMESPACE), reference)
        require(scheduler_identity(site) == scheduler, "Original Scheduler changed during source authorization")

    def find(plan):
        return site.get(plan["kind"], name, NAMESPACE)

    verify_source()
    for plan in plans:
        current = find(plan)
        if current is not None:
            verify_plan(current, plan)
    adopted = {}
    for plan in plans:
        verify_source()
        current = find(plan)
        if current is None:
            try:
                site.command("kubectl", "create", "-f", "-", "-o", "json",
                             input=json.dumps(plan).encode(), timeout=15)
            except RuntimeError:
                if find(plan) is None:
                    raise
            current = find(plan)
        require(current is not None, "New source-reader resource could not be read back")
        verify_plan(current, plan)
        adopted[plan["kind"]] = current["metadata"]["uid"]
    verify_source()
    return {"status": "ORIGINAL_PROOF_GET_AUTHORIZED", "claim": reference["claim"], "sha256": reference["sha256"],
            "schedulerServiceAccountUID": scheduler[1], "readerRoleUID": adopted["Role"],
            "readerRoleBindingUID": adopted["RoleBinding"]}
