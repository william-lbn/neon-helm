#!/usr/bin/env python3
"""Package four independently measured Guest disks and the published control images."""
import argparse
from copy import deepcopy
import gzip
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import subprocess
import tarfile
from standard_guest_successor import key, native, portable_material_hash, project
from standard_release_profile import document, encode, published_reference, require


HERE=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location("original_package", HERE/"package-object-storage-successor.py")
base=importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)


def hexsha(raw):
    return sha256(raw).hexdigest()


def compact(value):
    return (json.dumps(value,sort_keys=True,separators=(",",":"),allow_nan=False)+"\n").encode()


def get(args, ancestor, out, name, path, expected=None):
    value, raw=document(path, expected)
    (out/name).parent.mkdir(exist_ok=True,parents=True)
    (out/name).write_bytes(raw)
    ancestor[name]=hexsha(raw)
    return value


def attach_control(args, root, lock, evidence, files):
    cp=args.control.resolve();helm=HERE.parent
    commit=base.text(cp,"rev-parse","HEAD")
    tree=base.text(cp,"rev-parse","HEAD^{tree}")
    release=lock["dualFlavorRelease"]
    build=get(args,files,evidence,"control/build.json",args.control_images/"build/result.json")
    published=get(args,files,evidence,"control/harbor.json",args.control_images/"harbor/result.json")
    require(published["status"]=="PUBLISHED_VERIFIED" and build["status"]=="BUILT_VERIFIED" and not build["errors"]
            and published["build_sha256"]==files["control/build.json"] and build["commit"]==published["commit"]==commit
            and base.text(cp,"merge-base",lock["controlPlaneCommit"],commit)==lock["controlPlaneCommit"]
            and build["source"]["tree"]==published["tree"]==tree and set(published["images"])=={"api","web"},"Control release provenance differs")
    control_tree=base.text(cp,"rev-parse","HEAD:charts/neon-control-plane")
    require(control_tree==base.text(helm,"rev-parse","HEAD:charts/neon-control-plane")==published["chart_tree"]==build["source"]["control_chart_tree"],
            "Control Chart does not mirror the published source")
    require(release["source"]["auditedControlChartTree"]==control_tree,"Changed control chart requires a separately audited migration")
    base.chart(cp,"charts/neon-control-plane",root/"control-plane-chart/neon-control-plane")
    values_path=root/"profiles/standard-site/values/control.json"
    values,_=document(values_path,release["profileSHA256"]["profiles/standard-site/values/control.json"])
    chosen={role:(published["images"][role],build["images"][role],commit,args.control_images) for role in ("api","web")}
    components={"apiWorker":commit,"web":commit}
    if args.web_successor:
        web_dir=args.web_successor.resolve()
        web_cp=web_dir/"control"
        web_commit=base.text(web_cp,"rev-parse","HEAD")
        web_tree=base.text(web_cp,"rev-parse","HEAD:web")
        w_build=get(args,files,evidence,"web-successor/build.json",web_dir/"web-image/build/result.json")
        w_harbor=get(args,files,evidence,"web-successor/harbor.json",web_dir/"web-image/harbor/result.json")
        get(args,files,evidence,"web-successor/tests.json",web_dir/"result.json")
        require(base.text(web_cp,"rev-parse","HEAD^")==commit and base.text(web_cp,"rev-parse","HEAD:api")==w_harbor["apiTree"]==build["source"]["api_tree"]
                and base.text(web_cp,"rev-parse","HEAD:charts/neon-control-plane")==control_tree==w_harbor["chartTree"]
                and w_build["commit"]==w_harbor["source"]==web_commit and w_build["webTree"]==w_harbor["webTree"]==web_tree
                and w_harbor["status"]=="PUBLISHED_VERIFIED" and w_harbor["api"]==published["images"]["api"]
                and w_harbor["testedCases"]>0,"Web successor differs from the published API or audited chart")
        changed=base.text(web_cp,"diff","--name-only",commit,web_commit).splitlines()
        require(changed and all(p.startswith("web/") for p in changed),"Web successor changed another component")
        chosen["web"]=(w_harbor["web"],w_build["web"],web_commit,web_dir/"web-image")
        components["web"]=web_commit
    for role,field in (("api","apiWorker"),("web","web")):
        row,built,source,address=chosen[role]
        manifest=get(args,files,evidence,f"control/{role}-manifest.json",address/f"harbor/{role}-manifest.json")
        digest="sha256:"+files[f"control/{role}-manifest.json"]
        require(row["source_commit"]==source and row["staging_and_harbor_identical"] and row["digest"]==digest
                and row["config"]==manifest["config"]["digest"]==built["config_id"]
                and row["blobs_verified"]==len({d["digest"] for d in [manifest["config"],*manifest["layers"]]})
                and values[role]["image"]["reference"]==release["workloadImages"][field], "Published API/Web readback differs")
        pin=published_reference(row["reference"],row["reference"].split("/",1)[0],"dsga403-control-"+role)
        values[role]["image"]["reference"]=release["workloadImages"][field]=pin
    values_path.write_bytes(encode(values))
    release["profileSHA256"]["profiles/standard-site/values/control.json"]=hexsha(values_path.read_bytes())
    lock["controlPlaneCommit"]=release["source"]["controlPlaneCommit"]=commit
    release["source"]["controlPlaneTree"]=tree
    release["source"]["workloadCommits"]=components
    return {"commit":commit,"tree":tree,"chartTree":control_tree,"workloadCommits":components}


