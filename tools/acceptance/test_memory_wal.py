import base64
import copy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch


HELPER = Path(__file__).with_name("memory_wal.py")
SPEC = importlib.util.spec_from_file_location("memory_wal", HELPER)
memory_wal = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(memory_wal)

NS = "acceptance"
TENANT = "a" * 32
TIMELINE = "b" * 32
IDENTITY = {"project_id": "prj-1", "branch_id": "br-1", "endpoint_id": "ep-1"}
TARGETS = [f"keeper-{i}:5454" for i in (1, 2, 3)]


def meta(name, **fields):
    return {"name": name, "namespace": NS, "uid": name + "-uid", **fields}


class Fixture:
    def __init__(self):
        labels = {"neon-control/project-id": IDENTITY["project_id"], "neon-control/endpoint-id": IDENTITY["endpoint_id"]}
        self.vm = {
            "metadata": meta("writer", labels=labels),
            "spec": {"dsgaBootstrap": {"ready": True, "vmUID": "writer-uid",
                                       "configSecretUID": "writer-config-uid", "computeInstanceID": "compute-1"}},
        }
        self.sql = {**IDENTITY, "tenant_id": TENANT, "timeline_id": TIMELINE,
                    "safekeepers": "g#2:" + ",".join(TARGETS),
                    "fsync": "on", "synchronous_commit": "on",
                    "synchronous_standby_names": "walproposer", "in_recovery": False}
        config = {"spec": {**IDENTITY, "tenant_id": TENANT, "timeline_id": TIMELINE, "mode": "Primary",
                           "safekeeper_connstrings": TARGETS,
                           "dynamic_shared_buffers": {"vm_uid": "writer-uid", "compute_instance_id": "compute-1"}}}
        config_secret = {
            "metadata": meta("writer-config", ownerReferences=[
                {"name": "writer", "uid": "writer-uid", "kind": "VirtualMachine",
                 "controller": True, "apiVersion": "vm.neon.tech/v1"}]),
            "immutable": True,
            "data": {"config.json": base64.b64encode(json.dumps(config).encode()).decode()},
        }
        self.resources = {
            ("virtualmachine.vm.neon.tech", "writer"): self.vm,
            ("secret", "writer-config"): config_secret,
        }
        self.http = {}
        self.raw_paths = []
        members = [{"id": i, "host": f"keeper-{i}.{NS}.svc", "pg_port": 5454} for i in (1, 2, 3)]
        for i in (1, 2, 3):
            service, pod, pvc = f"keeper-{i}", f"keeper-{i}-pod", f"keeper-{i}-data"
            self.resources["service", service] = {
                "metadata": meta(service), "spec": {"clusterIP": f"10.96.0.{i}", "selector": {"app": service},
                    "ports": [{"name": "pg", "port": 5454, "targetPort": "pg"},
                              {"name": "http", "port": 7676, "targetPort": "http"}]},
            }
            self.resources["endpointslices.discovery.k8s.io", "kubernetes.io/service-name=" + service] = {
                "items": [{"metadata": meta(service + "-slice", labels={"kubernetes.io/service-name": service},
                                            ownerReferences=[{"kind": "Service", "uid": service + "-uid"}]),
                           "endpoints": [{"targetRef": {"kind": "Pod", "name": pod, "uid": pod + "-uid"},
                                          "conditions": {"ready": True}}]}],
            }
            self.resources["pod", pod] = {
                "metadata": meta(pod, labels={"app": service}),
                "spec": {"nodeName": f"node-{i}", "containers": [
                    {"name": "safekeeper", "args": ["exec safekeeper --listen-pg=0.0.0.0:5454 -D /data"],
                     "ports": [{"name": "pg", "containerPort": 5454}, {"name": "http", "containerPort": 7676}],
                     "volumeMounts": [{"name": "data", "mountPath": "/data"}]}],
                    "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": pvc}}]},
                "status": {"phase": "Running", "containerStatuses": [
                    {"name": "safekeeper", "ready": True, "containerID": f"containerd://{i}", "restartCount": 0}]},
            }
            self.resources["pvc", pvc] = {"metadata": meta(pvc), "spec": {"volumeName": f"pv-{i}"},
                                         "status": {"phase": "Bound"}}
            self.http[self.path(i, "status")] = {"id": i}
            self.http[self.path(i)] = {
                "tenant_id": TENANT, "timeline_id": TIMELINE,
                "mconf": {"generation": 2, "members": copy.deepcopy(members), "new_members": None},
                "acceptor_state": {"term": 7},
                "flush_lsn": "0/FFFFFF00", "commit_lsn": "0/FFFFFF00",
            }

    @staticmethod
    def path(i, suffix=f"tenant/{TENANT}/timeline/{TIMELINE}"):
        return f"/api/v1/namespaces/{NS}/pods/keeper-{i}-pod:7676/proxy/v1/{suffix}"

    def kube(self, *args, timeout):
        assert 0 < timeout <= 10 and args[:3] == ("-n", NS, "get")
        return copy.deepcopy(self.resources[args[3], args[-1]])

    def raw(self, path, *, timeout):
        assert 0 < timeout <= 10
        self.raw_paths.append(path)
        return copy.deepcopy(self.http[path])

    def binding(self):
        return memory_wal.bind_wal(self.kube, self.raw, NS, self.vm, self.sql, **IDENTITY)

    def advance(self, flush="1/2", commit="1/2"):
        for i in (1, 2, 3):
            self.http[self.path(i)].update(flush_lsn=flush, commit_lsn=commit)

    def use_static_membership(self):
        self.sql["safekeepers"] = ",".join(TARGETS)
        for i in (1, 2, 3):
            self.http[self.path(i)]["mconf"] = {"generation": 0, "members": [], "new_members": None}


class MemoryWalTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.elapsed = 0
        fake_time = SimpleNamespace(monotonic=lambda: self.elapsed, sleep=self.sleep)
        mock = patch.object(memory_wal, "time", fake_time)
        mock.start()
        self.addCleanup(mock.stop)

    def sleep(self, seconds):
        self.elapsed += seconds

    def test_separate_writer_and_storage_namespaces(self):
        f = self.fixture
        writer_ns = "compute-tenant"
        f.vm["metadata"]["namespace"] = writer_ns
        secret = f.resources["secret", "writer-config"]
        secret["metadata"]["namespace"] = writer_ns
        targets = [f"keeper-{i}.{NS}.svc:5454" for i in (1, 2, 3)]
        config = json.loads(base64.b64decode(secret["data"]["config.json"]))
        config["spec"]["safekeeper_connstrings"] = targets
        secret["data"]["config.json"] = base64.b64encode(json.dumps(config).encode()).decode()
        f.sql["safekeepers"] = "g#2:" + ",".join(targets)

        def kube(*args, timeout):
            kind = args[3]
            expected = writer_ns if kind in ("secret", "virtualmachine.vm.neon.tech") else NS
            self.assertEqual(args[1], expected)
            return copy.deepcopy(f.resources[kind, args[-1]])

        binding = memory_wal.bind_wal(kube, f.raw, NS, f.vm, f.sql, **IDENTITY)
        self.assertEqual(binding["writerNamespace"], writer_ns)
        f.advance()
        result = memory_wal.verify_wal(kube, f.raw, binding, "0/FFFFFFFE", "1/1")
        self.assertEqual(result["status"], "PASS")
        with self.assertRaisesRegex(memory_wal.WalProofError, "unqualified_cross_namespace"):
            memory_wal._target_strings(["keeper-1:5454"], NS, writer_ns)

    def test_inclusive_numeric_bound_across_wal_segment_words(self):
        binding = self.fixture.binding()
        self.fixture.advance()
        proof = memory_wal.verify_wal(self.fixture.kube, self.fixture.raw, binding, "0/FFFFFFFF", "1/2")
        self.assertEqual(proof["status"], "PASS")
        self.assertEqual(proof["membershipMode"], "generation_membership")
        self.assertEqual(proof["postCommitFlushLSN"], "1/2")
        self.assertEqual([sample["nodeID"] for sample in proof["observations"]], [1, 2, 3])
        self.assertEqual([sample["commitLSN"] for sample in proof["observations"]], ["1/2"] * 3)
        self.assertNotIn("config.json", json.dumps(proof))

    def test_colocated_storage_members_are_allowed_and_placement_is_recorded(self):
        for i in (1, 2, 3):
            self.fixture.resources["pod", f"keeper-{i}-pod"]["spec"]["nodeName"] = "same-kubernetes-node"
        binding = self.fixture.binding()
        self.assertEqual([keeper["nodeName"] for keeper in binding["keepers"]], ["same-kubernetes-node"] * 3)
        self.assertEqual(len({keeper["pvcUID"] for keeper in binding["keepers"]}), 3)

    def test_original_renderer_need_not_publish_a_generation_prefix(self):
        self.fixture.sql["safekeepers"] = ",".join(TARGETS)
        binding = self.fixture.binding()
        self.assertEqual([keeper["baseline"]["generation"] for keeper in binding["keepers"]], [2, 2, 2])

    def test_standard_chart_static_membership_still_proves_all_three_original_members(self):
        self.fixture.use_static_membership()
        binding = self.fixture.binding()
        self.fixture.advance()
        proof = memory_wal.verify_wal(self.fixture.kube, self.fixture.raw, binding, "0/FFFFFFFF", "1/2")
        self.assertEqual(proof["status"], "PASS")
        self.assertEqual(proof["membershipMode"], "static_walproposer")
        self.assertEqual([sample["nodeID"] for sample in proof["observations"]], [1, 2, 3])
        self.assertEqual([sample["generation"] for sample in proof["observations"]], [0, 0, 0])

    def test_rejects_mixed_static_and_generation_membership(self):
        third = self.fixture.http[self.fixture.path(3)]
        generation_membership = copy.deepcopy(third["mconf"])
        self.fixture.use_static_membership()
        binding = self.fixture.binding()
        third["mconf"] = generation_membership
        with self.assertRaisesRegex(memory_wal.WalProofError, "membership_or_term_differs"):
            self.fixture.binding()
        with self.assertRaisesRegex(memory_wal.WalProofError, "membership_or_term_changed"):
            memory_wal.verify_wal(self.fixture.kube, self.fixture.raw, binding, "0/FFFFFFFF", "1/2")

    def test_rejects_a_sql_generation_prefix_in_static_mode(self):
        self.fixture.use_static_membership()
        self.fixture.sql["safekeepers"] = "g#2:" + ",".join(TARGETS)
        with self.assertRaisesRegex(memory_wal.WalProofError, "static_walproposer_sql_generation_must_be_absent"):
            self.fixture.binding()

    def test_static_mode_rejects_duplicate_running_safekeeper_identity(self):
        self.fixture.use_static_membership()
        self.fixture.http[self.fixture.path(3, "status")]["id"] = 2
        with self.assertRaisesRegex(memory_wal.WalProofError, "safekeeper_membership_differs_from_original_writer"):
            self.fixture.binding()

    def test_lagging_commit_on_any_member_times_out(self):
        binding = self.fixture.binding()
        self.fixture.advance()
        self.fixture.http[self.fixture.path(3)]["commit_lsn"] = "0/FFFFFFFE"
        with self.assertRaisesRegex(memory_wal.WalProofError, "did_not_reach_commit_bound"):
            memory_wal.verify_wal(self.fixture.kube, self.fixture.raw, binding, "0/FFFFFFFF", "1/2", seconds=3)
        self.assertEqual(self.elapsed, 3)

    def test_waits_for_same_third_member_after_transient_read_failure(self):
        binding = self.fixture.binding()
        self.fixture.advance()
        third = self.fixture.path(3)
        attempts = 0

        def temporary_failure(path, *, timeout):
            nonlocal attempts
            if path == third:
                attempts += 1
                if attempts == 1:
                    raise OSError("read-only request interrupted")
            return self.fixture.raw(path, timeout=timeout)

        proof = memory_wal.verify_wal(self.fixture.kube, temporary_failure, binding, "0/FFFFFFFF", "1/2", seconds=5)
        self.assertEqual(proof["status"], "PASS")
        self.assertEqual(attempts, 2)
        self.assertEqual(self.elapsed, 2)

    def test_rejects_original_storage_identity_or_term_changes(self):
        binding = self.fixture.binding()
        self.fixture.advance()
        args = (self.fixture.kube, self.fixture.raw, binding, "0/FFFFFFFF", "1/2")
        self.fixture.http[self.fixture.path(3)]["acceptor_state"]["term"] = 8
        with self.assertRaisesRegex(memory_wal.WalProofError, "membership_or_term_changed"):
            memory_wal.verify_wal(*args)
        self.fixture.http[self.fixture.path(3)]["acceptor_state"]["term"] = 7
        pvc = self.fixture.resources["pvc", "keeper-3-data"]
        pvc["metadata"]["uid"] = "another-pvc"
        with self.assertRaisesRegex(memory_wal.WalProofError, "kubernetes_identity_changed"):
            memory_wal.verify_wal(*args)

    def test_rejects_foreign_writer_and_unfrozen_secret(self):
        self.fixture.sql["timeline_id"] = "c" * 32
        with self.assertRaisesRegex(memory_wal.WalProofError, "public_writer_sql_binding_changed"):
            self.fixture.binding()
        self.assertEqual(self.fixture.raw_paths, [])
        self.fixture.sql["timeline_id"] = TIMELINE
        self.fixture.resources["secret", "writer-config"]["immutable"] = False
        with self.assertRaisesRegex(memory_wal.WalProofError, "writer_config_secret_identity_changed"):
            self.fixture.binding()

    def test_rejects_joint_membership_and_wrong_running_process_id(self):
        status = self.fixture.http[self.fixture.path(2)]
        status["mconf"]["new_members"] = copy.deepcopy(status["mconf"]["members"])
        with self.assertRaisesRegex(memory_wal.WalProofError, "membership_not_original_three"):
            self.fixture.binding()
        status["mconf"]["new_members"] = None
        self.fixture.http[self.fixture.path(2, "status")]["id"] = 1
        with self.assertRaisesRegex(memory_wal.WalProofError, "member_does_not_match_original_pod"):
            self.fixture.binding()

    def test_rejects_safekeeper_with_disk_sync_disabled(self):
        keeper = self.fixture.resources["pod", "keeper-3-pod"]["spec"]["containers"][0]
        keeper["args"][0] += " --no-sync"
        with self.assertRaisesRegex(memory_wal.WalProofError, "safekeeper_disk_sync_disabled"):
            self.fixture.binding()

    def test_requires_a_bound_strictly_after_the_precommit_insert(self):
        binding = self.fixture.binding()
        with self.assertRaisesRegex(memory_wal.WalProofError, "invalid_original_commit_wal_bound"):
            memory_wal.verify_wal(self.fixture.kube, self.fixture.raw, binding, "1/2", "0/FFFFFFFF")


if __name__ == "__main__":
    unittest.main()
