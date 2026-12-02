#!/usr/bin/env python3
"""Verify the NeonVM CRD supply and upgrade the Runtime version contract in place."""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import yaml

ROOT = Path(__file__).resolve().parents[1]
VM = "virtualmachines.vm.neon.tech"
NAMES = {VM, "ippools.vm.neon.tech", "virtualmachinemigrations.vm.neon.tech"}
FIELD = "runtimeContractVersion"
RULES = "x-kubernetes-validations"
RULE = ("has(self.runtimeContractVersion) == has(oldSelf.runtimeContractVersion) && "
        "(!has(self.runtimeContractVersion) || self.runtimeContractVersion == oldSelf.runtimeContractVersion)")
API = "neonvm-runtime-crd-upgrade/v1"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def rawsha(data):
    return hashlib.sha256(data).hexdigest()


def signature(document):
    return rawsha(json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def version(doc):
    versions = doc["spec"]["versions"]
    selected = [(n, item) for n, item in enumerate(versions) if item["name"] == "v1"]
    require(len(selected) == 1 and selected[0][1].get("served") and selected[0][1].get("storage"),
            "the original v1 served/storage version is required")
    return selected[0]


def bootstrap(schema):
    return schema["openAPIV3Schema"]["properties"]["spec"]["properties"]["dsgaBootstrap"]


def shapes(doc, entry):
    _, ver = version(doc)
    current = ver["schema"]
    old = copy.deepcopy(current)
    boot = bootstrap(old)
    field = boot["properties"].pop(FIELD)
    require(field["type"] == "integer" and field["format"] == "int32" and field["minimum"] == 0
            and field["maximum"] == 1 and "default" not in field and FIELD not in boot["required"],
            "runtime contract must be optional and have its original inclusive bounds")
    indexes = [i for i, rule in enumerate(boot[RULES]) if rule["rule"] == RULE]
    require(len(indexes) == 1, "immutable runtime contract CEL is missing or ambiguous")
    at = indexes[0]
    rule = boot[RULES].pop(at)
    require(signature(old) == entry["previousV1SchemaSha256"], "unsupported predecessor schema")
    return old, current, field, at, rule


def supply(root, source=None):
    raw = (root / "charts/neonvm/crds/neonvm.yaml").read_bytes()
    lockraw = (root / "locks/pg17-helm-crd-source.json").read_bytes()
    lock = json.loads(lockraw)
    require(rawsha(raw) == lock["bundleSha256"], "CRD bundle differs from its lock")
    ds = [d for d in yaml.safe_load_all(raw) if d]
    docs = {d["metadata"]["name"]: d for d in ds}
    entries = {d["crd"]: d for d in lock["files"]}
    require(len(ds) == len(lock["files"]) == 3 and set(docs) == set(entries) == NAMES, "CRD identities differ")
    for name, doc in docs.items():
        ent = entries[name]
        require(doc["kind"] == "CustomResourceDefinition" and doc["apiVersion"] == "apiextensions.k8s.io/v1",
                "incorrect resource type")
        spec = dict(doc["spec"])
        conversion = spec.pop("conversion", None)
        injection = doc["metadata"].get("annotations", {}).get("cert-manager.io/inject-ca-from")
        require(signature(spec) == ent["specSha256"] and signature([conversion, injection]) == ent["chartWebhookSha256"],
                "source spec or conversion webhook differs from its lock")
        if source:
            blob = subprocess.check_output(["git", "-C", str(source), "show", lock["commit"] + ":" + ent["path"]])
            require(rawsha(blob) == ent["sourceBlobSha256"] and yaml.safe_load(blob)["spec"] == spec,
                    "generated source and bundled spec differ")
    shapes(docs[VM], entries[VM])
    return docs[VM], entries[VM], {"source": lock["commit"], "bundleSHA256": rawsha(raw), "lockSHA256": rawsha(lockraw)}


def transition(live, target, entry):
    require(live["metadata"]["name"] == VM and live["spec"]["group"] == "vm.neon.tech"
            and live["spec"]["names"]["kind"] == "VirtualMachine", "unexpected live CRD identity")
    require("v1" in live["status"]["storedVersions"], "live v1 storage identity is missing")
    require(any(c["type"] == "Established" and c["status"] == "True" for c in live["status"]["conditions"]),
            "live CRD is not established")
    i, v = version(live)
    before, after, field, index, rule = shapes(target, entry)
    actual = v["schema"]
    require(actual == before or actual == after, "live v1 schema differs from both approved generations")
    metadata = live["metadata"]
    require(metadata.get("uid") and metadata.get("resourceVersion"), "missing live CRD identity")
    expected = copy.deepcopy(live["spec"])
    expected["versions"][i]["schema"] = after
    if actual == after:
        return [], expected
    base = f"/spec/versions/{i}/schema/openAPIV3Schema/properties/spec/properties/dsgaBootstrap"
    operations = [
        {"op": "test", "path": "/metadata/uid", "value": metadata["uid"]},
        {"op": "test", "path": "/metadata/resourceVersion", "value": metadata["resourceVersion"]},
        {"op": "test", "path": f"/spec/versions/{i}/name", "value": "v1"},
        {"op": "test", "path": base, "value": bootstrap(before)},
        {"op": "add", "path": base + "/properties/" + FIELD, "value": field},
        {"op": "add", "path": base + "/" + RULES + "/" + str(index), "value": rule},
    ]
    return operations, expected


def identities(items, current):
    result = {}
    for vm in items:
        uid = vm["metadata"]["uid"]
        require(uid and uid not in result, "invalid or repeated VM UID")
        b = vm["spec"].get("dsgaBootstrap")
        present = b is not None and FIELD in b
        value = b[FIELD] if present else None
        require(not present or (current and type(value) is int and value in (0, 1)),
                "retained VM contains an unrecognized runtime contract")
        result[uid] = [b is not None, present, value]
    return result


def webhook(live):
    return signature([live["spec"].get("conversion"), live["metadata"].get("annotations", {}).get("cert-manager.io/inject-ca-from")])


class Cluster:
    def __init__(self, args):
        self.cmd = [args.kubectl, "--request-timeout=30s"]
        if args.kubeconfig:
            self.cmd += ["--kubeconfig", args.kubeconfig]

    def read(self, *args):
        return json.loads(subprocess.check_output([*self.cmd, *args, "-o", "json"], timeout=55))

    def state(self):
        return self.read("get", "crd", VM)

    def members(self, current):
        return identities(self.read("get", VM, "--all-namespaces")["items"], current)

    def patch(self, ops, dry):
        # kubectl reads the patch from a mode-0600 file; only the planned CRD is addressed.
        with tempfile.NamedTemporaryFile("w", suffix=".json") as stream:
            json.dump(ops, stream)
            stream.flush()
            return self.read("patch", "crd", VM, "--type=json", "--patch-file", stream.name,
                             *(["--dry-run=server"] if dry else []))


def check_after(doc, uid, expected, hook):
    require(doc["metadata"]["uid"] == uid and doc["spec"] == expected and webhook(doc) == hook,
            "admission or another writer changed the CRD identity, schema, or conversion webhook")


def planned(cluster, target, entry, lock):
    group = cluster.read("get", "namespace", "kube-system")["metadata"]["uid"]
    live = cluster.state()
    uid = live["metadata"]["uid"]
    ops, expected = transition(live, target, entry)
    members = cluster.members(not ops)
    hook = webhook(live)
    if ops:
        check_after(cluster.patch(ops, True), uid, expected, hook)
    return {"apiVersion": API, "phase": "server-dry-run" if ops else "already-current",
            "clusterUID": group, "crdUID": uid, "resourceVersion": live["metadata"]["resourceVersion"],
            "sourceLock": lock, "webhookSHA256": hook, "targetSpecSHA256": signature(expected),
            "retainedVMs": members, "patch": ops}


def apply(cluster, target, entry, lock, plan):
    require(plan["apiVersion"] == API and plan["sourceLock"] == lock and
            cluster.read("get", "namespace", "kube-system")["metadata"]["uid"] == plan["clusterUID"],
            "plan is for a different release or cluster")
    live = cluster.state()
    ops, expected = transition(live, target, entry)
    uid, hook, members = plan["crdUID"], plan["webhookSHA256"], plan["retainedVMs"]
    require(live["metadata"]["uid"] == uid and webhook(live) == hook and signature(expected) == plan["targetSpecSHA256"],
            "target identity or non-schema fields changed")
    def check_vms(values):
        require(all(values.get(k) == v for k, v in members.items()), "retained VM runtime contract changed")
    check_vms(cluster.members(not ops))
    if ops:
        require(ops == plan["patch"] and live["metadata"]["resourceVersion"] == plan["resourceVersion"],
                "preview changed; obtain a fresh plan")
        check_after(cluster.patch(ops, True), uid, expected, hook)
        check_after(cluster.patch(ops, False), uid, expected, hook)
    after = cluster.state()
    check_after(after, uid, expected, hook)
    require(not transition(after, target, entry)[0], "runtime contract schema missing after update")
    check_vms(cluster.members(True))
    return {"apiVersion": API, "phase": "verified", "clusterUID": plan["clusterUID"], "crdUID": uid,
            "changedThisRun": bool(ops), "resourceVersion": after["metadata"]["resourceVersion"],
            "sourceLock": lock, "targetSpecSHA256": signature(expected), "webhookSHA256": hook,
            "retainedVMCount": len(members), "retainedVMSHA256": signature(members)}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=("verify", "plan", "apply"))
    p.add_argument("--root", type=Path, default=ROOT)
    p.add_argument("--autoscaling-source", type=Path)
    p.add_argument("--kubectl", default="kubectl")
    p.add_argument("--kubeconfig")
    p.add_argument("--out", type=Path)
    p.add_argument("--plan", type=Path)
    p.add_argument("--plan-sha256")
    args = p.parse_args()
    target, entry, lock = supply(args.root, args.autoscaling_source)
    package = args.root / "standard-source-lock.json"
    if package.is_file():
        require(json.loads(package.read_bytes()).get("neonvmCRDs") == lock, "standard package CRD binding differs")
    if args.command == "verify":
        print(json.dumps(lock)); return
    require(args.out and not args.out.exists(), "a fresh output receipt path is required")
    cluster = Cluster(args)
    if args.command == "plan":
        result = planned(cluster, target, entry, lock)
    else:
        require(args.plan and args.plan_sha256, "apply requires the reviewed plan and its SHA256")
        raw = args.plan.read_bytes()
        require(rawsha(raw) == args.plan_sha256, "reviewed plan digest mismatch")
        result = apply(cluster, target, entry, lock, json.loads(raw))
        result["planSHA256"] = args.plan_sha256
    data = (json.dumps(result, sort_keys=True, indent=2) + "\n").encode()
    with os.fdopen(os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
        out.write(data)
    print(json.dumps({"phase": result["phase"], "sha256": rawsha(data), "crdUID": result["crdUID"]}))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
