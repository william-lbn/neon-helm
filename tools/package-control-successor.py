#!/usr/bin/env python3
"""Assemble an integrated control release from retained Guest materials and component-specific OCI receipts."""
import argparse
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import tarfile

from standard_neonvm_crd import supply
from standard_release_profile import document, encode, published_reference, require

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("package_base", HERE / "package-object-storage-successor.py")
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
CONTROL_VALUES = "profiles/standard-site/values/control.json"
SOURCE = "docs/standard/releases/qualified-control.json"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def git(root, *args):
    return base.text(root, *args)


def require_tree(root, ref, subtree, expected):
    require(git(root, "rev-parse", ref + ":" + subtree) == expected, f"{subtree} differs from the accepted component tree")


class Evidence:
    def __init__(self, directory):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=False)
        self.sums = {}

    def read(self, name, file, expected=None):
        value, raw = document(file, expected)
        dest = self.directory / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
        self.sums[name] = sha(raw)
        return value


def image(evidence, key, directory, record, built, source):
    row = record
    manifest = evidence.read(f"{key}/manifest.json", directory / f"harbor/{key}-manifest.json")
    address = "sha256:" + evidence.sums[f"{key}/manifest.json"]
    require(row["source_commit"] == source and row["staging_and_harbor_identical"]
            and row["digest"] == address and row["reference"].endswith("@" + address)
            and row["config"] == manifest["config"]["digest"] == built["config_id"]
            and row["blobs_verified"] == len({item["digest"] for item in (manifest["config"], *manifest["layers"])}),
            f"{key} source, OCI manifest, config or descriptor count differs")
    return published_reference(row["reference"], row["reference"].split("/", 1)[0], "dsga403-control-" + key)


def compute_sdk(evidence, args, lock, sources, api):
    ck = evidence.read("sdk/components.json", args.sdk / "result.json")
    module = evidence.read("sdk/module.json", args.sdk / "sdk-module.json", ck["sdk"]["metadataSHA256"])
    sdk, source = ck["sdk"], ck["autoscaling"]
    require(source["commit"] == sources["sdk"] == api["sdkSource"] and module["Version"] == sdk["version"] == api["sdk"]
            and module["Sum"] == sdk["sum"] and module["GoModSum"] == sdk["goModSum"]
            and api["moduleReceiptSHA256"] == ck["sdk"]["metadataSHA256"] and ck["control"]["commit"] == api["commit"]
            and git(args.sdk / "autoscaling", "rev-parse", source["commit"] + "^{tree}") == source["tree"],
            "API dependency does not match the verified SDK source")
    name = "github.com/neondatabase/autoscaling"
    replacement = module["Path"]
    require(replacement == "github.com/william-lbn/autoscaling"
            and sha(Path(module["Zip"]).read_bytes()) == sdk["zipSHA256"], "verified replacement module archive differs")
    gofile = args.control / "api/go.mod"
    sums = (args.control / "api/go.sum").read_bytes()
    require(sha(sums) == api["goSumSHA256"] and sha(gofile.read_bytes()) == api["goModSHA256"]
            and f"replace {name} => {replacement} {sdk['version']}" in gofile.read_text().splitlines()
            and f"{replacement} {sdk['version']} {sdk['sum']}" in sums.decode().splitlines()
            and f"{replacement} {sdk['version']}/go.mod {sdk['goModSum']}" in sums.decode().splitlines(),
            "integrated go.mod/go.sum differs from the published API")
    lock["controlPlaneSDKCommit"] = source["commit"]
    return {"module": name, "replacementModule": replacement, "version": sdk["version"], "sum": sdk["sum"], "goModSum": sdk["goModSum"],
            "git_commit": source["commit"], "tree": source["tree"], "zipSHA256": sdk["zipSHA256"]}


