"""Supply the dedicated branch-server cert-manager issuer for a new standard site."""
import base64
from hashlib import sha256
import json
import re


def configure(control, config, namespace, request):
    fields = {"controllerNamespace", "controllerDeployment", "controllerServiceAccount", "clusterResourceNamespace",
              "durationHours", "renewBeforeHours"}
    if (not isinstance(request, dict) or set(request) != fields or
            any(not isinstance(request[key], str) or len(request[key]) > 63 or
                not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?', request[key])
                for key in fields - {"durationHours", "renewBeforeHours"}) or
            namespace in (request["controllerNamespace"], request["clusterResourceNamespace"]) or
            any(type(request[key]) is not int for key in ("durationHours", "renewBeforeHours")) or
            not 1 <= request["renewBeforeHours"] < request["durationHours"] <= 8760 or request["durationHours"] < 24):
        raise ValueError("Explicit separate cert-manager controller, CA-key namespace and leaf duration required")
    stem = "neon-branch-" + sha256((config["name"] + "/" + namespace).encode()).hexdigest()[:14]
    control["branchRelayCertificates"] = {"issuerName": stem + "-server", "signingSecret": stem + "-signer",
        "trustConfigMap": stem + "-trust", "controllerNamespace": request["controllerNamespace"],
        "controllerServiceAccount": request["controllerServiceAccount"],
        "duration": str(request["durationHours"]) + "h", "renewBefore": str(request["renewBeforeHours"]) + "h"}
    config["branchServices"]["certificateAutomation"] = request.copy()


def platform(site):
    settings = site.config.get("branchServices", {}).get("certificateAutomation")
    if not settings:
        return
    controller_ns = settings["controllerNamespace"]
    key_ns = settings["clusterResourceNamespace"]
    deployment = site.get("Deployment", settings["controllerDeployment"], controller_ns)
    namespace = site.get("Namespace", key_ns)
    if not deployment or not namespace or namespace.get("metadata", {}).get("deletionTimestamp"):
        raise ValueError("Declared cert-manager controller or isolated signing namespace is unavailable")
    spec = deployment["spec"]["template"]["spec"]
    if spec.get("serviceAccountName") != settings["controllerServiceAccount"] or deployment["status"].get("availableReplicas", 0) < 1:
        raise ValueError("Declared cert-manager ServiceAccount or ready controller differs")
    key_namespace = []
    for container in spec["containers"]:
        argv = container.get("args", []) + container.get("command", [])
        for position, arg in enumerate(argv):
            if arg == "--cluster-resource-namespace" and position+1 < len(argv):
                value = argv[position+1]
            elif arg.startswith("--cluster-resource-namespace="):
                value = arg.split("=", 1)[1]
            else:
                continue
            if value == "$(POD_NAMESPACE)" and any(item.get("name") == "POD_NAMESPACE" and
                    item.get("valueFrom", {}).get("fieldRef", {}).get("fieldPath") == "metadata.namespace"
                    for item in container.get("env", [])):
                value = controller_ns
            key_namespace.append(value)
    if key_namespace != [key_ns]:
        raise ValueError("Declared isolated CA Secret namespace differs from the cert-manager controller")
    for name in ("clusterissuers.cert-manager.io", "certificaterequests.cert-manager.io"):
        if not site.get("crd", name):
            raise ValueError("Original cert-manager API unavailable for branch relay")
    discovery = json.loads(site.command("kubectl", "get", "--raw", "/apis/admissionregistration.k8s.io/v1"))
    if not {"validatingadmissionpolicies","validatingadmissionpolicybindings"} <= {item["name"] for item in discovery["resources"]}:
        raise ValueError("Missing Kubernetes admission policy capability for branch relay")
    return namespace["metadata"]["uid"]


