"""Read the B3 Root's original per-hstate facts for a single PG process."""
import re
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path


def uint(value):
    if not isinstance(value, str) or not re.fullmatch(r"0|[1-9][0-9]{0,19}", value) or int(value) >= 1 << 64:
        raise ValueError("Invalid original unsigned resource observation")
    return int(value)


def digest(value):
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{64}", value))


def guest_sample(view):
    actual = view["actual"]
    raw = actual.get("huge_array_pools")
    if raw is None:
        unavailable = view.get("guest_qualification_unavailable") or {}
        return {"quality":"unknown","reason":unavailable.get("reason","original_guest_hugetlb_observation_absent")}
    identity = view["identity"]
    birth = view.get("birth") or {}
    if (raw.get("protocol_version") != 1 or not digest(raw.get("policy_sha256")) or
            raw["cgroup_device"] != identity["cgroup_device"] or raw["cgroup_inode"] != identity["cgroup_inode"] or
            uint(raw["cgroup_device"]) == 0 or uint(raw["cgroup_inode"]) == 0 or actual["identity"] != identity or
            birth.get("identity") != identity or birth.get("postmaster_pid", 0) <= 1 or uint(birth["postmaster_start_ticks"]) == 0 or
            type(raw.get("postgres_gid")) is not int or raw["postgres_gid"] <= 0):
        raise ValueError("Original B3 Root cgroup, birth, policy and actual identities differ")
    previous = 0
    if not raw.get("pools"):
        raise ValueError("Missing original Guest hstate vector")
    for p in raw["pools"]:
        size = uint(p["page_size_kb"])
        count, free, reserved = (uint(p[k]) for k in ("pool_pages","free_pages","reserved_pages"))
        cap, charged, reserved_cap, reserved_charge = (uint(p[k]) for k in ("max_bytes","current_bytes","reserved_max_bytes","reserved_current_bytes"))
        if (size <= previous or reserved > free or free > count or uint(p["surplus_pages"]) != 0 or
                cap != count*size*1024 or reserved_cap != cap or charged > cap or reserved_charge > cap or
                charged % (size*1024) or reserved_charge % (size*1024)):
            raise ValueError("Invalid original Guest cgroup or whole-pool readback")
        migration = p.get("migration") or {}
        if migration.get("protocol_version") != 1:
            return {"quality":"unknown","reason":"original_kernel_migration_hstate_observation_absent"}
        for key in ("overcommit","admitted","blocked","inflight","returned","outside_pool","anomalies"):
            uint(migration[key])
        if (uint(migration["returned"]) > uint(migration["admitted"]) or
                uint(migration["admitted"])-uint(migration["returned"]) != uint(migration["inflight"]) or
                uint(migration["inflight"]) > count-free):
            raise ValueError("Original HugeTLB migration counters do not reconcile")
        previous = size
    signature = view.get("guest_qualification") or {}
    root = signature.get("guest_huge_root") or {}
    idle = view.get("guest_huge_readback") or {}
    witness = {"quality":"unknown","reason":"original_pg_array_registry_observation_absent"}
    if root:
        if signature.get("identity") != identity or root["birth"] != birth or root["actual"] != raw:
            raise ValueError("Original Guest qualification differs from the physical Root observation")
        witness = {"quality":"actual","source":"root-guest-qualification","pgBootID":root["pg_boot_id"],
                   "mappingGeneration":root["mapping_generation"],"arrayRegistrySHA256":root["array_registry_sha256"],
                   "rootRecordSHA256":root["root_record_sha256"],"nativePolicySHA256":root["native_policy_sha256"]}
    elif idle:
        if idle.get("identity") != identity or idle.get("birth") != birth or (idle.get("actual") or {}).get("huge_array_pools") != raw:
            raise ValueError("Original Guest idle readback and physical Root observation differ")
        witness = {"quality":"actual","source":"root-guest-idle-readback","pgBootID":idle["pg_boot_id"],
                   "mappingGeneration":idle["array_mapping_generation"],"arrayRegistrySHA256":idle["array_registry_sha256"],
                   "rootRecordSHA256":idle["root_record_sha256"],"nativePolicySHA256":idle["native_policy_sha256"]}
    if witness["quality"] == "actual" and (not all(digest(witness[k]) for k in ("arrayRegistrySHA256","rootRecordSHA256","nativePolicySHA256")) or
            witness["nativePolicySHA256"] != raw["policy_sha256"] or uint(witness["pgBootID"]) == 0 or uint(witness["mappingGeneration"]) == 0):
        raise ValueError("Incomplete original PG array registry witness")
    return {"quality":"actual","source":"root-cgroupfs-and-guest-kernel-hstates","identity":identity,"arrayRegistry":witness,
            "postmasterPID":birth["postmaster_pid"],"postmasterStartTicks":birth["postmaster_start_ticks"],
            "postgresGID":raw["postgres_gid"],"policySHA256":raw["policy_sha256"],"pools":raw["pools"]}


