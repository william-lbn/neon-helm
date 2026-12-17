"""Check a workload namespace before placing Pods on a DSGA-managed Host."""
import argparse
import json
import re
import subprocess

SCHEDULER = "system:serviceaccount:kube-system:autoscale-scheduler"


def active_host_namespaces(pods, nodes):
    return {pod["metadata"]["namespace"] for pod in pods
            if pod["spec"].get("nodeName") in nodes
            and pod.get("status", {}).get("phase") not in ("Succeeded", "Failed")
            and "kubernetes.io/config.mirror" not in pod["metadata"].get("annotations", {})}


def review_access(spec):
    document = {"apiVersion": "authorization.k8s.io/v1", "kind": "SubjectAccessReview", "spec": spec}
    result = subprocess.run(
        ["kubectl", "--request-timeout=8s", "create", "-f", "-", "-o", "json"],
        input=json.dumps(document).encode(), capture_output=True, timeout=12,
    )
    if result.returncode:
        raise RuntimeError("Could not perform a SubjectAccessReview for " + SCHEDULER)
    return json.loads(result.stdout)["status"]


def pod_protection_namespaces(configured, required=()):
    # 站点显式声明的保护范围与必需命名空间取并集。每个命名空间由对应 Role 单独授权。
    if not isinstance(configured, (list, tuple, set)):
        raise ValueError("Expected explicit Kubernetes namespaces")
    names = [*configured, *required]
    for namespace in names:
        if not isinstance(namespace, str) or len(namespace) > 63 or not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", namespace):
            raise ValueError("Expected an explicit Kubernetes namespace")
    return sorted(set(names))


def check_pod_protection(namespaces, review=review_access):
    missing = []
    for namespace in pod_protection_namespaces(namespaces):
        for verb in ("get", "patch"):
            status = review({
                "user": SCHEDULER,
                "groups": ["system:authenticated", "system:serviceaccounts", "system:serviceaccounts:kube-system"],
                "resourceAttributes": {"group": "", "resource": "pods", "namespace": namespace, "verb": verb},
            })
            if status.get("allowed") is not True or status.get("denied") or status.get("evaluationError"):
                missing.append(f"{verb} core/pods in namespace {namespace}")
    if missing:
        raise RuntimeError(f"{SCHEDULER} requires " + ", ".join(missing) +
                           ". Verify the namespace in the Autoscaler release's dsga.scheduler.podProtectionNamespaces and its scoped RoleBinding.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", required=True, action="append", help="Target workload namespace (repeatable)")
    check_pod_protection(parser.parse_args().namespace)