def install(site, signing_key, signing_certificate, client_certificate):
    settings = site.config.get("branchServices", {}).get("certificateAutomation")
    if not settings:
        return
    key_namespace_uid = platform(site)
    control = site.values["control"]["branchRelayCertificates"]
    key_ns = settings["clusterResourceNamespace"]
    ns = site.ns["workload"]
    site.command("openssl", "x509", "-checkend", str(settings["durationHours"]*3600), "-noout", "-in", str(signing_certificate))
    server = signing_certificate.read_bytes()
    client = client_certificate.read_bytes()
    if client == server:
        raise ValueError("Managed relay requires separate site server and client roots")
    intent = {"name": control["issuerName"], "signingSecret": control["signingSecret"],
              "signingNamespace": key_ns, "signingNamespaceUID": key_namespace_uid,
              "trustConfigMap": control["trustConfigMap"], "trustNamespace": ns,
              "serverCASHA256": sha256(server).hexdigest(), "clientCASHA256": sha256(client).hexdigest()}
    previous = site.report.get("branchIssuer")
    if previous is not None and any(previous[key] != value for key,value in intent.items()):
        raise ValueError("Original branch relay issuer identity changed")
    current = site.get("Secret", control["signingSecret"], key_ns)
    public = site.get("ConfigMap", control["trustConfigMap"], ns)
    if (current or public) and previous is None:
        raise ValueError("Unrelated issuer resources occupy the fresh site names")
    if previous is None:
        site.report["branchIssuer"] = intent.copy()
        site.save()
    def owned(obj, component):
        meta = obj["metadata"]
        bound = site.report["branchIssuer"].get(component)
        if (not obj.get("immutable") or meta.get("deletionTimestamp") or
                meta.get("labels", {}).get("neon.tech/site-bootstrap") != site.config["name"] or
                (bound and meta["uid"] != bound)):
            raise ValueError("Original immutable branch issuer material changed")
        return meta["uid"]
    if current is None:
        if site.report["branchIssuer"].get("signingSecretUID"):
            raise ValueError("Original branch issuer Secret disappeared")
        current = site.secret(control["signingSecret"], {"tls.crt": server.decode(), "tls.key": signing_key.read_text()},
                              ns=key_ns, type="kubernetes.io/tls", immutable=True)
    if (current.get("type") != "kubernetes.io/tls" or
            base64.b64decode(current["data"]["tls.crt"], validate=True) != server or
            base64.b64decode(current["data"]["tls.key"], validate=True) != signing_key.read_bytes()):
        raise ValueError("Original branch issuer signing material differs")
    site.report["branchIssuer"]["signingSecretUID"] = owned(current, "signingSecretUID")
    site.save()
    bundle = {"server-ca.crt": server.decode(), "client-ca.crt": client.decode()}
    if public is None:
        if site.report["branchIssuer"].get("trustConfigMapUID"):
            raise ValueError("Original branch issuer public trust disappeared")
        public = site.create({"apiVersion": "v1", "kind": "ConfigMap", "immutable": True,
            "metadata": {"name": control["trustConfigMap"], "namespace": ns}, "data": bundle})
    if public["data"] != bundle:
        raise ValueError("Original immutable branch relay public trust differs")
    site.report["branchIssuer"]["trustConfigMapUID"] = owned(public, "trustConfigMapUID")
    site.save()


def verify_ready(site):
    intent = site.report["branchIssuer"]
    name = intent["name"]
    site.command("kubectl", "wait", "--for=condition=Ready", "clusterissuer/"+name, "--timeout=60s", timeout=75)
    issuer = site.get("ClusterIssuer", name)
    if issuer["spec"] != {"ca": {"secretName": intent["signingSecret"]}}:
        raise ValueError("Original relay issuer signing Secret ref changed")
    for suffix in ("", "-requests"):
        policy_name = name + suffix
        policy = site.get("ValidatingAdmissionPolicy", policy_name)
        binding = site.get("ValidatingAdmissionPolicyBinding", policy_name)
        if not policy or not binding:
            raise ValueError("Original branch relay issuer admission boundary unavailable")
        generation = policy["metadata"]["generation"]
        site.command("kubectl", "wait", "--for=jsonpath={.status.observedGeneration}="+str(generation),
                     "validatingadmissionpolicy/"+policy_name, "--timeout=40s", timeout=55)
        policy = site.get("ValidatingAdmissionPolicy", policy_name)
        if (policy.get("status", {}).get("observedGeneration") != generation or
                policy["spec"]["failurePolicy"] != "Fail" or
                policy.get("status", {}).get("typeChecking", {}).get("expressionWarnings") or
                binding["spec"].get("policyName") != policy_name or binding["spec"].get("validationActions") != ["Deny"]):
            raise ValueError("Original branch relay issuer admission boundary unavailable")
    site.report["branchIssuer"]["issuerUID"] = issuer["metadata"]["uid"]
    site.save()
