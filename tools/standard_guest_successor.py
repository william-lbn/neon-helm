"""Bind new disk bytes to the four established Guest Catalog rows without changing site wiring."""
from copy import deepcopy
from hashlib import sha256
import json
import re

from standard_b3_release import WIRING
from standard_release_profile import require


FLAVORS = {(pg, flavor) for pg in (17, 18) for flavor in ("standard", "guest-hugetlb")}


def identity(row):
    c = row["creation"]
    return c["postgres_version"], c["flavor_id"]


def key(row):
    pg, flavor = identity(row)
    return f"{pg}/{flavor}"


def native(row):
    policies = row["creation"]["vm"]["generic_guest"]["policy_templates"]["templates"]
    matches = [p["policy"] for p in policies if p["asset"] == "dsga-native-birth.json"]
    require(len(matches) == 1, "Expected exactly one native birth policy")
    return matches[0]


def portable_material_hash(row):
    pg, flavor = identity(row)
    fixed = deepcopy(row)
    for path, fields in WIRING.items():
        target = fixed
        for component in path:
            target = target[component]
        for field in fields:
            del target[field]
    image = fixed["creation"]["image"]
    suffix = f"/vm-compute-node-v{pg}@sha256:"
    prefix, sep, digest = image.rpartition(suffix)
    require(sep and prefix and re.fullmatch(r"[0-9a-f]{64}",digest), "Invalid fixed Guest image")
    def relocate(value):
        if isinstance(value,dict):
            return {k:relocate(v) for k,v in value.items()}
        if isinstance(value,list):
            return [relocate(v) for v in value]
        if isinstance(value,str) and re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}",value):
            require(value.startswith(prefix+"/"),"Catalog image project differs from the Guest project")
            return "registry.invalid/neon/"+value[len(prefix)+1:]
        return value
    data = json.dumps(relocate(fixed), sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return sha256(data).hexdigest()


def project(catalog, binding, *, carriers_only=False):
    if "clock" in binding:
        require(not carriers_only, "Guest clock release requires a matched Runner and disk")
        from standard_guest_clock import project_clock
        return project_clock(catalog,binding,key,identity,native,portable_material_hash)
    require(binding.get("apiVersion")=="neon-standard-guest-successor/v1", "Missing original Guest release binding")
    require(catalog.get("protocol_version")==3 and len(catalog["releases"])==4
            and {identity(row) for row in catalog["releases"]}==FLAVORS,
            "A four-row established Catalog is required")
    require(set(binding["rows"])=={key(row) for row in catalog["releases"]}, "Expected four material bindings")
    result = deepcopy(catalog)
    for row in result["releases"]:
        material = binding["rows"][key(row)]
        birth = native(row)
        current = portable_material_hash(row)
        middle = "carrierMaterialSHA256" in material and current == material["carrierMaterialSHA256"]
        require((middle or current==material["originalMaterialSHA256"])
                and row["creation"]["image"].endswith("@"+material["manifest" if middle else "originalManifest"])
                and birth["build_manifest_sha256"]==material["originalNativeSHA256"],
                "Installed Guest or native policy differs from the release predecessor")
        pg, flavor = identity(row)
        require(birth["pg_major"]==pg and birth["array_helper_protocol_version"]==(1 if flavor=="standard" else 2)
                and ("array_provider" in birth)==(flavor=="guest-hugetlb")
                and re.fullmatch("sha256:[0-9a-f]{64}",material["manifest"])
                and re.fullmatch("[0-9a-f]{64}",material["nativeSHA256"]), "Guest ABI or immutable material differs")
        row["creation"]["image"] = row["creation"]["image"].split("@")[0]+"@"+material["manifest"]
        birth["build_manifest_sha256"] = material["nativeSHA256"]
        if "kernelManifest" in material:
            vm = row["creation"]["vm"]
            kernel = vm["kernel_image"]
            require(kernel.endswith("@"+material["kernelManifest" if middle else "originalKernelManifest"])
                    and re.fullmatch("sha256:[0-9a-f]{64}",material["kernelManifest"]),
                    "Installed kernel or its successor differs")
            vm["kernel_image"]=kernel.split("@")[0]+"@"+material["kernelManifest"]
            require(portable_material_hash(row)==material["carrierMaterialSHA256"],"Carrier transition changed another field")
            supply=vm["generic_guest"]["supply"]
            require(supply.get("qualified_birth_version",0)==0 and material["qualifiedBirthVersion"]==1,
                    "Original or candidate qualification version differs")
            if carriers_only:
                continue
            supply["qualified_birth_version"]=material["qualifiedBirthVersion"]
        elif carriers_only:
            raise ValueError("A release with an explicit executable-carrier contract is required")
        require(portable_material_hash(row)==material["materialSHA256"], "Selected Guest policy differs from its release")
    return result


def validate(lock, original, candidate, transition, original_raw):
    binding = lock["guestRelease"]
    if original == candidate:
        # A control-only release may retain either the exact predecessor or this complete Guest set.
        require(len(original["releases"])==4 and {identity(row) for row in original["releases"]}==FLAVORS,
                "Expected four original Guest rows")
        material = {key(r):portable_material_hash(r) for r in original["releases"]}
        retained = any(all(field in v for v in binding["rows"].values())
                       and material=={name:v[field] for name,v in binding["rows"].items()}
                       for field in ("originalMaterialSHA256","carrierMaterialSHA256","materialSHA256"))
        if "clock" in binding:
            retained = retained or material=={name:v["materialSHA256"] for name,v in binding["clock"]["rows"].items()}
        require(retained,"Unrecognized retained Guest material")
    else:
        full=project(original,binding)
        if "clock" in binding:
            require(full==candidate,"Guest clock transition changes another field")
        elif full!=candidate:
            require(all("carrierMaterialSHA256" in item for item in binding["rows"].values())
                    and project(original,binding,carriers_only=True)==candidate,
                    "Guest successor changes site wiring, order, budget or another material")
    if transition is not None:
        raw=(json.dumps(original,sort_keys=True,separators=(",",":"),allow_nan=False)+"\n").encode()
        require(transition["count"]==4 and transition["bytesSHA256"]==sha256(original_raw).hexdigest()
                and transition["canonicalSHA256"]==sha256(raw).hexdigest(), "Foundation retained another four-row Catalog")
