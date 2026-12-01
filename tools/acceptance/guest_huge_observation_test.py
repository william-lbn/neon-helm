import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from guest_huge_observation import GuestHugeCycle, audit, guest_sample


def hstate(size,pages,charged):
    limit = size*1024*pages
    return {"page_size_kb":str(size),"pool_pages":str(pages),"current_bytes":str(size*1024*charged),"max_bytes":str(limit),
            "reserved_max_bytes":str(limit),"reserved_current_bytes":"0","free_pages":str(pages-charged),"reserved_pages":"0",
            "surplus_pages":"0","migration":dict(protocol_version=1,**{k:"0" for k in ("overcommit","admitted","blocked","inflight","returned","outside_pool","anomalies")})}


def view(pages,charged):
    identity = {"vm_uid":"vm1","compute_instance_id":"compute1","guest_boot_id":"boot1","cgroup_device":"28","cgroup_inode":"115"}
    birth = {"protocol_version":1,"identity":identity,"postmaster_pid":7,"postmaster_start_ticks":"175"}
    raw = {"protocol_version":1,"policy_sha256":"a"*64,"cgroup_device":"28","cgroup_inode":"115","postgres_gid":1000,
           "pools":[hstate(2048,pages,charged),hstate(1048576,0,0)]}
    return {"identity":identity,"birth":birth,"actual":{"identity":identity,"huge_array_pools":raw}}


def release():
    return {"creation":{"flavor_id":"guest-hugetlb","vm":{"generic_guest":{
        "policy_templates":{"guest_page_pool":{"normal_memory_excludes_hugetlb":True},"templates":[{"asset":"dsga-native-birth.json",
            "policy":{"array_provider":{"kind":"hugetlb","page_bytes":[2<<20]*4,"hugetlb_shm_group_gid":1000}}}]},
        "supply":{"protocol_version":2,"targets":[{"huge_pools":[{"page_size_kb":"2048","pages":str(n)},{"page_size_kb":"1048576","pages":"0"}]} for n in (4,35)]}}}}}


class ObservationTest(unittest.TestCase):
    def test_root_fields_remain_unknown_when_missing(self):
        v = view(4,4)
        raw = v["actual"].pop("huge_array_pools")
        self.assertEqual(guest_sample(v)["quality"],"unknown")
        v["actual"]["huge_array_pools"] = raw
        self.assertEqual(guest_sample(v)["arrayRegistry"]["quality"],"unknown")
        del raw["pools"][0]["migration"]
        self.assertEqual(guest_sample(v)["quality"],"unknown")

    def test_registry_requires_same_birth_and_original_physical_view(self):
        v = view(4,4)
        raw = v["actual"]["huge_array_pools"]
        root = {"birth":v["birth"],"actual":raw,"pg_boot_id":"90","mapping_generation":"2","array_registry_sha256":"b"*64,
                "root_record_sha256":"c"*64,"native_policy_sha256":"a"*64}
        v["guest_qualification"] = {"identity":v["identity"],"guest_huge_root":root}
        self.assertEqual(guest_sample(v)["arrayRegistry"]["mappingGeneration"],"2")
        root["actual"] = copy.deepcopy(raw)
        root["actual"]["cgroup_inode"] = "130"
        with self.assertRaises(ValueError):
            guest_sample(v)

    def test_uncharged_higher_budget_never_proves_growth(self):
        cycle = GuestHugeCycle(release())
        cycle.observe(guest_sample(view(4,4)))
        cycle.observe(guest_sample(view(35,4)))
        cycle.observe({"quality":"unknown"})
        self.assertEqual(cycle.status,"awaiting_growth")
        for size,current in ((35,11),(4,4),(35,11),(4,4)):
            cycle.observe(guest_sample(view(size,current)))
        self.assertEqual(cycle.status,"completed")
        self.assertEqual(cycle.phases,["low","growth","shrink","regrowth","final_return"])
        self.assertEqual(cycle.report()["hostPhysicalRelease"],"unknown")

    def test_rejects_new_pid_or_broken_kernel_migration(self):
        cycle = GuestHugeCycle(release())
        cycle.observe(guest_sample(view(4,4)))
        changed = view(35,11)
        changed["birth"]["postmaster_start_ticks"] = "500"
        with self.assertRaises(ValueError):
            cycle.observe(guest_sample(changed))
        bad = view(35,11)
        bad["actual"]["huge_array_pools"]["pools"][0]["migration"]["returned"]="1"
        with self.assertRaises(ValueError):
            guest_sample(bad)

    def test_replay_free_audit_binds_case_and_preserves_unknown_samples(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            selected = release()
            selected["region"] = "west"
            selected["creation"]["postgres_version"] = 17
            raw = json.dumps(selected,sort_keys=True,separators=(",",":")).encode()
            (case/"selected-runtime.private.json").write_bytes(raw)
            business = {"runtimeReleaseSHA256":hashlib.sha256(raw).hexdigest(),"flavorID":"guest-hugetlb","operationID":"op_1234"}
            (case/"receipt.json").write_text(json.dumps(business))
            request = {"postgres_version":17,"region_id":"west","flavor_id":"guest-hugetlb"}
            (case/"creation-intent.private.json").write_text(json.dumps({"request":request}))
            samples = [(4,4),None,(35,11),(4,4),(35,11),(4,4)]
            lines = []
            for i,values in enumerate(samples):
                row = {"instance":{"vm_uid":"vm1","compute_instance_id":"compute1","pg_boot_id":"90"},
                       "at":f"2026-12-02T00:00:0{i}+00:00","ownerEpoch":"1","actual":{"guest_mem_total_bytes":"600000","memory_max_bytes":"20000"}}
                if values:
                    row["guestHuge"] = guest_sample(view(*values))
                lines.append(json.dumps(row))
            log = case/"root-observations.jsonl"
            log.write_text("\n".join(lines)+"\n")
            result = audit(case,[log],"vm1")
            self.assertEqual(result["status"],"observed")
            self.assertEqual(result["unknownSamplesByReason"],{"original_guest_hugetlb_observation_absent":1})
            self.assertEqual(result["creationOperation"],"op_1234")
            with self.assertRaises(ValueError):
                audit(case,[log],"different-vm")