def guest(args, row, current, prior, evidence, files, joint):
    pg,flavor=row["creation"]["postgres_version"],row["creation"]["flavor_id"]
    label=key(row)
    huge=flavor=="guest-hugetlb"
    src=(args.huge if huge else args.ordinary)/f"pg{pg}"
    old=current["original_image"] if not huge else prior["image"]
    old_native=prior["native_birth_manifest_sha256"] if huge else current["original_bindings"]["native-build.json"]
    address,old_address=current["image"].split("@")[1],old.split("@")[1]
    require(current["status"]=="PUBLISHED_VERIFIED" and current["compute_source"]==joint["source"]
            and current["harbor_files_sha256"]["disk.qcow2"]==current["disk_sha256"] and row["creation"]["image"].endswith("@"+old_address)
            and native(row)["build_manifest_sha256"]==old_native and old_address!=address, "Guest predecessor or release digest differs")
    kernel=current["harbor_files_sha256"]["vmlinuz"]
    policies={r["asset"]:r["policy"] for r in row["creation"]["vm"]["generic_guest"]["policy_templates"]["templates"]}
    require(policies["dsga-physical-kernel.json"]["kernel_artifact_sha256"]==kernel and len(policies)==5,"Guest physical kernel or policies differ")
    archive=get(args,files,evidence,label+"/assembly.json",src/"assembly/assembly-receipt.json",current["assembly_receipt_sha256"])
    nat=get(args,files,evidence,label+"/native.json",src/"assembly/native-build.json",current["native_birth_manifest_sha256"])
    system=get(args,files,evidence,label+"/system.json",src/"assembly/dsga-normal-system-source.json",
               current["system_manifest_sha256"] if huge else current["system_source_sha256"])
    mount=get(args,files,evidence,label+"/mounted.json",src/"assembly/normal-readback.json",archive["files_sha256"]["normal-readback.json"])
    get(args,files,evidence,label+"/lineage.json",src/"component-lineage.json")
    require(archive["image"].endswith("@"+address) and archive["disk_sha256"]==current["disk_sha256"]
            and archive["runtime_elf_sha256"]==mount["root"]["runtime_elf_sha256"]
            and archive["runtime_elf_sha256"]["compute_ctl"]==joint["binarySHA256"]
            and nat["runtime_closure"]["system_manifest_sha256"]==mount["root"]["system_manifest_sha256"]==files[label+"/system.json"]
            and nat["pg_major"]==pg and mount["root"]["native_birth_manifest_sha256"]==files[label+"/native.json"]
            and mount["oci"]["image_digest"]==address and archive["kernel_sha256"]==kernel,"Mounted disk closure differs")
    helper=nat["array_helper"]
    original=native(row)
    require(helper["protocol_version"]==original["array_helper_protocol_version"]==(2 if huge else 1)
            and helper["sha256"]==original["array_helper_elf_sha256"] and helper["path"]==original["array_helper_path"],"Helper ABI differs from the creation policy")
    if huge:
        account=get(args,files,evidence,label+"/account.json",src/"postgres-account.json")
        require(account["disk_sha256"]==current["disk_sha256"] and account["image_manifest"]==address and
                account["primary_gid"]>0 and account["primary_group"]=="postgres" and "array_provider" in original
                and system["kernel"]==mount["root"]["physical_kernel"],"HugeTLB account or kernel differs")
    else:
        require("array_provider" not in original and all(int(p["pages"])==0 for p in row["creation"]["vm"]["resource_limits"].get("huge_pools",[])),
                "Ordinary Guest unexpectedly reserves a Huge pool")
    new=deepcopy(row)
    new["creation"]["image"]=row["creation"]["image"].partition("@")[0]+"@"+address
    native(new)["build_manifest_sha256"]=files[label+"/native.json"]
    artifact={"reference":new["creation"]["image"],"config":current["config"],"diskSHA256":current["disk_sha256"],
              "computeCommit":current["compute_source"],"postgresCommit":current["postgres_source"],"packagingCommit":current["packaging_source"]}
    result={"manifest":address,"originalManifest":old_address,"originalMaterialSHA256":portable_material_hash(row),
            "materialSHA256":portable_material_hash(new),"nativeSHA256":files[label+"/native.json"],"originalNativeSHA256":old_native,
            "systemSHA256":files[label+"/system.json"],"helper":helper,"kernelSHA256":kernel,"asset":artifact}
    return result


