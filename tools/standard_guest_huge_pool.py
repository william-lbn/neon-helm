"""Derive exact Guest HugeTLB startup pools and frozen per-hstate ceilings."""
import argparse
from copy import deepcopy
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


def first_qualification(dimensions, outside, floor):
    """Mirror observedTargetFloor at minimum VM size and guestHugeTransitionPeaks."""
    def check(reason, normal, pools, **identity):
        total = number(normal + outside + sum(k * 1024 * n for k, n in pools.items()))
        if total > floor:
            raise ValueError(f"{reason}: {identity}, requiredBytes={total}, "
                             f"lowMemTotalFloor={floor}, deficitBytes={total-floor}")
        return dict(**identity, requiredBytes=total, limitBytes=floor,
                    spareBytes=floor-total, basis="supplied-low-floor")

    targets = [check("target_budget_above_usable_memory", normal, pools, vmBytes=memory)
               for memory, normal, pools in dimensions]
    transitions = []
    for i, (low, normal, pools) in enumerate(dimensions):
        for high, other, hstates in dimensions[i+1:]:
            peak = {kb: max(pages, hstates[kb]) for kb, pages in pools.items()}
            transitions.append(check("transition_peak_above_usable_memory", max(normal, other), peak,
                                     lowVMBytes=low, highVMBytes=high))
    return targets, transitions


def array_pages(native, count, hstates):
    needed = dict.fromkeys(hstates, 0)
    elements = native["element_bytes"]
    sizes = native["array_provider"]["page_bytes"]
    require(len(sizes) == len(elements) == 4, "four arrays required")
    for width, unit in zip(elements, sizes):
        unit = number(unit)
        kb = unit // 1024
        require(not unit % 1024 and kb in needed, "array hstate missing")
        needed[kb] += (number(count) * number(width) + unit - 1) // unit
    return needed


def encode_pools(counts):
    return [{"page_size_kb": str(k), "pages": str(n)} for k, n in counts.items()]


def inspect_shape(row, receipt, v2_guard_commit, floor):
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
    dimensions = []
    for target, policy in zip(targets, automatic):
        memory = number(target["vm_memory_bytes"])
        count = number(policy["buffers"])
        require(previous < memory == number(policy["vmMemoryBytes"]) and count <= number(native["max_buffers"]),
                "unordered or unmatched target")
        previous = memory
        actual = vector(target["huge_pools"])
        require(actual.keys() == old.keys(), "hstate set changed")
        needed = array_pages(native, count, old)
        for kb, pages in actual.items():
            require(pages >= needed[kb], "array pool undersized")
            peak[kb] = max(peak[kb], pages)
        dimensions.append((memory, number(target["normal_memory_max_bytes"]), actual))
    return native, dimensions, peak, outside


def project(row, receipt, v2_guard_commit, floor):
    _, dimensions, peak, outside = inspect_shape(row, receipt, v2_guard_commit, floor)
    report = first_qualification(dimensions, outside, number(floor))
    vm = row["creation"]["vm"]
    supply, limits = vm["generic_guest"]["supply"], vm["resource_limits"]
    targets = supply["targets"]
    old = vector(limits["huge_pools"])
    first = targets[0]["huge_pools"]
    if "huge_pool_ceiling" in supply:
        require(vector(supply["huge_pool_ceiling"]) == peak and limits["huge_pools"] == first,
                "inconsistent previously separated source")
    else:
        require(old == peak, "legacy envelope would be lowered or expanded")
        supply["huge_pool_ceiling"] = encode_pools(peak)
        limits["huge_pools"] = first
    return report


