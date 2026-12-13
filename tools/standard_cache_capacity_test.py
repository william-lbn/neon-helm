"""固定内存缓存切换预算的增量测试。"""
import hashlib
import json
import unittest

from standard_cache_capacity import generate, plan


def creation():
    split = dict(private_memory_max_bytes="268435456", initial_arrays_memory_max_bytes="268435456",
                 private_base_floor_bytes="268435456")
    native = dict(pg_major=17, element_bytes=[64, 8192, 16, 20], page_bytes=4096,
                  startup_buffers=256, max_buffers=8192, array_helper_reserve_bytes="68157440")
    policies = [{"asset": key, "policy": policy} for key, policy in
                [("dsga-normal-split.json", split), ("dsga-native-birth.json", native)]]
    targets = [dict(id=name, vm_memory_bytes="7516192768", buffers=b, lfc_limit_bytes=str(lfc << 20))
               for name, b, lfc in [("cold", 256, 0), ("file", 512, 32), ("both", 2048, 32)]]
    config = dict(protocol_version=1, targets=targets, transitions=[{"from": "cold", "to": "file"}])
    supply = dict(targets=[dict(vm_memory_bytes="7516192768", normal_memory_max_bytes="1077411840")],
                  cache_allocation=config)
    return dict(postgres_version=17,
                vm=dict(generic_guest=dict(supply=supply, policy_templates=dict(templates=policies)),
                        resource_limits=dict(memory_max_bytes="1077411840", outside_upper_bytes="6278873088",
                                             huge_pools=[dict(pages="0")])))


class CapacityTest(unittest.TestCase):
    def test_cold_keeps_old_array_cap(self):
        c = creation()
        self.assertEqual(plan(c), 1110966272)
        c["vm"]["generic_guest"]["supply"]["cache_allocation"]["transitions"][0]["from"] = "both"
        self.assertEqual(plan(c), 1077411840)

    def test_no_double_payment(self):
        c = creation()
        c["vm"]["generic_guest"]["policy_templates"]["templates"][0]["policy"]["private_base_floor_bytes"] = "234881024"
        self.assertEqual(plan(c), 1077411840)

    def test_configuration(self):
        for value in (True, "1.0", "0001", -1, 1 << 64):
            with self.subTest(value=value), self.assertRaises(ValueError):
                c = creation()
                c["vm"]["generic_guest"]["supply"]["cache_allocation"]["targets"][1]["lfc_limit_bytes"] = value
                plan(c)

    def test_unknown_and_oversized_fail_closed(self):
        for mutation in ("geometry", "version", "edge", "outside", "alignment"):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                c = creation()
                g = c["vm"]["generic_guest"]
                if mutation == "version":
                    c["postgres_version"] = 18
                elif mutation == "edge":
                    g["supply"]["cache_allocation"]["transitions"][0]["from"] = "unknown"
                elif mutation == "outside":
                    c["vm"]["resource_limits"]["outside_upper_bytes"] = "7000000000"
                elif mutation == "geometry":
                    g["policy_templates"]["templates"][1]["policy"]["element_bytes"].pop()
                else:
                    g["supply"]["targets"][0]["normal_memory_max_bytes"] = "1077411841"
                plan(c)

    def test_locked_input_only(self):
        rows = [{"creation": creation(), "bounds": dict(min_memory_mib=7168, max_memory_mib=7168)}]
        raw = json.dumps(dict(releases=rows)).encode()
        digest = hashlib.sha256(raw).hexdigest()
        candidate = generate(raw, digest)
        self.assertEqual(candidate, generate(raw, digest))
        with self.assertRaises(ValueError):
            generate(candidate, digest)


if __name__ == "__main__":
    unittest.main()