def package(args):
    out=args.out.resolve()
    out.mkdir(parents=True,exist_ok=False)
    require(hexsha(args.base.read_bytes())==args.base_sha256,"Original archive SHA differs")
    root=base.unpack(args.base,out)
    lockfile=root/"standard-source-lock.json"
    lock,initial=document(lockfile)
    release=lock["dualFlavorRelease"]
    helm=HERE.parent
    previous_helm,latest=lock["helmCommit"],base.text(helm,"rev-parse","HEAD")
    require(base.text(helm,"merge-base",previous_helm,latest)==previous_helm and not base.text(helm,"diff","HEAD","--name-only"),
            "Helm sources differ from the predecessor")
    base.export_changes(helm,previous_helm,root)
    evidence=root/"docs/standard/evidence/guest-successor"
    evidence.mkdir(parents=True,exist_ok=False)
    files={}
    previous_release=release["manifestSHA256"]
    control=attach_control(args,root,lock,evidence,files)
    if args.pilot_harbor:
        pilot=get(args,files,evidence,"qualification/pilot-harbor.json",args.pilot_harbor)
        path="/opt/neon-control/control-compute-pilot"
        require(pilot["status"]=="PUBLISHED_VERIFIED" and pilot["source_tree"]==control["tree"] and pilot["entrypoint"]==[path]
                and pilot["cmd"]==[] and set(pilot["elf"])=={path} and pilot["verified_descriptors"]>1,
                "Qualification pilot source tree, binary or carrier differs")
        lock["qualifiedComputePilot"]={"source":pilot["source_commit"],"sourceTree":pilot["source_tree"],
            "image":published_reference(pilot["image"],pilot["image"].split("/",1)[0],"dsga403-control-compute-pilot"),
            "harborReceipt":"docs/standard/evidence/guest-successor/qualification/pilot-harbor.json",
            "harborReceiptSHA256":files["qualification/pilot-harbor.json"]}
    joint=get(args,files,evidence,"compute.json",args.compute_release)
    ordinary=get(args,files,evidence,"ordinary.json",args.ordinary/"result.json")
    huge=get(args,files,evidence,"huge.json",args.huge/"result.json")
    huge_prior=get(args,files,evidence,"huge-predecessor.json",args.huge_prior/"result.json")
    closure=get(args,files,evidence,"huge-lineage.json",args.huge/"joined-result.json")
    require(closure["harborPairReceiptSHA256"]==files["huge.json"] and closure["stockGuestPairReceiptSHA256"]==files["huge-predecessor.json"]
            and closure["computeReleaseReceiptSHA256"]==files["compute.json"] and closure["compute"]==joint["source"]
            and set(closure["guests"])=={"pg17","pg18"}, "Prior and joined Huge Guest receipts differ")
    prof=root/"profiles/standard-site"
    keyfile="profiles/standard-site/runtime-catalog-template.json"
    template,raw=document(root/keyfile,release["profileSHA256"][keyfile])
    site,sraw=document(args.site_original,release["siteCatalogSHA256"])
    binding={"apiVersion":"neon-standard-guest-successor/v1","parentArchiveSHA256":args.base_sha256,"parentSourceLockSHA256":hexsha(initial),
             "parentReleaseManifestSHA256":previous_release,"originalSiteCatalogSHA256":hexsha(sraw),"originalTemplateSHA256":hexsha(raw),
             "computeCommit":joint["source"],"computeELFSHA256":joint["binarySHA256"],"control":control,"rows":{}}
    for row in template["releases"]:
        pg,flavor=row["creation"]["postgres_version"],row["creation"]["flavor_id"]
        huge_row=flavor=="guest-hugetlb"
        pair=huge if huge_row else ordinary
        cur,=[g for g in pair["guests"] if g["postgres_major"]==pg]
        prior,=[g for g in huge_prior["guests"] if g["postgres_major"]==pg]
        if not huge_row:
            require(cur["source_release_sha256"]==files["compute.json"],"Unrelated ordinary Compute release")
        binding["rows"][key(row)]=guest(args,row,cur,prior,evidence,files,joint)
    require(len({r["manifest"] for r in binding["rows"].values()})==4,"Four distinct Guest disks required")
    catalog=project(template,binding)
    site_out=compact(project(site,binding))
    (out/"site-catalog.json").write_bytes(site_out)
    (root/keyfile).write_bytes(encode(catalog))
    release["siteCatalogSHA256"]=hexsha(site_out)
    release["profileSHA256"][keyfile]=hexsha((root/keyfile).read_bytes())
    proven_file="profiles/standard-site/image-provenance.json"
    provenance,_=document(root/proven_file, release["profileSHA256"][proven_file])
    for pg in (17,18):
        name=f"vm-compute-node-v{pg}"
        item=binding["rows"][f"{pg}/guest-hugetlb"]
        require(release["assets"][name]["reference"].endswith("@"+item["originalManifest"]),"Prior huge disk asset differs")
        release["assets"][name]=provenance["images"][name]=item["asset"]
    provenance["guestFlavors"]={k:v["asset"] for k,v in binding["rows"].items()}
    (root/proven_file).write_bytes(encode(provenance))
    release["profileSHA256"][proven_file]=hexsha((root/proven_file).read_bytes())
    binding["evidenceSHA256"]=files
    binding["templateSHA256"]=release["profileSHA256"][keyfile]
    binding["siteCatalogSHA256"]=release["siteCatalogSHA256"]
    descriptor=encode(binding)
    (evidence/"release.json").write_bytes(descriptor)
    release["manifestSHA256"]=hexsha(descriptor)
    lock.update(guestRelease=binding,helmCommit=latest)
    from standard_neonvm_crd import supply as crd_supply
    lock["neonvmCRDs"]=crd_supply(root)[2]
    lockfile.write_bytes(encode(lock))
    inventory=root/"SHA256SUMS"
    members=sorted(p for p in root.rglob("*") if p.is_file() and p!=inventory)
    inventory.write_text("".join(hexsha(p.read_bytes())+"  "+p.relative_to(root).as_posix()+"\n" for p in members))
    base.verified_files(root)
    def normalize(info):
        info.uid=info.gid=info.mtime=0;info.uname=info.gname="";return info
    archive=out/"neon-standard.tgz"
    with archive.open("xb") as dst,gzip.GzipFile(filename="",mode="wb",fileobj=dst,mtime=0) as gz,tarfile.open(fileobj=gz,mode="w") as tf:
        tf.add(root,arcname="neon-standard",filter=normalize)
    reopened=base.unpack(archive,out/"verify")
    require((reopened/"standard-source-lock.json").read_bytes()==lockfile.read_bytes(),"Reopened source lock differs")
    result={"status":"VERIFIED_STANDARD_GUEST_PACKAGE","archive":str(archive),"sha256":hexsha(archive.read_bytes()),"base":args.base_sha256,
            "inventorySHA256":hexsha(inventory.read_bytes()),"sourceLockSHA256":hexsha(lockfile.read_bytes()),"helm":latest,
            "control":control,"compute":joint["source"],"images":release["workloadImages"],"guests":provenance["guestFlavors"],
            "templateSHA256":release["profileSHA256"][keyfile],"siteCatalogSHA256":release["siteCatalogSHA256"],
            "entries":len(members)+1,"siteDeployment":"unmeasured"}
    (out/"result.json").write_bytes(encode(result))
    print(json.dumps(result))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    for field in ("base","out","control","control-images","ordinary","huge","huge-prior","compute-release","site-original"):
        parser.add_argument("--"+field,required=True,type=Path)
    parser.add_argument("--base-sha256",required=True)
    parser.add_argument("--web-successor",type=Path)
    parser.add_argument("--pilot-harbor",type=Path)
    package(parser.parse_args())
