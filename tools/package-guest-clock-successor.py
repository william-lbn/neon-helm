"""Freeze the measured four-Guest clock release over a specific standard archive."""
import argparse
from copy import deepcopy
import gzip
from hashlib import sha256,file_digest
from importlib.util import spec_from_file_location,module_from_spec
import json
from pathlib import Path
import tarfile

from standard_guest_clock import project_clock
from standard_guest_successor import identity,key,native,portable_material_hash
from standard_release_profile import document,encode,published_reference,require

HERE=Path(__file__).resolve().parent
RECIPE="docs/standard/releases/guest-clock.json"
TEMPLATE="profiles/standard-site/runtime-catalog-template.json"
PROVENANCE="profiles/standard-site/image-provenance.json"
VMVALUES="profiles/standard-site/values/neonvm.json"
BINDING_TOOL="tools/standard_guest_successor.py"

def sha(b):
    return sha256(b).hexdigest()

def file_hash(path):
    with path.open("rb") as f:
        return file_digest(f,"sha256").hexdigest()

def read(p):
    return json.loads(p.read_bytes())

def module(path):
    spec=spec_from_file_location("verified_archive_tools",path)
    m=module_from_spec(spec)
    spec.loader.exec_module(m)
    return m

def ref(x,name):
    return published_reference(x,x.split("/",1)[0],name)

def digest(x):
    return x.rsplit("@",1)[1]

def canonical(x):
    return (json.dumps(x,sort_keys=True,separators=(",",":"),allow_nan=False)+"\n").encode()

