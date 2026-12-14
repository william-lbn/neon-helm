"""Synthetic, offline checks for Guest HugeTLB release generation."""
from hashlib import sha256
import json
import unittest

from standard_guest_huge_pool import generate


def pools(small, large):
    return [dict(page_size_kb=str(k), pages=str(n)) for k, n in ((2048, small), (1048576, large))]


def digest(raw):
    return sha256(raw).hexdigest()


class GuestPools(unittest.TestCase):
    def setUp(self):
        self.low = 4 << 30
        self.floor = self.low - (64 << 20)
        self.receipt = dict(image="guest@sha256:" + "a"*64, status="PUBLISHED_VERIFIED", postgresMajor=17,
                            commit="b"*40, guardSHA256="c"*64, nativeBirthSHA256="d"*64)
        self.limits = dict(memory_max_bytes=str(1 << 30), outside_upper_bytes=str(1 << 30), huge_pools=pools(8, 1))
        self.targets = [dict(vm_memory_bytes=str(size), normal_memory_max_bytes=str(1 << 30), huge_pools=h)
                        for size, h in ((self.low, pools(4, 1)), (2*self.low, pools(8, 0)))]
        self.supply = dict(protocol_version=2, qualified_birth_version=1, targets=self.targets,
                           automatic=dict(targets=[dict(vmMemoryBytes=t["vm_memory_bytes"], buffers=n)
                                                   for t, n in zip(self.targets, (256, 1024))]))
        pool = dict(protocol_version=1, kind="hugetlb", early_pool="zero", final_pool="original-source-limits",
                    phase="root-bootstrap-before-pg", normal_memory_excludes_hugetlb=True)
        native = dict(protocol_version=2, pg_major=17, element_bytes=[64, 8192, 16, 20], startup_buffers=256,
                      max_buffers=1024, build_manifest_sha256="d"*64,
                      array_provider=dict(protocol_version=1, kind="hugetlb", page_bytes=[2 << 20]*4,
                                          main_shared_provider="normal"))
        templates = dict(protocol_version=2, guest_page_pool=pool,
                         templates=[dict(asset="dsga-native-birth.json", policy=native)])
        guest = dict(protocol_version=2, supply=self.supply, policy_templates=templates)
        creation = dict(postgres_version=17, flavor_id="guest-hugetlb", image=self.receipt["image"],
                        native_bootstrap_version=3, budget=dict(minimum_guest_memory_bytes=self.low),
                        vm=dict(resource_limits=self.limits, generic_guest=guest))
        self.doc = dict(protocol_version=3, releases=[dict(creation=dict(flavor_id="standard")),
                        dict(creation=creation, bounds=dict(min_memory_mib=4096, max_memory_mib=8192))])

    def render(self, raw=None):
        raw = raw or json.dumps(self.doc).encode()
        proof = json.dumps(dict(rows=[self.receipt])).encode()
        return generate(raw, digest(raw), proof, digest(proof), "b"*40, self.floor)

    def test_independent_hstate_peaks_and_idempotence(self):
        raw, report = self.render()
        self.assertEqual(self.render(raw), (raw, report))
        self.assertEqual([r["basis"] for r in report[0]["targets"]], ["supplied-low-floor", "nominal-only"])
        self.assertEqual(self.limits["huge_pools"], pools(8, 1))
        self.limits["huge_pools"] = pools(4, 1)
        self.supply["huge_pool_ceiling"] = pools(8, 1)
        self.assertEqual(json.loads(raw), self.doc)

    def test_existing_ceiling(self):
        self.supply["huge_pool_ceiling"] = pools(8, 1)
        with self.assertRaises(ValueError):
            self.render()
        self.limits["huge_pools"] = pools(4, 1)
        self.supply["huge_pool_ceiling"] = pools(8, 0)
        with self.assertRaises(ValueError):
            self.render()

    def test_floor_and_nominal_target(self):
        self.floor = 3 << 30
        with self.assertRaises(ValueError):
            self.render()
        self.floor += 8 << 20
        self.render()
        self.targets[-1]["normal_memory_max_bytes"] = str(7 << 30)
        with self.assertRaises(ValueError):
            self.render()

    def test_untrusted_input(self):
        with self.assertRaises(ValueError):
            generate(b"{}", "0"*64, b"{}", "0"*64, "b"*40, self.floor)
        with self.assertRaises(ValueError):
            self.render(b'{"x":0,"x":1}')
        self.receipt["commit"] = "e"*40
        with self.assertRaises(ValueError):
            self.render()
        self.receipt["commit"] = "b"*40
        self.supply["qualified_birth_version"] = True
        with self.assertRaises(ValueError):
            self.render()

    def test_refuse_legacy_budget_change(self):
        for pages in (7, 9):
            self.limits["huge_pools"] = pools(pages, 1)
            with self.assertRaises(ValueError):
                self.render()

    def test_invalid_vectors(self):
        for bad in (pools(4, 1)[::-1], pools(4, 1)[:1], pools(3, 1), pools("04", 1), pools(1 << 60, 1)):
            self.targets[0]["huge_pools"] = bad
            with self.assertRaises(ValueError):
                self.render()


if __name__ == "__main__":
    unittest.main()
