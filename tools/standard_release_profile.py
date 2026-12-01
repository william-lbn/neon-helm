"""Bind an audited C1 release into the relocatable standard package profile."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re


PLACEHOLDER = "registry.invalid/neon/"
PROXY_RECEIPT = "docs/standard/evidence/round4-fresh-install.json"
TOOLS = {"tools/package-standard-site.py", "tools/standard_release_profile.py"}
ROLES = {"maintenance", "sql_nodeport", "binder", "catalog", "api_worker", "web", "web_stage", "proxy"}
INTEGRATED_ROLES = {"maintenance", "sql_nodeport", "binder", "catalog", "proxy",
                    "control_build", "control_harbor", "api_manifest", "web_manifest"}
VM_FIELDS = {"runner_image": "runner", "kernel_image": "kernel"}
PHYSICAL_HASHES = ("kernel_artifact_sha256", "kernel_config_sha256", "kernel_notes_sha256")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def pinned(value, length=64):
    return isinstance(value, str) and re.fullmatch(rf"[a-f0-9]{{{length}}}", value) and int(value, 16) != 0


def require_document(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value, f"Repeated release descriptor key: {key}")
        value[key] = item
    return value


def document(path, expected=None):
    path = Path(path)
    require(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= 8 << 20,
            f"Expected a bounded release evidence file: {path.name}")
    raw = path.read_bytes()
    if expected is not None:
        require(pinned(expected) and sha256(raw).hexdigest() == expected, f"Release evidence digest differs: {path.name}")
    value = json.loads(raw, object_pairs_hook=require_document)
    require(isinstance(value, dict), f"Expected a release evidence object: {path.name}")
    return value, raw


def encode(value):
    return (json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()


def digest(value):
    return isinstance(value, str) and value.startswith("sha256:") and pinned(value[7:])


def published_reference(ref, registry, repository):
    prefix = f"{registry}/neon/{repository}@"
    require(isinstance(ref, str) and ref.startswith(prefix) and digest(ref[len(prefix):]),
            f"Expected a formal immutable {repository} image in the release registry")
    return f"{PLACEHOLDER}{repository}@{ref[len(prefix):]}"


def read_inputs(path):
    manifest, raw = document(path)
    roles = {"neon-standard-c1-package-input/v1": ROLES, "neon-standard-c1-package-input/v2": INTEGRATED_ROLES}
    require(isinstance(manifest.get("proofs"), dict) and set(manifest["proofs"]) == roles.get(manifest.get("apiVersion")),
            "Expected the exact C1 release evidence roles")
    parsed, originals, checksums = {}, {}, {}
    for role, entry in manifest["proofs"].items():
        require(isinstance(entry, dict) and set(entry) == {"path", "sha256"} and pinned(entry["sha256"]),
                f"Expected an explicitly pinned original {role} receipt")
        parsed[role], originals[role] = document(Path(path).parent / entry["path"], entry["sha256"])
        checksums[role] = entry["sha256"]
    return parsed, originals, checksums, sha256(raw).hexdigest()


def verify_sources(git, helm, control, chart, references, nodeport):
    require(references.get("access_from") == "Windows GitHub SSH" and references.get("errors") == [],
            "Expected the successful maintenance ref receipt from Windows GitHub SSH")
    commits = {}
    for role in ("helm", "control-plane"):
        refs = [row for row in references["repositories"] if row["component"] == role]
        require(len(refs) == 1 and pinned(refs[0]["github_head"], 40) and pinned(refs[0]["github_tree"], 40),
                f"Expected one verified maintenance ref for {role}")
        head = refs[0]["github_head"]
        repo = helm if role == "helm" else control
        require(git(repo, "rev-parse", f"{head}^{{tree}}").decode().strip() == refs[0]["github_tree"]
                and git(repo, "merge-base", head, "HEAD").decode().strip() == head,
                f"{role} package source does not descend from the verified maintenance branch")
        commits[role] = head
    modes = {row["mode"]: (row["sql_service"], row["api_and_worker_verify_full"]) for row in nodeport["rendered_modes"]}
    require(nodeport.get("status") == "PASS_118_SQL_UNIT_AND_STANDARD_PACKAGE_CHART_RENDER"
            and pinned(nodeport["helm_tree"], 40) and pinned(nodeport["control_chart_tree"], 40)
            and nodeport["unit_parent_passed"] > 0 and pinned(nodeport["reused_unit_log_sha256"])
            and modes == {"default": ("no external Service", True), "nodeport": ("NodePort", True)},
            "Expected original Linux NodePort/default render and verify-full evidence")
    drift = git(helm, "diff", "--name-only", "--no-ext-diff", nodeport["helm_tree"], "HEAD", "--").decode().splitlines()
    require(set(drift) <= TOOLS, "The committed package Helm tree differs from the audited NodePort tree beyond packaging tools")
    require(git(control, "rev-parse", "HEAD:charts/neon-control-plane").decode().strip() == nodeport["control_chart_tree"]
            and sha256((chart / "values.schema.json").read_bytes()).hexdigest() == nodeport["control_chart_schema_sha256"],
            "The packaged control-plane Chart differs from the Linux render witness")
    commits["controlPlaneCommit"] = git(control, "rev-parse", "HEAD").decode().strip()
    commits["auditedHelmTree"] = nodeport["helm_tree"]
    commits["auditedControlChartTree"] = nodeport["control_chart_tree"]
    return commits


def pg_entries(catalog):
    require(catalog.get("protocol_version") == 3 and len(catalog["releases"]) == 2, "Expected ordinary C1 RuntimeCatalog v3")
    entries = {row["creation"]["postgres_version"]: row for row in catalog["releases"]}
    require(set(entries) == {17, 18}, "C1 package requires one PG17 and one PG18 release")
    return entries


def policies(entry):
    templates = entry["creation"]["vm"]["generic_guest"]["policy_templates"]
    result = {row["asset"]: row["policy"] for row in templates["templates"]}
    require(len(result) == len(templates["templates"]), "Repeated C1 boot policy")
    return result


def bound_template(template, bound, bound_raw, binding):
    registry = binding.get("registry")
    require(isinstance(registry, str) and re.fullmatch(r"[a-z0-9.-]+(?::[0-9]{1,5})?", registry) and registry != "registry.invalid"
            and binding.get("kind") == "internal-c1-site-runtime-binding" and binding.get("schema_version") == 1
            and binding.get("catalog_sha256") == sha256(bound_raw).hexdigest() and set(binding["pg"]) == {"17", "18"},
            "The dual-version Catalog must be the exact bound C1 output")
    require(all(pinned(binding["input_sha256"].get(role)) for role in
                ("kernel", "kernel_formal", "qualifier", "qualifier_formal")),
            "C1 binding must include original staging and formal Kernel and Qualifier evidence")
    output = deepcopy(template)
    approved = pg_entries(bound)
    regions = {entry["region"] for entry in approved.values()}
    require(len(regions) == 1, "C1 catalog was not generated with one site region")
    region = next(iter(regions))
    require(isinstance(region, str) and re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", region),
            "Invalid original C1 binding region")

    def site_catalog(value):
        generated = deepcopy(value)
        for entry in generated["releases"]:
            entry["region"] = region
        return json.loads(encode(generated).replace(PLACEHOLDER.encode(), f"{registry}/neon/".encode()))

    require(binding["input_sha256"]["runtime_catalog"] == sha256(encode(site_catalog(template))).hexdigest(),
            "The binder did not start from the exact package template")
    qualifier = published_reference(binding["qualifier_image"], registry, "dsga-platform-qualifier")
    shared = set()
    for major, entry in pg_entries(output).items():
        proof = binding["pg"][str(major)]
        require(all(pinned(proof["evidence_sha256"].get(key)) for key in
                    ("guest_publication", "guest_formal_publication", "guest_loader", "guest_assembly", "compute_publication")),
                f"PG{major} lacks original formal Guest, loader or Compute binding evidence")
        creation = entry["creation"]
        creation["image"] = published_reference(proof["guest"], registry, f"vm-compute-node-v{major}")
        for field, role in VM_FIELDS.items():
            repository = "neonvm-runner" if role == "runner" else "vm-kernel-normal"
            creation["vm"][field] = published_reference(proof[role], registry, repository)
        creation["vm"]["generic_guest"]["supply"]["qualifier_image"] = qualifier
        original = policies(entry)
        actual = policies(approved[major])
        native = original["dsga-native-birth.json"]
        helper = proof["helper"]
        require(native["pg_major"] == major and native["array_helper_protocol_version"] == helper["protocol_version"] == 1
                and native["array_helper_path"] == helper["path"]
                and pinned(helper["sha256"]) and pinned(proof["native_sha256"]),
                f"PG{major} native build manifest or ordinary helper differs")
        native.update(build_manifest_sha256=proof["native_sha256"], array_helper_elf_sha256=helper["sha256"])
        physical = actual["dsga-physical-kernel.json"]
        kernel = original["dsga-physical-kernel.json"]
        require(physical["profile_id"] == kernel["profile_id"] and isinstance(physical["kernel_release"], str)
                and physical["kernel_release"] and all(pinned(physical[key]) for key in PHYSICAL_HASHES),
                f"PG{major} did not bind the audited physical kernel profile")
        identity = {key: physical[key] for key in ("kernel_release", *PHYSICAL_HASHES)}
        kernel.update(identity)
        shared.add((proof["runner"], proof["kernel"], proof["source"]["autoscaling"], proof["source"]["compute"],
                    *identity.values()))
    require(len(shared) == 1 and site_catalog(output) == bound,
            "The exact bound C1 catalog changes values outside the approved release assets and boot identities")
    return output


def separate_image_references(source, proofs, originals):
    on_site = proofs["api_worker"]
    api = on_site.get("publication", on_site)
    require(api.get("status") == "PUBLISHED_VERIFIED" and api["source_commit"] == source["controlPlaneCommit"]
            and api["native_exit"] == 0 and api["layers_verified"] > 0
            and digest(api["source_image_id"]) and api["reference"].endswith("@" + api["digest"]),
            "API/Worker publication does not bind the selected control-plane source, config and manifest")
    web, stage = proofs["web"], proofs["web_stage"]
    require(web.get("status") == "PUBLISHED_VERIFIED" and stage.get("status") == "PASS_118_B1_WEB_OCI_LOCAL_STAGING"
            and web["original_receipt_sha256"] == sha256(originals["web_stage"]).hexdigest()
            and web["staging_image"] == stage["image"] and web["image"].endswith("@" + web["digest"])
            and stage["image"].endswith("@" + web["digest"]) and web["blob_descriptors_verified"] > 0
            and all(web[key] == stage[key] for key in ("image_config", "source_tree", "parent_source"))
            and digest(web["image_config"]) and pinned(web["source_tree"], 40) and pinned(web["parent_source"], 40),
            "Web publication does not bind its original Linux staging artifact")
    return api["reference"], web["image"]


def integrated_image_references(git, control_repo, source, proofs, originals):
    build, harbor = proofs["control_build"], proofs["control_harbor"]
    head = source["controlPlaneCommit"]
    registry = proofs["binder"]["registry"]
    tree = git(control_repo, "rev-parse", "HEAD^{tree}").decode().strip()
    require(build.get("status") == "BUILT_VERIFIED" and harbor.get("status") == "PUBLISHED_VERIFIED"
            and build["commit"] == harbor["commit"] == head and build["tree"] == harbor["tree"] == tree
            and build["chart_tree"] == harbor["chart_tree"] == source["auditedControlChartTree"]
            and build["api_tree"] == git(control_repo, "rev-parse", "HEAD:api").decode().strip()
            and build["web_tree"] == git(control_repo, "rev-parse", "HEAD:web").decode().strip()
            and harbor["build_sha256"] == sha256(originals["control_build"]).hexdigest()
            and set(build["images"]) == set(harbor["images"]) == {"api", "web"},
            "Integrated image build, Harbor receipt and exact control-plane sources differ")
    render = proofs["sql_nodeport"]
    chart_source = render.get("control_commit")
    require(pinned(chart_source, 40) and git(control_repo, "merge-base", head, chart_source).decode().strip() == chart_source
            and git(control_repo, "rev-parse", chart_source + ":charts/neon-control-plane").decode().strip() == source["auditedControlChartTree"]
            and {r["mode"]: r.get("console_tls") for r in render["rendered_modes"]} == {"default": False, "nodeport": True},
            "Integrated chart lacks the verified default and direct TLS render")
    refs = {}
    for component in ("api", "web"):
        original = proofs[component + "_manifest"]
        image = harbor["images"][component]
        local = build["images"][component]
        manifest_digest = "sha256:" + sha256(originals[component + "_manifest"]).hexdigest()
        require(original.get("schemaVersion") == 2 and original.get("mediaType") in
                ("application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json")
                and isinstance(original.get("layers"), list) and original["layers"]
                and image["source_commit"] == head and image["staging_and_harbor_identical"] is True
                and image["digest"] == manifest_digest and image["config"] == original["config"]["digest"] == local["config_id"]
                and image["reference"] == f"{registry}/neon/dsga403-control-{component}@{manifest_digest}",
                f"Integrated {component} manifest or image configuration differs")
        descriptors = [original["config"], *original["layers"]]
        require(all(digest(d["digest"]) and type(d["size"]) is int and d["size"] > 0 for d in descriptors)
                and image["blobs_verified"] == len({d["digest"] for d in descriptors}),
                f"Integrated {component} Harbor readback is incomplete")
        refs[component] = image["reference"]
    return refs["api"], refs["web"]


def bind_images(git, helm, source, control_path, core_path, proofs, originals, control_repo=None):
    registry = proofs["binder"]["registry"]
    control, _ = document(control_path)
    core, core_raw = document(core_path)
    if "control_build" in proofs:
        api_ref, web_ref = integrated_image_references(git, control_repo, source, proofs, originals)
    else:
        api_ref, web_ref = separate_image_references(source, proofs, originals)
    proxy = core["global"]["componentImages"]["proxy"]
    require(proxy.startswith(PLACEHOLDER + "neon-proxy@") and digest(proxy.rsplit("@", 1)[1])
            and git(helm, "show", f"{source['auditedHelmTree']}:{PROXY_RECEIPT}") == originals["proxy"]
            and proofs["proxy"]["status"] == "installed"
            and f"{registry}/neon/{proxy.removeprefix(PLACEHOLDER)}" in proofs["proxy"]["harborVerified"],
            "The audited SQL Proxy manifest is absent from the original standard install Harbor evidence")
    require(control["worker"]["enabled"] is True and control["web"]["enabled"] is True
            and core["proxy"]["enabled"] is True and core["proxy"]["legacyApiEnabled"] is False,
            "The audited standard profile must render the shared API/Worker image, Web and native SQL Proxy")
    images = {"apiWorker": published_reference(api_ref, registry, "dsga403-control-api"),
              "web": published_reference(web_ref, registry, "dsga403-control-web"), "proxy": proxy}
    control["api"]["image"]["reference"] = images["apiWorker"]
    control["web"]["image"]["reference"] = images["web"]
    return encode(control), core_raw, images


def apply_c1_release(bundle, helm, control, git, input_manifest):
    proofs, originals, checksums, manifest_sha = read_inputs(input_manifest)
    profile = bundle / "profiles/standard-site"
    sources = verify_sources(git, helm, control, bundle / "control-plane-chart/neon-control-plane",
                             proofs["maintenance"], proofs["sql_nodeport"])
    site, _ = document(profile / "site.json")
    require(site["catalogTemplate"] == "runtime-catalog-template.json"
            and site["releases"]["control"]["values"] == "values/control.json"
            and site["releases"]["core"]["values"] == "values/core.json",
            "The package does not use the audited standard catalog and values paths")
    catalog_path = profile / site["catalogTemplate"]
    control_path = profile / site["releases"]["control"]["values"]
    core_path = profile / site["releases"]["core"]["values"]
    template, _ = document(catalog_path)
    catalog = bound_template(template, proofs["catalog"], originals["catalog"], proofs["binder"])
    control_values, core_values, images = bind_images(git, helm, sources, control_path, core_path, proofs, originals, control)
    writes = {catalog_path: encode(catalog), control_path: control_values}
    for path, raw in writes.items():
        path.write_bytes(raw)
    hashes = {path.relative_to(bundle).as_posix(): sha256(raw).hexdigest()
              for path, raw in {**writes, core_path: core_values}.items()}
    return {"manifestSHA256": manifest_sha, "evidenceSHA256": checksums, "source": sources,
            "workloadImages": images, "profileSHA256": hashes}