def pack(a):
    lib=module(HERE/"package-control-successor.py")
    base=lib.base
    helm=HERE.parent
    require(file_hash(a.base)==a.base_sha256,"Base standard archive differs")
    outcome=base.unpack(a.base,a.out)
    require(outcome.is_dir(),"Package extraction missing")
    lock_path=outcome/"standard-source-lock.json"
    lock=read(lock_path)
    old_lock=file_hash(lock_path)
    parent=lock["helmCommit"]
    head=base.text(helm,"rev-parse","HEAD")
    require(base.text(helm,"merge-base",head,parent)==parent,
            "Guest clock release must extend the current Helm source")
    if a.prepare:
        require(head==(a.prepare_helm or parent),"Unexpected Helm checkout for Guest clock preparation")
    old_guest=lock["guestRelease"]
    release=lock["dualFlavorRelease"]
    require("clock" not in old_guest,"Guest clock already packaged")
    if not a.prepare:
        require(not base.text(helm,"diff","HEAD","--name-only"),"Dirty maintained release source")
        base.export_changes(helm,parent,outcome,managed_profiles=(TEMPLATE,PROVENANCE,VMVALUES))
    prov=read(outcome/PROVENANCE)
    template=read(outcome/TEMPLATE)
    site=read(a.catalog)
    require(file_hash(a.catalog)==release["siteCatalogSHA256"],"Actual predecessor Catalog differs")
    evidence=lib.Evidence(outcome/"docs/standard/evidence"/("guest-clock-"+file_hash(a.carriers)[:12]))
    ev=evidence.read
    disks=ev("disks/harbor.json",a.carriers)
    require(disks["status"]=="FOUR_CLOCK_DISKS_PUBLISHED_VERIFIED" and len(disks["rows"])==4,"Need four verified disk releases")
    rows={};runners={};qualifier=None
    expected=(a.qualifier_commit,a.qualifier_parent,a.qualifier_elf,a.qualifier_manifest)
    require(all(expected) if a.qualifier else not any(expected),"Qualifier receipt and expected provenance must be supplied together")
    if a.qualifier:
        receipt=ev("qualification/harbor.json",a.qualifier)
        image=receipt.get("dsga-platform-qualifier",receipt)
        original="sha256:6f21bec144a9b140e5a56ff11ac3eaf095db6ce6ba1690fbd223acad2aaa9ab1"
        source,source_parent,elf,manifest=expected
        reference=ref(image["image"],"dsga-platform-qualifier")
        require(image["status"]=="PUBLISHED_VERIFIED" and image["source_commit"]==source and
                image["source_parent"]==source_parent and digest(reference)==manifest and manifest!=original and
                image.get("base_manifest",original)==original and image["elf_sha256"]==elf and
                image.get("architecture")=="linux/amd64" and image.get("cluster_deployed") is False,
                "Unverified ordinary Guest qualifier successor")
        qualifier={"reference":reference,"config":image["config"],"sourceCommit":source,
                   "sourceParent":source_parent,"baseManifest":original,"elfSHA256":elf}
    for flavor,name in (("standard","ordinary"),("guest-hugetlb","large-page")):
        asset=ev(f"runner/{name}.json",getattr(a,"runner_"+name.replace("-","_")))["neonvm-runner"]
        require(asset["status"]=="PUBLISHED_VERIFIED" and asset["guest_config_requalification_required"],"Unverified clock Runner")
        runners[flavor]={"reference":ref(asset["image"],"neonvm-runner"),"config":asset["config"],
                         "sourceCommit":asset["source_commit"],"runnerTree":asset["runner_source_tree"],
                         "baseManifest":asset["base_manifest"],"elfSHA256":asset["elf_sha256"]}
    require(runners["guest-hugetlb"]["sourceCommit"]==disks["clockSource"],"Disk and large-page Runner are not from the same clock source")
    view={key(r):r for r in template["releases"]}
    for info in disks["rows"]:
        major=info["postgresMajor"]
        flavor={"ordinary":"standard","b3":"guest-hugetlb"}[info["role"]]
        name=f"{major}/{flavor}"
        r=deepcopy(view[name])
        original=old_guest["rows"][name]
        runner=runners[flavor]
        require(info["status"]=="PUBLISHED_VERIFIED" and info["clockSource"]==disks["clockSource"] and name not in rows,
                "Unverified, duplicated or unrelated disk")
        require(info["changedSystemFiles"]==["/neonvm/config/chrony.conf"] and info["clockConfigSHA256"]==a.clock_config_sha256 and
                info["oldDiskSHA256"]==original["asset"]["diskSHA256"] and original["systemSHA256"]==info["oldSystemSHA256"] and
                info["oldSystemSHA256"]!=info["systemSHA256"] and info["nativeBirthSHA256"]!=original["nativeSHA256"],
                "Exactly one clock-only disk System3 and bound NativeBirth must change")
        vm=r["creation"]["vm"]
        require(portable_material_hash(r)==original["materialSHA256"] and native(r)["build_manifest_sha256"]==original["nativeSHA256"] and
                digest(vm["runner_image"])==runner["baseManifest"] and digest(vm["kernel_image"])==digest(info["retainedKernelImage"])==original["kernelManifest"],
                "Original qualified release material, Runner or kernel differs")
        disk_ref=ref(info["image"],f"vm-compute-node-v{major}")
        asset={**original["asset"],"reference":disk_ref,"config":info["config"],"diskSHA256":info["diskSHA256"],
               "clockConfigSHA256":info["clockConfigSHA256"],"carrierSource":disks["clockSource"],"baseManifest":original["manifest"]}
        program={"previousMaterialSHA256":original["materialSHA256"],"previousNativeSHA256":original["nativeSHA256"],
                 "previousManifest":original["manifest"],"manifest":digest(disk_ref),"previousRunnerManifest":runner["baseManifest"],
                 "runnerManifest":digest(runner["reference"]),"retainedKernelManifest":original["kernelManifest"],
                 "previousSystemSHA256":info["oldSystemSHA256"],"systemSHA256":info["systemSHA256"],"nativeSHA256":info["nativeBirthSHA256"],
                 "asset":asset}
        r["creation"]["image"]=disk_ref
        vm["runner_image"]=runner["reference"]
        native(r)["build_manifest_sha256"]=program["nativeSHA256"]
        if qualifier and digest(vm["generic_guest"]["supply"]["qualifier_image"])==qualifier["baseManifest"]:
            require(flavor=="standard","Ordinary qualifier cannot qualify a large-page Guest")
            program.update(previousQualifierManifest=qualifier["baseManifest"],qualifierManifest=digest(qualifier["reference"]))
            vm["generic_guest"]["supply"]["qualifier_image"]=qualifier["reference"]
        program["materialSHA256"]=portable_material_hash(r)
        rows[name]=program
        prov["guestFlavors"][name]=asset
        if flavor=="guest-hugetlb":
            repo=f"vm-compute-node-v{major}"
            require(release["assets"][repo]==prov["images"][repo]==original["asset"],"Original large-page image provenance differs")
            release["assets"][repo]=prov["images"][repo]=asset
    require(set(rows)==set(view),"Require both PostgreSQL majors in both Guest modes")
    if qualifier:
        require({k for k,r in rows.items() if "qualifierManifest" in r}=={"17/standard","18/standard"},
                "Ordinary qualifier must update exactly the two proven ordinary rows")
        prov["guestQualifiers"]={"standard":qualifier,"guest-hugetlb":prov["images"]["dsga-platform-qualifier"]}
    binding={**old_guest,"clock":{"apiVersion":"neon-standard-guest-clock-release/v1","clockConfigSHA256":a.clock_config_sha256,
                                "parentSourceLockSHA256":old_lock,"parentArchiveSHA256":a.base_sha256,
                                "sourceCommit":disks["clockSource"],"rows":rows,"runnerFlavors":runners}}
    if qualifier:
        binding["clock"]["ordinaryQualifier"]=qualifier
    projection=lambda c:project_clock(c,binding,key,identity,native,portable_material_hash)
    new_site=canonical(projection(site))
    new_template=encode(projection(template))
    binding["clock"].update(templateSHA256=sha(new_template),siteCatalogSHA256=sha(new_site),evidenceSHA256=evidence.sums)
    prov["guestRunners"]=runners
    old_runner=release["assets"]["neonvm-runner"]
    new_runner=runners["guest-hugetlb"]
    require(digest(old_runner["reference"])==new_runner["baseManifest"] and old_runner==prov["images"]["neonvm-runner"],
            "Original Runner loader provenance differs")
    release["assets"]["neonvm-runner"]=prov["images"]["neonvm-runner"]=new_runner
    vm=read(outcome/VMVALUES)
    require(vm["images"]["runner"]==old_runner["reference"],"Original Helm Runner loader image differs")
    vm["images"]["runner"]=new_runner["reference"]
    profiles={TEMPLATE:new_template,PROVENANCE:encode(prov),VMVALUES:encode(vm)}
    desc={"apiVersion":"neon-standard-guest-clock-source/v1","parentHelm":parent,"parentArchiveSHA256":a.base_sha256,
          "clockBindingSHA256":sha(encode(binding["clock"])),"retainedControl":lock["controlPlaneCommit"],
          "retainedPilot":lock["qualifiedComputePilot"]["image"]}
    if a.prepare:
        for filename,data in profiles.items():
            (helm/filename).write_bytes(data)
        (helm/RECIPE).write_bytes(encode(desc))
        return
    require(read(outcome/RECIPE)==desc,"Maintained clock source recipe differs")
    for filename,data in profiles.items():
        require((helm/filename).read_bytes()==data,"Maintained clock profile differs")
        (outcome/filename).write_bytes(data)
        release["profileSHA256"][filename]=sha(data)
    desc.update(helmCommit=head,evidenceSHA256=evidence.sums,originalReleaseManifestSHA256=release["manifestSHA256"])
    (evidence.directory/"clock-release.json").write_bytes(encode(binding["clock"]))
    (evidence.directory/"release.json").write_bytes(encode(desc))
    release["manifestSHA256"]=sha(encode(desc))
    release["siteCatalogSHA256"]=sha(new_site)
    prefix=evidence.directory.relative_to(outcome).as_posix()
    release["evidenceSHA256"].update({prefix+"/"+name:h for name,h in evidence.sums.items()})
    lock.update(helmCommit=head,guestRelease=binding)
    lock_path.write_bytes(encode(lock))
    inv=outcome/"SHA256SUMS"
    members=sorted(p for p in outcome.rglob("*") if p.is_file() and p!=inv)
    inv.write_text("".join(file_hash(p)+"  "+p.relative_to(outcome).as_posix()+"\n" for p in members))
    base.verified_files(outcome)
    a.out.joinpath("site-clock-catalog.json").write_bytes(new_site)
    def norm(i):
        i.uid=i.gid=i.mtime=0
        i.uname=i.gname=""
        return i
    archive=a.out/"neon-standard.tgz"
    with archive.open("xb") as raw, gzip.GzipFile(filename="",mode="wb",fileobj=raw,mtime=0) as f, tarfile.open(fileobj=f,mode="w") as tar:
        tar.add(outcome,arcname="neon-standard",filter=norm)
    verify=base.unpack(archive,a.out/"verify")
    require(file_hash(verify/"standard-source-lock.json")==file_hash(lock_path),"Reopened clock release differs")
    out={"status":"VERIFIED_STANDARD_MANAGED_GUEST_CLOCK","archive":str(archive),"sha256":file_hash(archive),"parent":a.base_sha256,
         "helm":head,"sourceLockSHA256":file_hash(lock_path),"inventorySHA256":file_hash(inv),"siteCatalogSHA256":sha(new_site),
         "members":len(members)+1,"clock":binding["clock"],"retainedControl":desc["retainedControl"],
         "retainedPilot":desc["retainedPilot"],"clusterChanged":False}
    (a.out/"result.json").write_bytes(encode(out))
    print(json.dumps(out))

if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    for n in ("base","catalog","carriers","runner-ordinary","runner-large-page","out"):
        cli.add_argument("--"+n,type=Path,required=True)
    for n in ("base-sha256","clock-config-sha256"):
        cli.add_argument("--"+n,required=True)
    cli.add_argument("--prepare",action="store_true")
    cli.add_argument("--prepare-helm")
    cli.add_argument("--qualifier",type=Path)
    for n in ("qualifier-commit","qualifier-parent","qualifier-elf","qualifier-manifest"):
        cli.add_argument("--"+n)
    pack(cli.parse_args())
