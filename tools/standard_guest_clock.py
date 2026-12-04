"""Catalog projection for an atomically matched Guest clock and Runner release."""
from copy import deepcopy
import re

def project_clock(catalog, binding, key, identity, native, material_hash):
    def need(ok, why):
        if not ok:
            raise ValueError(why)

    def pin(ref, old_digest, new_digest):
        repo, separator, digest = ref.rpartition("@")
        need(bool(repo and separator) and digest == old_digest and
             bool(re.fullmatch(r"sha256:[a-f0-9]{64}", new_digest)), "Guest clock image pin differs")
        return repo + "@" + new_digest

    new = deepcopy(catalog)
    rows = new.get("releases", [])
    clock_rows = binding["clock"]["rows"]
    need(new.get("protocol_version") == 3 and len(rows) == len(clock_rows) == 4 and
         {key(r) for r in rows} == clock_rows.keys(), "Expected four proven Guest clock rows")
    for row in rows:
        m = clock_rows[key(row)]
        pg, flavor = identity(row)
        policy = native(row)
        scope = row["creation"]
        vm = scope["vm"]
        need(material_hash(row) == m["previousMaterialSHA256"], "Original qualified Guest clock row differs")
        need(policy["pg_major"] == pg and policy["array_helper_protocol_version"] == (2 if flavor == "guest-hugetlb" else 1)
             and policy["build_manifest_sha256"] == m["previousNativeSHA256"]
             and flavor in ("standard", "guest-hugetlb"), "Guest native clock policy differs")
        need(vm["kernel_image"].endswith("@" + m["retainedKernelManifest"]), "Guest clock kernel replaced")
        scope["image"] = pin(scope["image"], m["previousManifest"], m["manifest"])
        vm["runner_image"] = pin(vm["runner_image"], m["previousRunnerManifest"], m["runnerManifest"])
        need(bool(re.fullmatch(r"[a-f0-9]{64}", m["nativeSHA256"])), "Guest NativeBirth digest is invalid")
        policy["build_manifest_sha256"] = m["nativeSHA256"]
        if "qualifierManifest" in m:
            supply = vm["generic_guest"]["supply"]
            supply["qualifier_image"] = pin(supply["qualifier_image"], m["previousQualifierManifest"], m["qualifierManifest"])
        if "materialSHA256" in m:
            need(material_hash(row) == m["materialSHA256"], "Guest clock release material differs")
    return new