def automatic_variant(row, receipt, commit, floor, flavor, capacity, normal, minimum, outside_total):
    """Inspect the full source without qualifying it, then size only the opt-in copy."""
    origin, dimensions, ceiling, outside = inspect_shape(row, receipt, commit, floor)
    source = row["creation"]
    vm = source["vm"]
    supply = vm["generic_guest"]["supply"]
    policy = supply["automatic"]["targets"]
    budget = source["budget"]
    original_max = number(origin["max_buffers"])
    require(row["default_flavor"] is False and len(dimensions) >= 2 and
            vm["resource_limits"]["huge_pools"] == supply["targets"][0]["huge_pools"] and
            vector(supply["huge_pool_ceiling"]) == ceiling, "exact non-default source required")
    require(number(budget["maximum_buffer_bytes"]) == original_max * 8192 and
            number(budget["bootstrap_buffer_bytes"]) == number(origin["startup_buffers"]) * 8192 and
            origin["element_bytes"][1] == 8192, "inconsistent original buffer budget")
    require(number(capacity) == max(number(t["buffers"]) for t in policy) < original_max and
            all(number(t["buffers"]) >= number(origin["startup_buffers"]) for t in policy),
            "new maximum must equal the existing automatic peak below the source maximum")
    manual = array_pages(origin, original_max, ceiling)
    require(all(dimensions[-1][2][k] >= n for k, n in manual.items()), "source maximum not covered")
    minimum, normal = number(minimum), number(normal)
    require(normal > minimum and normal >= dimensions[0][1] and normal % (64 << 10) == 0,
            "normal limit must cover measured minimum and retain the original startup budget")
    require(outside >= number(outside_total), "outside_budget_below_proof")
    for size, limit, pools in dimensions:
        require(limit >= minimum and limit + outside + sum(k * 1024 * n for k, n in pools.items()) <= size,
                "invalid original target budget")
    # The larger source may fail first qualification. Never certify it as a side effect.
    try:
        first_qualification(dimensions, outside, number(floor))
        original_check = "budget-only"
    except ValueError as exc:
        if not str(exc).startswith(("target_budget_above_usable_memory:", "transition_peak_above_usable_memory:")):
            raise
        original_check = str(exc)

    new = deepcopy(row)
    c = new["creation"]
    c["flavor_id"] = flavor
    c["budget"]["maximum_buffer_bytes"] = number(capacity) * 8192
    vm = c["vm"]
    g = vm["generic_guest"]
    native, = [t["policy"] for t in g["policy_templates"]["templates"] if t["asset"] == "dsga-native-birth.json"]
    native["max_buffers"] = number(capacity)
    s = g["supply"]
    peak = dict.fromkeys(ceiling, 0)
    for target, auto in zip(s["targets"], policy):
        needed = array_pages(native, auto["buffers"], peak)
        for k in peak:
            peak[k] = max(peak[k], needed[k])
        target["huge_pools"] = encode_pools(needed)
        target["normal_memory_max_bytes"] = str(normal)
    vm["resource_limits"]["memory_max_bytes"] = str(normal)
    vm["resource_limits"]["huge_pools"] = encode_pools(array_pages(native, native["startup_buffers"], peak))
    s["huge_pool_ceiling"] = encode_pools(peak)
    return new, original_check


def generate(raw, digest, proof, proof_digest, v2_guard_commit, floor, *, auto_flavor=None,
             auto_max_buffers=None, auto_normal_bytes=None, minimum_normal_bytes=None, outside_total_bytes=None):
    catalog = pinned(raw, digest)
    receipts = pinned(proof, proof_digest)["rows"]
    require(catalog["protocol_version"] == 3, "expected version 3 catalog")
    report, additions = [], []
    options = (auto_max_buffers, auto_normal_bytes, minimum_normal_bytes, outside_total_bytes)
    rows = catalog["releases"]
    if auto_flavor is not None:
        require(len(auto_flavor) <= 48 and re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", auto_flavor)
                and all(r["creation"].get("flavor_id") != auto_flavor for r in rows),
                "distinct valid automatic flavor required")
        require(all(v is not None for v in options), "automatic flavor requires all measured limits")
    else:
        require(all(v is None for v in options), "missing automatic flavor ID")
    for row in rows:
        c = row["creation"]
        if c.get("flavor_id") != "guest-hugetlb":
            continue
        receipt, = [r for r in receipts if r["image"] == c["image"]]
        details = {}
        if auto_flavor is not None:
            row, original = automatic_variant(row, receipt, v2_guard_commit, floor, auto_flavor, *options)
            additions.append(row)
            details = dict(flavor=auto_flavor, maximumBuffers=number(auto_max_buffers),
                           retainedSourceBudget=original)
        budgets, peaks = project(row, receipt, v2_guard_commit, number(floor))
        report.append(dict(postgres=c["postgres_version"], targets=budgets, transitions=peaks, **details))
    require(len(rows) + len(additions) <= 32, "catalog exceeds release limit")
    rows.extend(additions)
    require(report, "no Guest HugeTLB release")
    return (json.dumps(catalog, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode(), report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--receipts", required=True, type=Path)
    parser.add_argument("--receipts-sha256", required=True)
    parser.add_argument("--v2-guard-commit", required=True, help="independently reviewed source-v2 Guard commit")
    parser.add_argument("--low-memtotal-floor", required=True,
                        help="observed minimum Guest usable bytes for all initial targets and transitions")
    parser.add_argument("--auto-flavor", help="append a separate non-default automatic flavor")
    parser.add_argument("--auto-max-buffers",
                        help="required with --auto-flavor, equal to the existing automatic peak below the source maximum")
    parser.add_argument("--auto-normal-bytes",
                        help="required with --auto-flavor, 64 KiB aligned per-target limit above the measured minimum and at least the startup limit")
    parser.add_argument("--minimum-normal-bytes", help="observed qualification minimum")
    parser.add_argument("--outside-total-bytes", help="observed qualification outside commitment")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    data, checks = generate(args.catalog.read_bytes(), args.sha256, args.receipts.read_bytes(),
                            args.receipts_sha256, args.v2_guard_commit, args.low_memtotal_floor,
                            auto_flavor=args.auto_flavor, auto_max_buffers=args.auto_max_buffers,
                            auto_normal_bytes=args.auto_normal_bytes, minimum_normal_bytes=args.minimum_normal_bytes,
                            outside_total_bytes=args.outside_total_bytes)
    with args.out.open("xb") as out:
        out.write(data)
    print(json.dumps(dict(sha256=hashlib.sha256(data).hexdigest(), releases=checks)))
