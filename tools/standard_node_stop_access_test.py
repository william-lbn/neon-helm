import copy
import hashlib
import json
import unittest

from standard_node_stop_access import authorize, NAMESPACE, SCHEDULER, SOURCE_FINALIZER, SOURCE_KEY, SOURCE_MARKER


def fixture():
    scope = "managed-pre-birth-node-stop-v1"
    node = {"name": "test-node", "uid": "original-node-uid"}
    pod = {"namespace": "test-neon", "name": "runner", "uid": "original-pod-uid"}
    name = "dsga-os-" + hashlib.sha256(pod["uid"].encode()).hexdigest()[:55]
    claim = {"namespace": NAMESPACE, "name": name, "uid": "original-source-uid"}
    body = json.dumps({"scope": scope, "binding": {"node_name": node["name"], "node_uid": node["uid"]},
                       "placement": {"namespace": pod["namespace"], "pod_name": pod["name"], "pod_uid": pod["uid"]}})
    ref = {"apiVersion": "neon-dsga-node-stop-access/v1", "scope": scope, "clusterUID": "original-cluster-uid",
           "node": node, "pod": pod, "claim": claim, "sha256": hashlib.sha256(body.encode()).hexdigest()}
    configmap = {"apiVersion": "v1", "kind": "ConfigMap", "immutable": True,
                 "metadata": {**claim, "resourceVersion": "42", "annotations": {SOURCE_MARKER: scope},
                              "finalizers": [SOURCE_FINALIZER], "ownerReferences": [
                                  {"apiVersion": "v1", "kind": "Node", **node, "controller": True,
                                   "blockOwnerDeletion": True}]}, "data": {SOURCE_KEY: body}}
    return ref, configmap


class Site:
    def __init__(self, cm):
        self.objects = {
            ("configmap", cm["metadata"]["name"], NAMESPACE): cm,
            ("deployment", SCHEDULER, NAMESPACE): {
                "metadata": {"uid": "deploy-uid"},
                "spec": {"template": {"spec": {"serviceAccountName": SCHEDULER}}},
            },
            ("serviceaccount", SCHEDULER, NAMESPACE): {"metadata": {"uid": "account-uid"}},
        }
        self.created = []
        self.cluster = "original-cluster-uid"
        self.replace_claim_after_role = False

    def kube(self, *args):
        assert args == ("get", "namespace", NAMESPACE)
        return {"metadata": {"uid": self.cluster}}

    def get(self, kind, name, ns):
        return copy.deepcopy(self.objects.get((kind, name, ns)))

    def command(self, *args, input, timeout):
        assert args == ("kubectl", "create", "-f", "-", "-o", "json")
        obj = json.loads(input)
        meta = obj["metadata"]
        key = (obj["kind"], meta["name"], meta["namespace"])
        if key in self.objects:
            raise RuntimeError("AlreadyExists")
        meta.update(uid="generated-" + obj["kind"], resourceVersion="77")
        self.objects[key] = obj
        self.created.append(obj["kind"])
        if self.replace_claim_after_role and obj["kind"] == "Role":
            self.objects["configmap", meta["name"], NAMESPACE]["metadata"]["uid"] = "replacement-source-uid"


class AuthorizeNodeStopTest(unittest.TestCase):
    def test_exact_scope_and_idempotent_replay(self):
        ref, cm = fixture()
        site = Site(cm)
        first = authorize(site, ref)
        self.assertEqual(authorize(site, ref), first)
        self.assertEqual(site.created, ["Role", "RoleBinding"])
        name = ref["claim"]["name"]
        role = site.get("Role", name, NAMESPACE)
        binding = site.get("RoleBinding", name, NAMESPACE)
        self.assertEqual(role["rules"], [{"apiGroups": [""], "resources": ["configmaps"],
                                         "resourceNames": [name], "verbs": ["get"]}])
        self.assertEqual(binding["subjects"], [{"kind": "ServiceAccount", "name": SCHEDULER, "namespace": NAMESPACE}])
        self.assertEqual(binding["roleRef"]["name"], name)
        self.assertEqual(binding["metadata"]["ownerReferences"], role["metadata"]["ownerReferences"])
        self.assertEqual(role["metadata"]["ownerReferences"][0]["uid"], ref["claim"]["uid"])
        self.assertIsNone(site.get("Role", name, "test-neon"))
        self.assertIsNone(site.get("RoleBinding", name, "test-neon"))
        for other in ("other-source", "arbitrary-configmap"):
            self.assertNotIn(other, role["rules"][0]["resourceNames"])

    def test_same_name_replacement_and_unrelated_source_get_no_grant(self):
        for case in ("wrong-uid", "wrong-namespace", "wrong-name", "wrong-digest", "wrong-node", "wrong-cluster",
                     "wrong-configmap-namespace", "wrong-scope", "unprotected"):
            with self.subTest(case=case):
                ref, cm = fixture()
                if case == "wrong-uid":
                    cm["metadata"]["uid"] = "replacement-source-uid"
                elif case == "wrong-namespace":
                    ref["claim"]["namespace"] = "test-neon"
                elif case == "wrong-name":
                    ref["claim"]["name"] = cm["metadata"]["name"] = "other-source"
                elif case == "wrong-digest":
                    ref["sha256"] = "f" * 64
                elif case == "wrong-node":
                    cm["metadata"]["ownerReferences"][0]["uid"] = "replacement-node-uid"
                elif case == "wrong-cluster":
                    ref["clusterUID"] = "replacement-cluster-uid"
                elif case == "wrong-configmap-namespace":
                    cm["metadata"]["namespace"] = "test-neon"
                elif case == "wrong-scope":
                    cm["metadata"]["annotations"][SOURCE_MARKER] = "ordinary-pod-node-stop-v1"
                else:
                    cm["metadata"]["finalizers"] = []
                site = Site(cm)
                with self.assertRaises(RuntimeError):
                    authorize(site, ref)
                self.assertEqual(site.created, [])

    def test_partial_role_is_resumed_and_a_different_binding_is_refused(self):
        ref, cm = fixture()
        site = Site(cm)
        expected = authorize(site, ref)
        name = ref["claim"]["name"]
        del site.objects["RoleBinding", name, NAMESPACE]
        self.assertEqual(authorize(site, ref), expected)
        self.assertEqual(site.created, ["Role", "RoleBinding", "RoleBinding"])
        site.objects["RoleBinding", name, NAMESPACE]["metadata"]["ownerReferences"][0]["uid"] = "different-source-uid"
        del site.objects["Role", name, NAMESPACE]
        with self.assertRaisesRegex(RuntimeError, "differs from the exact original claim"):
            authorize(site, ref)
        self.assertEqual(site.created, ["Role", "RoleBinding", "RoleBinding"])

    def test_source_replacement_between_role_and_binding_leaves_no_reader(self):
        ref, cm = fixture()
        site = Site(cm)
        site.replace_claim_after_role = True
        with self.assertRaisesRegex(RuntimeError, "UID"):
            authorize(site, ref)
        self.assertEqual(site.created, ["Role"])
        self.assertIsNone(site.get("RoleBinding", ref["claim"]["name"], NAMESPACE))


if __name__ == "__main__":
    unittest.main()