def pilot(evidence, args, sources, integrated, api_digest):
    from standard_compute_ordinary import verify_pilot_source

    build = evidence.read("pilot/build.json", args.pilot / "pilot-control-build.json")
    harbor = evidence.read("pilot/harbor.json", args.pilot / "harbor/result.json")
    manifest = evidence.read("pilot/manifest.json", args.pilot / "harbor/manifest.json")
    config = evidence.read("pilot/config.json", args.pilot / "harbor/config.json")
    path = "/opt/neon-control/control-compute-pilot"
    repo = args.pilot / "control"
    # Read the actual first parent. An integrated build must not record itself
    # as its own parent to satisfy the historical separate-command layout.
    parent = git(repo, "rev-parse", "HEAD^")
    verify_pilot_source(integrated, git(args.control, "rev-parse", integrated + "^{tree}"),
                        build["source_commit"], build["source_tree"], parent)
    require(harbor["source_commit"] == build["source_commit"] == sources["pilot"] == git(repo, "rev-parse", "HEAD")
            and harbor["source_parent"] == build["source_parent"] == parent
            and not git(repo, "status", "--porcelain", "--untracked-files=all")
            and harbor["source_tree"] == build["source_tree"] == git(repo, "rev-parse", "HEAD^{tree}")
            and build["status"] == "PASS_118_SINGLE_OWNER_COMPUTE_PILOT" and build["unit_pass"] and not build["public_startup_changed"]
            and harbor["build_receipt_sha256"] == evidence.sums["pilot/build.json"] and harbor["status"] == "PUBLISHED_VERIFIED"
            and harbor["base_manifest"] == api_digest and harbor["elf"] == {path: build["elf_sha256"]}
            and sha((args.pilot / "control-compute-pilot").read_bytes()) == build["elf_sha256"]
            and harbor["entrypoint"] == config["config"]["Entrypoint"] == [path] and harbor["cmd"] == config["config"]["Cmd"] == []
            and manifest["config"]["digest"] == harbor["config"] == "sha256:" + evidence.sums["pilot/config.json"]
            and harbor["image"].endswith("@sha256:" + evidence.sums["pilot/manifest.json"])
            and harbor["verified_descriptors"] == len({i["digest"] for i in (manifest["config"], *manifest["layers"])}),
            "dedicated pilot source, API parent, ELF, config, or OCI content differs")
    return {"source": harbor["source_commit"], "sourceTree": harbor["source_tree"], "sourceParent": parent,
            "image": published_reference(harbor["image"], harbor["image"].split("/",1)[0], "dsga403-control-compute-pilot"),
            "harborReceipt": evidence.directory.relative_to(args.root).as_posix() + "/pilot/harbor.json",
            "harborReceiptSHA256": evidence.sums["pilot/harbor.json"]}