class GuestHugeCycle:
    def __init__(self, release):
        generic = release["creation"]["vm"]["generic_guest"]
        if release["creation"].get("flavor_id") != "guest-hugetlb" or generic["supply"]["protocol_version"] != 2:
            raise ValueError("Selected original B3 release required")
        native = next(i["policy"] for i in generic["policy_templates"]["templates"] if i["asset"] == "dsga-native-birth.json")
        provider = native["array_provider"]
        granules = provider["page_bytes"]
        if provider["kind"] != "hugetlb" or len(granules) != 4 or len(set(granules)) != 1:
            raise ValueError("Original four-array HugeTLB provider required")
        self.size = granules[0] // 1024
        self.gid = provider["hugetlb_shm_group_gid"]
        self.normal_excludes_huge = generic["policy_templates"]["guest_page_pool"]["normal_memory_excludes_hugetlb"]
        targets = generic["supply"]["targets"]
        self.low = [(uint(p["page_size_kb"]),uint(p["pages"])) for p in targets[0]["huge_pools"]]
        self.high = [(uint(p["page_size_kb"]),uint(p["pages"])) for p in targets[-1]["huge_pools"]]
        if (self.normal_excludes_huge is not True or [size for size,_ in self.low] != [size for size,_ in self.high] or
                self.size not in dict(self.low) or dict(self.low)[self.size] >= dict(self.high)[self.size]):
            raise ValueError("Expected independent growing Guest whole-pool release targets")
        self.identity = self.baseline = self.peak = None
        self.phases = []
        self.status = "awaiting_low"

    def observe(self, sample):
        if sample.get("quality") != "actual":
            return
        identity = (sample["identity"],sample["postmasterPID"],sample["postmasterStartTicks"],sample["policySHA256"])
        if sample["postgresGID"] != self.gid or self.identity is not None and self.identity != identity:
            raise ValueError("Original PG/cgroup/Guest policy changed during B3 observation")
        self.identity = identity
        states = [(uint(p["page_size_kb"]),uint(p["pool_pages"])) for p in sample["pools"]]
        if [size for size,_ in states] != [size for size,_ in self.low]:
            raise ValueError("Original Guest hstate sizes changed")
        if any(uint(p["migration"][k]) for p in sample["pools"] for k in ("overcommit","outside_pool","anomalies")):
            raise ValueError("Original kernel recorded outside-pool or anomalous HugeTLB behavior")
        array_pool = next(p for p in sample["pools"] if uint(p["page_size_kb"]) == self.size)
        charged = uint(array_pool["current_bytes"])
        if self.status == "awaiting_low" and states == self.low and charged:
            self.baseline = self.peak = charged
            self.phases.append("low")
            self.status = "awaiting_growth"
        elif self.status in ("awaiting_growth","awaiting_regrowth") and states == self.high and charged > self.baseline:
            self.peak = max(self.peak,charged)
            self.phases.append("growth" if self.status == "awaiting_growth" else "regrowth")
            self.status = "awaiting_shrink" if self.status == "awaiting_growth" else "awaiting_final_return"
        elif self.status in ("awaiting_shrink","awaiting_final_return") and states == self.low and 0 < charged <= self.baseline:
            self.phases.append("shrink" if self.status == "awaiting_shrink" else "final_return")
            self.status = "awaiting_regrowth" if self.status == "awaiting_shrink" else "completed"

    def report(self):
        return {"guestHugePoolAndCgroupCycle":self.status,"observedPhases":self.phases,"initialCgroupCurrentBytes":self.baseline,
                "peakCgroupCurrentBytes":self.peak,"pageSizeKB":self.size,"hostPhysicalRelease":"unknown"}


