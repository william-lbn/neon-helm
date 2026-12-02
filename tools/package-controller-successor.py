#!/usr/bin/env python3
"""Freeze a verified NeonVM controller replacement against the previous release and its actual carrier."""
import argparse
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import tarfile

from standard_release_profile import document, encode, published_reference, require
from standard_neonvm_crd import supply

HERE = Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location("base_package",HERE/"package-object-storage-successor.py")
base=importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
ROLE="dsga403-controller"
VALUES="profiles/standard-site/values/neonvm.json"
PROVENANCE="profiles/standard-site/image-provenance.json"
RECIPE="docs/standard/releases/controller-replacement.json"


def sha(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest()


def oci_manifest(directory, digest):
    with tarfile.open(directory/"release.oci.tar","r:") as archive:
        index=json.loads(archive.extractfile("index.json").read())
        item,=index["manifests"]
        require(item["digest"]==digest and item["size"]<2<<20,"OCI index differs from published manifest")
        member=archive.getmember("blobs/sha256/"+digest.removeprefix("sha256:"))
        require(member.isfile() and member.size==item["size"],"OCI manifest size or file differs")
        data=archive.extractfile(member).read()
    require("sha256:"+hashlib.sha256(data).hexdigest()==digest,"OCI manifest digest differs")
    return json.loads(data),data


def pack(args):
    require(sha(args.base)==args.base_sha256,"predecessor archive differs")
    args.out.mkdir(parents=True,exist_ok=False)
    root=base.unpack(args.base,args.out)
    lockfile=root/"standard-source-lock.json"
    lock,old_lock=document(lockfile);release=lock["dualFlavorRelease"]
    helm=HERE.parent
    prior,head=lock["helmCommit"],base.text(helm,"rev-parse","HEAD")
    require(base.text(helm,"merge-base",prior,head)==prior and not base.text(helm,"diff","HEAD","--name-only"),
            "controller package Helm ancestry differs")
    base.export_changes(helm,prior,root,managed_profiles=(VALUES,PROVENANCE))
    recipe,_=document(root/RECIPE)
    require(recipe["parentArchiveSHA256"]==args.base_sha256 and recipe["parentHelm"]==prior,"unrelated controller predecessor")
    report,build_raw=document(args.build/"result.json",recipe["buildSHA256"])
    target,harbor_raw=document(args.harbor/"result.json",recipe["harborSHA256"])
    require(set(target)=={ROLE} and report["status"]=="PASSED_LINUX_COMPONENT","controller-only release required")
    row=target[ROLE]
    before=release["assets"][ROLE]
    ref=row["image"]
    new_ref=published_reference(ref,ref.split("/",1)[0],ROLE)
    source=report["source_commit"]
    require(row["status"]=="PUBLISHED_VERIFIED" and row["entrypoint"]==["/manager"] and recipe["reference"]==new_ref
            and row["source_commit"]==source==recipe["sourceCommit"] and row["base_source_commit"]==before["sourceCommit"]==report["source_parent"]
            and before["reference"].endswith("@"+row["base_manifest"]) and row["original_layers"]>0
            and report["controller_files_identical"] and report["maintained_commit"]==recipe["maintainedCommit"] and report["regression_cases"]>0
            and report["elf"]=={"/manager":row["elf_sha256"]} and sha(args.build/"bin/manager")==row["elf_sha256"],
            "published controller and original build, ELF or carrier differs")
    for path,field in (("autoscaling","source"),("maintenance","maintained")):
        repo=args.build/path
        require(base.text(repo,"rev-parse","HEAD")==report[field+"_commit"] and base.text(repo,"rev-parse","HEAD^")==report[field+"_parent"],
                "controller source line differs")
    require(base.text(args.build/"autoscaling","rev-parse","HEAD^{tree}")==report["source_tree"],"controller source tree differs")
    for file,h in report["outputs"].items():
        require(Path(file).name==file and sha(args.build/file)==h,"controller component evidence differs")
    work=args.harbor/ROLE
    manifest,data=oci_manifest(work,ref.split("@")[1]);old,olddata=oci_manifest(args.prior_harbor/ROLE,row["base_manifest"])
    config,config_raw=document(work/"formal-config.json",row["config"].removeprefix("sha256:"))
    old_cfg,_=document(args.prior_harbor/ROLE/"formal-config.json",before["config"].removeprefix("sha256:"))
    require(manifest["config"]["digest"]==row["config"] and old["config"]["digest"]==before["config"] and config["config"]["Entrypoint"]==["/manager"]
            and config["rootfs"]["diff_ids"][:-1]==old_cfg["rootfs"]["diff_ids"] and manifest["layers"][:-1]==old["layers"]
            and len(old["layers"])==row["original_layers"] and row["verified_descriptors"]==len({d["digest"] for d in [manifest["config"],*manifest["layers"]]}),
            "original OCI config or layer lineage differs")
    require({k:v for k,v in config["config"].items() if k!="Labels"}=={k:v for k,v in old_cfg["config"].items() if k!="Labels"},
            "controller runtime configuration changed")
    require("sha256:"+sha(work/"formal-layer.gz")==manifest["layers"][-1]["digest"],"formal controller layer differs")
    with tarfile.open(work/"formal-layer.gz","r:gz") as tf:
        member,=tf.getmembers()
        require(member.isfile() and member.name=="manager" and member.mode==0o755 and member.uid==member.gid==0
                and hashlib.file_digest(tf.extractfile(member),"sha256").hexdigest()==row["elf_sha256"],"formal single /manager file differs")
    evidence=root/"docs/standard/evidence"/("controller-"+source[:12]);evidence.mkdir(parents=True,exist_ok=False)
    raws={"build.json":build_raw,"harbor.json":harbor_raw,"manifest.json":data,"previous-manifest.json":olddata,"config.json":config_raw}
    for name,b in raws.items():(evidence/name).write_bytes(b)
    sums={name:sha(evidence/name) for name in raws}
    asset={"reference":new_ref,"sourceCommit":source,"baseManifest":row["base_manifest"],"config":row["config"]}
    values,_=document(root/VALUES,release["profileSHA256"][VALUES])
    prov,_=document(root/PROVENANCE,release["profileSHA256"][PROVENANCE])
    require(values["images"]["controller"]==before["reference"] and prov["images"][ROLE]==before,
            "previous source lock, values and image provenance disagree")
    require(document(helm/VALUES)[0]["images"]["controller"]==new_ref and document(helm/PROVENANCE)[0]["images"][ROLE]==asset,
            "maintained source profile differs")
    values["images"]["controller"]=new_ref
    prov["images"][ROLE]=asset
    for name,value in ((VALUES,values),(PROVENANCE,prov)):
        (root/name).write_bytes(encode(value));release["profileSHA256"][name]=sha(root/name)
    previous_manifest=release["manifestSHA256"]
    desc={"apiVersion":"neon-controller-replacement/v1","parentArchiveSHA256":args.base_sha256,"parentSourceLockSHA256":hashlib.sha256(old_lock).hexdigest(),
          "parentReleaseManifestSHA256":previous_manifest,"sourceCommit":source,"sourceTree":report["source_tree"],
          "sourceParent":report["source_parent"],"maintainedCommit":report["maintained_commit"],"maintainedParent":report["maintained_parent"],
          "elfSHA256":row["elf_sha256"],"asset":asset,"helmCommit":head,"evidenceSHA256":sums}
    (evidence/"release.json").write_bytes(encode(desc));release["manifestSHA256"]=sha(evidence/"release.json")
    release["evidenceSHA256"].update({str(evidence.relative_to(root))+"/"+k:v for k,v in sums.items()})
    release["assets"][ROLE]=asset
    lock.update(helmCommit=head,controllerRelease=desc)
    require(supply(root)[2]==lock["neonvmCRDs"],"predecessor CRD identity differs")
    lockfile.write_bytes(encode(lock))
    inventory=root/"SHA256SUMS";files=sorted(f for f in root.rglob("*") if f.is_file() and f!=inventory)
    inventory.write_text("".join(sha(f)+"  "+f.relative_to(root).as_posix()+"\n" for f in files))
    base.verified_files(root)
    archive=args.out/"neon-standard.tgz"
    def normalize(i):
        i.uid=i.gid=i.mtime=0;i.uname=i.gname="";return i
    with archive.open("xb") as f,gzip.GzipFile(filename="",mode="wb",fileobj=f,mtime=0) as z,tarfile.open(fileobj=z,mode="w") as t:
        t.add(root,arcname="neon-standard",filter=normalize)
    reopened=base.unpack(archive,args.out/"verify");require(sha(reopened/"standard-source-lock.json")==sha(lockfile),"reopened source lock differs")
    result={"status":"VERIFIED_CONTROLLER_ONLY_STANDARD_PACKAGE","sha256":sha(archive),"archive":str(archive),"members":len(files)+1,
            "sourceLockSHA256":sha(lockfile),"inventorySHA256":sha(inventory),"helm":head,"base":args.base_sha256,"controller":asset,
            "maintainedCommit":report["maintained_commit"],"control":lock["controlPlaneCommit"],"sdk":lock["controlPlaneSDKCommit"]}
    (args.out/"result.json").write_bytes(encode(result));print(json.dumps(result))


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("base","build","harbor","prior-harbor","out"):p.add_argument("--"+name,type=Path,required=True)
    p.add_argument("--base-sha256",required=True);pack(p.parse_args())
