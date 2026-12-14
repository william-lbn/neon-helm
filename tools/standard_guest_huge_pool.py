"""Derive exact Guest HugeTLB startup pools and frozen per-hstate ceilings."""
import argparse
import hashlib
import json
import re
from pathlib import Path


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def number(value, minimum=1):
    if isinstance(value, str):
        require(re.fullmatch(r"0|[1-9][0-9]{0,18}", value), "noncanonical byte count")
        value = int(value)
    require(type(value) is int and minimum <= value < 1 << 63, "invalid integer")
    return value


def fields(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate JSON key")
    return result


def pinned(raw, expected):
    require(hashlib.sha256(raw).hexdigest() == expected, "input digest mismatch")
    return json.loads(raw, object_pairs_hook=fields)


def vector(pools):
    require(type(pools) is list and pools, "missing hstates")
    result = {}
    for item in pools:
        require(set(item) == {"page_size_kb", "pages"} and all(type(v) is str for v in item.values()),
                "invalid pool encoding")
        kb = number(item["page_size_kb"])
        require(kb > max(result, default=0) and kb & (kb - 1) == 0, "unordered or invalid hstate")
        result[kb] = number(item["pages"], 0)
    require(any(result.values()), "empty Guest pool")
    number(sum(k * 1024 * n for k, n in result.items()))
    return result


def project(row, receipt, v2_guard_commit, floor):
    c = row["creation"]
    vm = c["vm"]
    limits = vm["resource_limits"]
    guest = vm["generic_guest"]
    supply = guest["supply"]
    templates = guest["policy_templates"]
    pool = templates["guest_page_pool"]
    require(number(c["native_bootstrap_version"]) == 3 and number(guest["protocol_version"]) == 2
            and number(supply["protocol_version"]) == number(templates["protocol_version"]) == 2
            and number(supply["qualified_birth_version"]) == number(pool["protocol_version"]) == 1
            and pool["kind"] == "hugetlb" and pool["early_pool"] == "zero"
            and pool["final_pool"] == "original-source-limits"
            and pool["phase"] == "root-bootstrap-before-pg" and pool["normal_memory_excludes_hugetlb"] is True,
            "incompatible qualified Guest source")
    native, = [t["policy"] for t in templates["templates"] if t["asset"] == "dsga-native-birth.json"]
    provider = native["array_provider"]
    require(number(native["protocol_version"]) == 2 and provider["kind"] == "hugetlb"
            and provider["main_shared_provider"] == "normal" and number(provider["protocol_version"]) == 1
            and native["pg_major"] == c["postgres_version"] == receipt["postgresMajor"],
            "invalid native array provider")
    require(receipt["status"] == "PUBLISHED_VERIFIED" and receipt["commit"] == v2_guard_commit
            and re.fullmatch("[0-9a-f]{40}", v2_guard_commit)
            and re.fullmatch("[0-9a-f]{64}", receipt["guardSHA256"])
            and receipt["image"] == c["image"] and re.fullmatch(r".+@sha256:[0-9a-f]{64}", c["image"])
            and receipt["nativeBirthSHA256"] == native["build_manifest_sha256"]
            and re.fullmatch("[0-9a-f]{64}", receipt["nativeBirthSHA256"]),
            "Guest receipt differs from the approved source-v2 build")
    targets = supply["targets"]
    automatic = supply["automatic"]["targets"]
    require(0 < len(targets) == len(automatic) <= 32, "missing matched targets")
    low = number(targets[0]["vm_memory_bytes"])
    high = number(targets[-1]["vm_memory_bytes"])
    require(low == number(row["bounds"]["min_memory_mib"]) << 20
            and high == number(row["bounds"]["max_memory_mib"]) << 20
            and low == number(c["budget"]["minimum_guest_memory_bytes"]) and number(floor) <= low
            and number(limits["memory_max_bytes"]) == number(targets[0]["normal_memory_max_bytes"])
            and number(native["startup_buffers"]) == number(automatic[0]["buffers"]), "startup mismatch")
    outside = number(limits["outside_upper_bytes"])
    old = vector(limits["huge_pools"])
    peak = dict.fromkeys(old, 0)
    previous = 0
    report = []
    elements = native["element_bytes"]
    sizes = provider["page_bytes"]
    require(len(sizes) == len(elements) == 4, "four arrays required")
    for target, policy in zip(targets, automatic):
        memory = number(target["vm_memory_bytes"])
        count = number(policy["buffers"])
        require(previous < memory == number(policy["vmMemoryBytes"]) and count <= number(native["max_buffers"]),
                "unordered or unmatched target")
        previous = memory
        actual = vector(target["huge_pools"])
        require(actual.keys() == old.keys(), "hstate set changed")
        needed = dict.fromkeys(old, 0)
        for width, unit in zip(elements, sizes):
            unit = number(unit)
            kb = unit // 1024
            require(not unit % 1024 and kb in needed, "array hstate missing")
            needed[kb] += (count * number(width) + unit - 1) // unit
        for kb, pages in actual.items():
            require(pages >= needed[kb], "array pool undersized")
            peak[kb] = max(peak[kb], pages)
        total = number(number(target["normal_memory_max_bytes"]) + outside
                       + sum(k * 1024 * n for k, n in actual.items()))
        limit = floor if memory == low else memory
        require(total <= limit, "target exceeds available memory budget")
        report.append(dict(vmBytes=memory, requiredBytes=total, limitBytes=limit, spareBytes=limit-total,
                           basis="supplied-low-floor" if memory == low else "nominal-only"))
    first = targets[0]["huge_pools"]
    if "huge_pool_ceiling" in supply:
        require(vector(supply["huge_pool_ceiling"]) == peak and limits["huge_pools"] == first,
                "inconsistent previously separated source")
    else:
        require(old == peak, "legacy envelope would be lowered or expanded")
        supply["huge_pool_ceiling"] = [{"page_size_kb": str(k), "pages": str(n)} for k, n in peak.items()]
        limits["huge_pools"] = first
    return report


def generate(raw, digest, proof, proof_digest, v2_guard_commit, floor):
    catalog = pinned(raw, digest)
    receipts = pinned(proof, proof_digest)["rows"]
    require(catalog["protocol_version"] == 3, "expected version 3 catalog")
    report = []
    for row in catalog["releases"]:
        c = row["creation"]
        if c.get("flavor_id") != "guest-hugetlb":
            continue
        receipt, = [r for r in receipts if r["image"] == c["image"]]
        budgets = project(row, receipt, v2_guard_commit, number(floor))
        report.append(dict(postgres=c["postgres_version"], targets=budgets))
    require(report, "no Guest HugeTLB release")
    return (json.dumps(catalog, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode(), report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--receipts", required=True, type=Path)
    parser.add_argument("--receipts-sha256", required=True)
    parser.add_argument("--v2-guard-commit", required=True, help="independently reviewed source-v2 Guard commit")
    parser.add_argument("--low-memtotal-floor", required=True)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    data, checks = generate(args.catalog.read_bytes(), args.sha256, args.receipts.read_bytes(),
                            args.receipts_sha256, args.v2_guard_commit, args.low_memtotal_floor)
    with args.out.open("xb") as out:
        out.write(data)
    print(json.dumps(dict(sha256=hashlib.sha256(data).hexdigest(), releases=checks)))