def pack(args):
    require(sha(args.base.read_bytes()) == args.base_sha256, "original archive digest differs")
    args.out.mkdir(parents=True, exist_ok=False)
    root = args.root = base.unpack(args.base, args.out)
    lockfile = root / "standard-source-lock.json"
    lock, original = document(lockfile)
    helm = HERE.parent
    previous, latest = lock["helmCommit"], git(helm, "rev-parse", "HEAD")
    require(git(helm, "merge-base", previous, latest) == previous and not git(helm, "diff", "HEAD", "--name-only"),
            "uncommitted or unrelated Helm release source")
    release = lock["dualFlavorRelease"]
    guest = lock["guestRelease"]
    require(guest["templateSHA256"] == release["profileSHA256"]["profiles/standard-site/runtime-catalog-template.json"]
            and guest["siteCatalogSHA256"] == release["siteCatalogSHA256"], "retained four Guest catalog source differs")
    base.export_changes(helm, previous, root, managed_profiles=(CONTROL_VALUES,))
    sources, raw_source = document(root / SOURCE)
    require(sources["parentArchiveSHA256"] == args.base_sha256 and sources["parentHelm"] == previous,
            "release recipe and archive predecessor differ")
    evidence = Evidence(root / "docs/standard/evidence" / ("control-" + sources["control"][:12]))
    joined = evidence.read("control/integration.json", args.control.parent / "result.json")
    api = evidence.read("api/build.json", args.api / "build/result.json")
    a_harbor = evidence.read("api/harbor.json", args.api / "harbor/result.json")
    web = evidence.read("web/build.json", args.web / "web-image/build/result.json")
    w_harbor = evidence.read("web/harbor.json", args.web / "web-image/harbor/result.json")
    w_tests = evidence.read("web/tests.json", args.web / "result.json")
    integrated = git(args.control, "rev-parse", "HEAD")
    tree = git(args.control, "rev-parse", "HEAD^{tree}")
    require(integrated == joined["source"] == sources["control"] and joined["componentTreesMatchTestedSources"]
            and git(args.control, "merge-base", lock["controlPlaneCommit"], integrated) == lock["controlPlaneCommit"]
            and not git(args.control,"diff","HEAD","--name-only"), "integrated control source differs")
    require(api["status"] == "BUILT_VERIFIED" and a_harbor["status"] == w_harbor["status"] == "PUBLISHED_VERIFIED"
            and api["commit"] == a_harbor["source"] == sources["api"] == joined["apiSource"]
            and a_harbor["buildSHA256"] == evidence.sums["api/build.json"] and api["tree"] == a_harbor["tree"]
            and api["ELF"] == a_harbor["ELF"]
            and web["commit"] == w_tests["source"] == w_harbor["source"] == joined["webSource"] == sources["web"]
            and w_tests["tests"] == w_harbor["tests"] > 0 and w_tests["status"] == "PASS"
            and web["webTree"] == w_tests["webTree"] == w_harbor["webTree"] == joined["webTree"],
            "API or Console build/Harbor qualification differs")
    require_tree(args.control, integrated, "api", api["apiTree"])
    require_tree(args.control, integrated, "web", web["webTree"])
    require_tree(args.control, integrated, "contracts", joined["openApiTree"])
    require_tree(helm, latest, "charts/neon-control-plane", api["chartTree"])
    require_tree(args.control, integrated, "charts/neon-control-plane", api["chartTree"])
    require_tree(args.web / "control", sources["web"], "web", web["webTree"])
    require_tree(args.sdk / "control", sources["api"], "api", api["apiTree"])
    base.chart(args.control, "charts/neon-control-plane", root/"control-plane-chart/neon-control-plane")
    api_pin = image(evidence,"api",args.api,a_harbor["images"]["api"],api["images"]["api"],sources["api"])
    web_pin = image(evidence,"web",args.web/"web-image",w_harbor["web"],web["web"],sources["web"])
    supplied_values, _ = document(helm / CONTROL_VALUES)
    values, _ = document(root / CONTROL_VALUES, release["profileSHA256"][CONTROL_VALUES])
    for role, field, expected in (("api","apiWorker",api_pin),("web","web",web_pin)):
        require(values[role]["image"]["reference"] == release["workloadImages"][field]
                and supplied_values[role]["image"]["reference"] == expected, "source profile or original image differs")
        values[role]["image"]["reference"] = release["workloadImages"][field] = expected
    (root / CONTROL_VALUES).write_bytes(encode(values))
    release["profileSHA256"][CONTROL_VALUES] = sha((root / CONTROL_VALUES).read_bytes())
    sdk = compute_sdk(evidence,args,lock,sources,api)
    command = pilot(evidence,args,sources,integrated,a_harbor["images"]["api"]["digest"])
    require(sources["workloadImages"] == {"apiWorker": api_pin, "web": web_pin, "pilot": command["image"]},
            "published workload image differs from the maintenance release recipe")
    source = release["source"]
    source.update(controlPlaneCommit=integrated,controlPlaneTree=tree,auditedControlChartTree=api["chartTree"],
                  controlPlaneSDK=sdk,workloadCommits={"apiWorker":sources["api"],"web":sources["web"]})
    crds = supply(root)[2]
    descriptor = {"apiVersion":"neon-qualified-control-release/v1","parentArchiveSHA256":args.base_sha256,
                  "parentSourceLockSHA256":sha(original),"parentReleaseManifestSHA256":release["manifestSHA256"],
                  "sourceRecipeSHA256":sha(raw_source),"control": dict(source),"helmCommit":latest,"workloadImages":dict(release["workloadImages"]),
                  "retainedGuestCommit":guest["computeCommit"],"retainedGuestRows":sorted(guest["rows"]),
                  "neonvmCRDs":crds,"qualifiedComputePilot":command,"evidenceSHA256":evidence.sums}
    desc_raw = encode(descriptor)
    (evidence.directory / "release.json").write_bytes(desc_raw)
    release["manifestSHA256"] = sha(desc_raw)
    prefix = evidence.directory.relative_to(root).as_posix()
    release["evidenceSHA256"].update({prefix+"/"+k:v for k,v in evidence.sums.items()})
    lock.update(helmCommit=latest,controlPlaneCommit=integrated,controlRelease=descriptor,qualifiedComputePilot=command,neonvmCRDs=crds)
    lockfile.write_bytes(encode(lock))
    inventory = root/"SHA256SUMS"
    files = sorted(p for p in root.rglob("*") if p.is_file() and p!=inventory)
    inventory.write_text("".join(sha(p.read_bytes())+"  "+p.relative_to(root).as_posix()+"\n" for p in files))
    base.verified_files(root)
    def normalize(info):
        info.uid=info.gid=info.mtime=0
        info.uname=info.gname=""
        return info
    archive=args.out/"neon-standard.tgz"
    with archive.open("xb") as f,gzip.GzipFile(filename="",mode="wb",fileobj=f,mtime=0) as gz,tarfile.open(fileobj=gz,mode="w") as tf:
        tf.add(root,arcname="neon-standard",filter=normalize)
    rebuilt=base.unpack(archive,args.out/"verify")
    require((rebuilt/"standard-source-lock.json").read_bytes()==lockfile.read_bytes(),"reopened source lock differs")
    result={"status":"VERIFIED_QUALIFIED_CONTROL_PACKAGE","sha256":sha(archive.read_bytes()),"base":args.base_sha256,
            "archive":str(archive),"members":len(files)+1,"sourceLockSHA256":sha(lockfile.read_bytes()),"inventorySHA256":sha(inventory.read_bytes()),
            "helm":latest,"control":integrated,"sourceTree":tree,"api":api_pin,"web":web_pin,"pilot":command["image"],"sdk":sdk["git_commit"],"neonvmCRDs":crds}
    (args.out/"result.json").write_bytes(encode(result))
    print(json.dumps(result))


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for arg in ("base","control","api","web","sdk","pilot","out"):p.add_argument("--"+arg,type=Path,required=True)
    p.add_argument("--base-sha256",required=True)
    pack(p.parse_args())
