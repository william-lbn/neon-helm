"""Bind the ordinary and explicit HugeTLB flavors to verified deployable images."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import json

from standard_release_profile import (PLACEHOLDER, digest, document, encode, integrated_image_references,
                                      pinned, published_reference, require)


ROLES = {"maintenance", "normalTemplate", "normalLock", "material", "materialBinding", "site", "siteBinding",
         "runtime", "controllers", "kernel", "guests", "agent", "agentBuild",
         "control_build", "control_harbor", "api_manifest", "web_manifest", "sql_nodeport"}
WIRING = {
    (): ("region",),
    ("creation",): ("namespace",),
    ("creation", "storage"): ("credential_namespace", "service_name", "service_uid", "credential_secret_name", "credential_secret_uid"),
    ("creation", "vm", "placement"): ("allowed_node_names",),
    ("creation", "vm", "generic_guest", "supply"): ("agent_namespace", "platform_namespace", "node_read_cluster_role", "host_leases"),
}
CLUSTER_IMAGES = {
    "neonvm": {"controller": "dsga403-controller", "runner": "neonvm-runner"},
    "autoscaler": {"agent": "autoscaler-agent", "scheduler": "dsga403-scheduler"},
}
RELAY_PROOFS = {"auth_manifest","gateway_manifest","control_sdk","postgrest","postgrest_manifest"}
AGENT_SUCCESSOR_PROOFS = {"agentSuccessor","agentSuccessorBuild"}


def inputs(path):
    manifest, raw = document(path)
    require(manifest.get("apiVersion") == "neon-standard-dual-flavor-release/v1"
            and set(manifest.get("proofs", {})) in (ROLES, ROLES | RELAY_PROOFS, ROLES | RELAY_PROOFS | AGENT_SUCCESSOR_PROOFS),
            "Incomplete dual-flavor evidence manifest")
    proofs, originals, sums = {}, {}, {}
    for role, item in manifest["proofs"].items():
        require(set(item) == {"path", "sha256"} and pinned(item["sha256"]), "Unpinned release evidence")
        proofs[role], originals[role] = document(Path(path).parent / item["path"], item["sha256"])
        sums[role] = item["sha256"]
    return proofs, originals, sums, sha256(raw).hexdigest()


def rows(catalog):
    require(catalog.get("protocol_version") == 3, "RuntimeCatalog v3 required")
    result = {}
    for row in catalog["releases"]:
        creation = row["creation"]
        key = creation["postgres_version"], creation["flavor_id"]
        require(key not in result and key[0] in (17, 18) and key[1] in ("standard", "guest-hugetlb")
                and row["default_flavor"] is (key[1] == "standard"), "Unexpected or duplicate flavor")
        result[key] = row
    return result


def bind_wiring(row, observed):
    out = deepcopy(row)
    for path, fields in WIRING.items():
        dst, src = out, observed
        for name in path:
            dst, src = dst[name], src[name]
        for field in fields:
            dst[field] = deepcopy(src[field])
    return out


def catalog_templates(proofs, sums, registry):
    generic, material, site = (proofs[k] for k in ("normalTemplate", "material", "site"))
    old, selected, held = map(rows, (generic, material, site))
    ordinary = {(major, "standard") for major in (17, 18)}
    require(set(old) == ordinary and set(held) == set(selected) == ordinary | {(17, "guest-hugetlb"), (18, "guest-hugetlb")},
            "Both ordinary and explicitly requested flavors are required")
    normal_hashes = proofs["normalLock"]["c1Release"]["profileSHA256"]
    require(normal_hashes["profiles/standard-site/runtime-catalog-template.json"] == sums["normalTemplate"],
            "Ordinary template differs from the original package")
    output = deepcopy(generic)
    prefix = registry + "/neon/"
    def relocate(row, src, dst, region):
        encoded = encode(row).decode()
        converted = json.loads(encoded.replace(src, dst))
        converted["region"] = region
        return converted
    for major in (17, 18):
        key = major, "standard"
        require(relocate(old[key], PLACEHOLDER, prefix, selected[key]["region"]) == selected[key],
                "Ordinary material differs beyond the registry or region")
        huge_key = major, "guest-hugetlb"
        b3 = selected[huge_key]
        require(bind_wiring(b3, held[key]) == held[huge_key] and bind_wiring(selected[key], held[key]) == held[key],
                "Original site identity or flavor changed outside the discovered wiring")
        output["releases"].append(relocate(b3, prefix, PLACEHOLDER, old[key]["region"]))
    for role, binding_role, kind in (("material", "materialBinding", "artifact-bound-site-template"), ("site", "siteBinding", "228-frozen-wiring")):
        proof = proofs[binding_role]
        require(proof["catalog_sha256"] == sums[role] and proof["c1_entries_unchanged"] is True
                and proof["original_catalog_kind"] == kind and proof["flavor_id"] == "guest-hugetlb"
                and proof["guest_harbor_receipt_sha256"] == sums["guests"] and proof["runtime_harbor_receipt_sha256"] == sums["runtime"],
                "The catalog is detached from the original Harbor receipts")
    require(prefix not in encode(output).decode(), "Site registry leaked into reusable catalog")
    return output


def image_contract(proofs, sums, catalog, registry):
    runtime, controllers, kernel, guests = (proofs[k] for k in ("runtime", "controllers", "kernel", "guests"))
    require(set(runtime) == {"autoscaler-agent", "neonvm-daemon", "neonvm-runner", "dsga-platform-qualifier"}
            and set(controllers) == {"dsga403-controller", "dsga403-scheduler"}, "B3 production executables missing")
    sdk = proofs["materialBinding"]["as_commit"]
    artifacts = {}
    for name, receipt in {**runtime, **controllers}.items():
        require(receipt["source_commit"] == sdk and receipt["status"] == "PUBLISHED_VERIFIED"
                and digest(receipt["config"]) and receipt["verified_descriptors"] > 1,
                "Runtime image differs from the tested B3 source")
        artifacts[name] = {"reference": published_reference(receipt["image"], registry, name), "sourceCommit": sdk,
                           "config": receipt["config"], "baseManifest": receipt["base_manifest"]}
    agent = proofs["agent"]["autoscaler-agent"]
    build = proofs["agentBuild"]
    require(agent["status"] == "PUBLISHED_VERIFIED" and agent["verified_descriptors"] > 1 and digest(agent["config"])
            and agent["source_receipt_sha256"] == sums["agentBuild"] and agent["source_commit"] == build["source_commit"]
            and build["source_parent"] == sdk and agent["base_manifest"] == runtime["autoscaler-agent"]["image"].split("@")[1]
            and agent["elf"]["usr/bin/autoscaler-agent"] == build["elf"]["autoscaler-agent"]["sha256"],
            "Owner credential rotation build or original B3 carrier differs")
    artifacts["autoscaler-agent"] = {"reference": published_reference(agent["image"], registry, "autoscaler-agent"),
                                     "sourceCommit": agent["source_commit"], "config": agent["config"], "baseManifest": agent["base_manifest"]}
    if "agentSuccessor" in proofs:
        later=proofs["agentSuccessor"]["autoscaler-agent"]
        built=proofs["agentSuccessorBuild"]
        require(later["status"]=="PUBLISHED_VERIFIED" and later["verified_descriptors"]>1 and digest(later["config"])
                and later["base_manifest"]==agent["image"].split("@")[1] and built["source_parent"]==agent["source_commit"]
                and built["runtime_base"]==agent["source_commit"] and built["prior_agent_manifest"]==agent["image"]
                and built["prior_release_receipt_sha256"]==sums["agent"] and built["status"]=="PASS_RETAINED_ROOT_INITIAL_READ_118"
                and all(isinstance(built[k],str) and len(built[k])==64 for k in (
                    "unit_receipt_sha256","retained_root_fixture_sha256","source_bundle_sha256"))
                and later["source_receipt_sha256"]==sums["agentSuccessorBuild"] and later["source_commit"]==built["source_commit"]
                and later["elf"]["usr/bin/autoscaler-agent"]==built["elf"]["autoscaler-agent"]["sha256"],
                "Agent successor does not preserve the original credential-rotation source and published carrier")
        artifacts["autoscaler-agent"]={"reference":published_reference(later["image"],registry,"autoscaler-agent"),
            "sourceCommit":later["source_commit"],"sourceParent":agent["source_commit"],"originalRotationReference":artifacts["autoscaler-agent"]["reference"],
            "elfSHA256":later["elf"]["usr/bin/autoscaler-agent"],"config":later["config"],"baseManifest":later["base_manifest"]}
    require(kernel["status"] == "PASS_B3_KERNEL_OCI_HARBOR_BYTES" and guests["kernel"] == kernel["image"]
            and guests["builder"]["daemon_image"] == runtime["neonvm-daemon"]["image"], "Guest Builder or kernel differs")
    artifacts["vm-kernel-normal"] = {"reference": published_reference(kernel["image"], registry, "vm-kernel-normal"),
                                     "config": kernel["config"], "vmlinuzSHA256": kernel["files_sha256"]["vmlinuz"]}
    selected = rows(catalog)
    for guest in guests["guests"]:
        major = guest["postgres_major"]
        repo = f"vm-compute-node-v{major}"
        c = selected[major, "guest-hugetlb"]["creation"]
        require(guest["status"] == "PUBLISHED_VERIFIED" and c["image"] == published_reference(guest["image"], registry, repo)
                and c["vm"]["runner_image"] == artifacts["neonvm-runner"]["reference"]
                and c["vm"]["kernel_image"] == artifacts["vm-kernel-normal"]["reference"]
                and c["vm"]["generic_guest"]["supply"]["qualifier_image"] == artifacts["dsga-platform-qualifier"]["reference"]
                and guest["harbor_files_sha256"] == {"disk.qcow2": guest["disk_sha256"], **kernel["files_sha256"]},
                "Guest disk, kernel receipts or birth consumers differ")
        artifacts[repo] = {"reference": c["image"], "config": guest["config"], "diskSHA256": guest["disk_sha256"],
                           "computeCommit": guest["compute_source"], "postgresCommit": guest["postgres_source"],
                           "packagingCommit": guest["packaging_source"]}
    require({"vm-compute-node-v17", "vm-compute-node-v18"} <= artifacts.keys(), "Both disk receipts required")
    return artifacts


def apply_dual_release(bundle, helm, control, git, input_manifest):
    proofs, originals, sums, manifest_sha = inputs(input_manifest)
    refs = proofs["maintenance"]
    require(refs["access_from"] == "Windows GitHub SSH" and not refs["errors"], "Original SSH source receipt required")
    for name, repo in (("helm", helm), ("control-plane", control)):
        row, = [r for r in refs["repositories"] if r["component"] == name]
        require(git(repo, "merge-base", row["github_head"], "HEAD").decode().strip() == row["github_head"]
                and git(repo, "rev-parse", row["github_head"]+"^{tree}").decode().strip() == row["github_tree"],
                "Production source does not retain the maintenance branch")
    registry = proofs["guests"]["kernel"].split("/", 1)[0]
    profile = bundle / "profiles/standard-site"
    catalog = catalog_templates(proofs, sums, registry)
    assets = image_contract(proofs, sums, catalog, registry)
    render = proofs["sql_nodeport"]
    require(render["status"] == "PASS_118_SQL_UNIT_AND_STANDARD_PACKAGE_CHART_RENDER"
            and not git(helm, "diff", "--name-only", render["helm_tree"], "HEAD", "--", "charts")
            and render["control_chart_tree"] == git(control, "rev-parse", "HEAD:charts/neon-control-plane").decode().strip()
            and render["control_chart_schema_sha256"] == sha256((bundle/"control-plane-chart/neon-control-plane/values.schema.json").read_bytes()).hexdigest(),
            "Exact packaged Charts differ from the audited render")
    source = {"controlPlaneCommit": git(control, "rev-parse", "HEAD").decode().strip(), "auditedControlChartTree": render["control_chart_tree"]}
    if "control_sdk" in proofs:
        from standard_control_relay_release import relay_images
        require(git(helm,"rev-parse","HEAD:charts/neon-control-plane").decode().strip()==source["auditedControlChartTree"]
                and render["control_commit"]==source["controlPlaneCommit"]
                and {r["mode"]:r.get("console_tls") for r in render["rendered_modes"]}=={"default":False,"nodeport":True},
                "Control Chart mirror or audited original render differs")
        public_cp,source["controlPlaneSDK"]=relay_images(git,control,source,proofs,originals,registry)
    else:
        dep = proofs["control_build"]["qualified_dependency"]
        require(dep["git_commit"] == proofs["materialBinding"]["as_commit"] and dep["version"].endswith("-"+dep["git_commit"][:12])
                and dep["sum"].startswith("h1:") and not any(dep["program_links_grant_client"].values()),
                "Actual control-plane module differs from the qualified Guest SDK")
        source["controlPlaneSDK"] = {k: dep[k] for k in ("module", "version", "sum", "git_commit")}
        api, web = integrated_image_references(git, control, source, {**proofs, "binder": {"registry": registry}}, originals)
        public_cp = {"apiWorker": published_reference(api, registry, "dsga403-control-api"), "web": published_reference(web, registry, "dsga403-control-web")}
    changes = {"runtime-catalog-template.json": catalog}
    for chart, fields in CLUSTER_IMAGES.items():
        name = f"values/{chart}.json"
        values, _ = document(profile/name)
        for field, role in fields.items():
            require(field in values["images"], "Unknown Chart workload image key")
            values["images"][field] = assets[role]["reference"]
        changes[name] = values
    control_values, _ = document(profile/"values/control.json")
    control_values["api"]["image"]["reference"] = public_cp["apiWorker"]
    control_values["web"]["image"]["reference"] = public_cp["web"]
    if "managedAuth" in public_cp:
        control_values["managedAuth"]["runtimeImage"] = public_cp["managedAuth"]
        control_values["dataAPI"]["gatewayImage"] = public_cp["dataGateway"]
        control_values["dataAPI"]["postgrestImage"] = public_cp["postgrest"]
    changes["values/control.json"] = control_values
    provenance, _ = document(profile/"image-provenance.json")
    provenance["images"].update(assets)
    provenance["images"]["autoscale-scheduler"] = deepcopy(assets["dsga403-scheduler"])
    changes["image-provenance.json"] = provenance
    hashes = {}
    for name, value in changes.items():
        raw = encode(value)
        (profile/name).write_bytes(raw)
        hashes["profiles/standard-site/"+name] = sha256(raw).hexdigest()
    return {"manifestSHA256": manifest_sha, "evidenceSHA256": sums, "source": source, "workloadImages": public_cp,
            "assets": assets, "profileSHA256": hashes, "ordinaryTemplateSHA256": sums["normalTemplate"],
            "siteCatalogSHA256": sums["site"], "originalOwnerAgentCommit": proofs["agent"]["autoscaler-agent"]["source_commit"],
            **({"currentOwnerAgentCommit":assets["autoscaler-agent"]["sourceCommit"]} if "agentSuccessor" in proofs else {})}
