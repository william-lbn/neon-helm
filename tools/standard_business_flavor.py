"""Match a public business creation request to its original runtime release."""
import hashlib
import json
import re


def validate_flavor(flavor):
    if flavor and (len(flavor) > 48 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", flavor)):
        raise ValueError("Invalid business flavor")


def public_runtime(capabilities, major, flavor, region=""):
    validate_flavor(flavor)
    field = "compute_flavors" if flavor else "postgres_runtimes"
    rows = [item for item in capabilities.get(field, ()) if item["postgres_version"] == major
            and item["create_enabled"] and (not flavor or item.get("flavor_id") == flavor)
            and (not region or item["region_id"] == region)]
    if not rows or flavor and len(rows) != 1:
        raise ValueError("Requested public runtime flavor is unavailable or spans multiple regions")
    return rows[0]


def catalog_release(catalog, request):
    major, region, flavor = request["postgres_version"], request["region_id"], request.get("flavor_id", "")
    validate_flavor(flavor)
    rows = []
    for row in catalog["releases"]:
        creation = row["creation"]
        if creation["postgres_version"] != major or row["region"] != region:
            continue
        configured = creation.get("flavor_id", "")
        selected = configured == flavor if flavor else (row.get("default_flavor") or not configured)
        if selected:
            rows.append(row)
    if len(rows) != 1:
        raise ValueError("Original acceptance region, PostgreSQL version and flavor must select one release")
    return rows[0]


def release_sha256(release):
    raw = json.dumps(release, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def check_guest_images(vm, release):
    spec, creation = vm["spec"], release["creation"]
    if (spec["guest"]["rootDisk"]["image"] != creation["image"] or spec.get("runnerImage") != creation["vm"]["runner_image"]
            or spec["guest"].get("kernelImage") != creation["vm"]["kernel_image"]):
        raise ValueError("Original VM Guest, Runner or kernel image differs from the selected release")