def audit(case, files, vm_uid):
    release = json.loads((case/"selected-runtime.private.json").read_bytes())
    business = json.loads((case/"receipt.json").read_bytes())
    intent = json.loads((case/"creation-intent.private.json").read_bytes())["request"]
    canonical = json.dumps(release,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    if (hashlib.sha256(canonical).hexdigest() != business["runtimeReleaseSHA256"] or
            release["creation"]["flavor_id"] != business["flavorID"] or business["flavorID"] != intent["flavor_id"] or
            release["creation"]["postgres_version"] != intent["postgres_version"] or release["region"] != intent["region_id"]):
        raise ValueError("Original creation receipt, public request and frozen B3 release differ")
    cycle = GuestHugeCycle(release)
    originals, phases, unknown = [], [], {}
    count = 0
    previous = first = instance = None
    for path in files:
        if path.stat().st_size > 32<<20:
            raise ValueError("Original Root observation file exceeds the case bound")
        sha = hashlib.sha256()
        with path.open("rb") as stream:
            for line in stream:
                count += 1
                if len(line) > 128<<10 or count > 3600:
                    raise ValueError("Original Root observation exceeds the case bound")
                sha.update(line)
                row = json.loads(line)
                current = datetime.datetime.fromisoformat(row["at"])
                if current.tzinfo is None or previous is not None and current <= previous:
                    raise ValueError("Original observation time window is unordered")
                if row["instance"]["vm_uid"] != vm_uid or instance is not None and row["instance"] != instance:
                    raise ValueError("Original model VM, Compute or PG identity changed")
                first = first or row["at"]
                previous, instance = current, row["instance"]
                sample = row.get("guestHuge",{"quality":"unknown","reason":"original_guest_hugetlb_observation_absent"})
                if sample.get("quality") != "actual":
                    reason = sample.get("reason","original_guest_hugetlb_observation_absent")
                    unknown[reason] = unknown.get(reason,0)+1
                    continue
                if sample["identity"]["vm_uid"] != vm_uid or sample["identity"]["compute_instance_id"] != instance["compute_instance_id"]:
                    raise ValueError("Root cgroup and Owner instance differ")
                witness = sample.get("arrayRegistry") or {"quality":"unknown","reason":"original_pg_array_registry_observation_absent"}
                if witness["quality"] == "actual" and witness["pgBootID"] != instance["pg_boot_id"]:
                    raise ValueError("Original PG boot differs from the array registry")
                old = cycle.status
                cycle.observe(sample)
                if cycle.status != old:
                    phases.append({"phase":cycle.phases[-1],"at":row["at"],"sample":count,"ownerEpoch":row["ownerEpoch"],
                                   "actualGuestMemTotalBytes":row["actual"]["guest_mem_total_bytes"],
                                   "actualNormalMemoryMaxBytes":row["actual"]["memory_max_bytes"],"hstates":sample["pools"],"arrayRegistry":witness})
        originals.append(sha.hexdigest())
    return {**cycle.report(),"source":"original-root-observations","status":"observed" if cycle.status=="completed" else "incomplete",
            "samples":count,"unknownSamplesByReason":unknown,"instance":instance,"firstObservedAt":first,
            "lastObservedAt":previous.isoformat() if previous else None,"changes":phases,"inputSHA256":originals,
            "releaseSHA256":business["runtimeReleaseSHA256"],"creationOperation":business["operationID"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Verify four original B3 Guest pool and cgroup changes from the existing Root observer.")
    parser.add_argument("--case",type=Path,required=True)
    parser.add_argument("--vm-uid",required=True)
    parser.add_argument("--observations",type=Path,nargs="+",required=True)
    parser.add_argument("--output",type=Path,required=True)
    args = parser.parse_args()
    os.umask(0o077)
    result = audit(args.case,args.observations,args.vm_uid)
    with args.output.open("x") as output:
        json.dump(result,output,sort_keys=True,indent=2)
        output.write("\n")
    print(json.dumps({"status":result["status"],"observedPhases":result["observedPhases"],"samples":result["samples"]}))
    raise SystemExit(0 if result["status"]=="observed" else 1)
