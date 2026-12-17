import unittest

from standard_pod_protection import SCHEDULER, active_host_namespaces, check_pod_protection, pod_protection_namespaces


class NamespaceProtection(unittest.TestCase):
    def test_explicit_workload_namespaces_survive_site_wiring(self):
        self.assertEqual(pod_protection_namespaces(["private-workload", "kube-system"],
                                                   ("site-platform", "kube-system")),
                         ["kube-system", "private-workload", "site-platform"])

    def test_namespace_list_rejects_non_names_and_wildcards(self):
        for input_value in ("namespace", ["*"], [None], ["x/other"]):
            with self.subTest(input_value=input_value), self.assertRaisesRegex(ValueError, "explicit Kubernetes namespace"):
                pod_protection_namespaces(input_value)

    def test_namespace_discovered_after_the_original_host_snapshot(self):
        def pod(ns, node, phase, annotations=None):
            return {"metadata":{"namespace":ns,"annotations":annotations or {}},
                    "spec":{"nodeName":node},"status":{"phase":phase}}
        pods = [pod("work", "worker", "Running"), pod("new-site", "worker", "Pending"),
                pod("finished", "worker", "Succeeded"), pod("elsewhere", "other", "Running"),
                pod("kube-system", "worker", "Running", {"kubernetes.io/config.mirror":"abc"})]
        self.assertEqual(active_host_namespaces(pods, {"worker"}), {"work","new-site"})

    def test_effective_permissions_use_original_identity_and_namespace(self):
        queries = []
        def review(query):
            queries.append(query)
            return {"allowed": True}
        check_pod_protection(["tenant-a", "tenant-a", "tenant-b"], review)
        self.assertEqual(len(queries), 4)
        for query in queries:
            self.assertEqual(query["user"], SCHEDULER)
            self.assertEqual(set(query["groups"]), {"system:authenticated", "system:serviceaccounts",
                                                     "system:serviceaccounts:kube-system"})
        self.assertEqual([q["resourceAttributes"] for q in queries],
                         [{"group": "", "resource": "pods", "namespace": ns, "verb": verb}
                          for ns in ("tenant-a","tenant-b") for verb in ("get","patch")])

    def test_private_pods_require_patch_even_after_another_namespace_passes(self):
        def review(query):
            attr = query["resourceAttributes"]
            return {"allowed": (attr["namespace"], attr["verb"]) != ("neon-b5-private", "patch")}
        with self.assertRaisesRegex(RuntimeError, "patch core/pods in namespace neon-b5-private"):
            check_pod_protection(["kube-system", "neon-b5-private"], review)

    def test_unknown_or_partial_decision_stops_preflight(self):
        for reply in ({}, {"allowed": True, "evaluationError": "incomplete"}, {"allowed": False, "denied": True}):
            with self.subTest(reply=reply), self.assertRaisesRegex(RuntimeError, "get core/pods in namespace work"):
                check_pod_protection(["work"], lambda _: reply)


if __name__ == "__main__":
    unittest.main()
