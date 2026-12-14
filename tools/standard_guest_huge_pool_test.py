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

    def render(self, raw=None, **options):
        raw = raw or json.dumps(self.doc).encode()
        proof = json.dumps(dict(rows=[self.receipt])).encode()
        return generate(raw, digest(raw), proof, digest(proof), "b"*40, self.floor, **options)

    def test_independent_hstate_peaks_and_idempotence(self):
        raw, report = self.render()
        self.assertEqual(self.render(raw), (raw, report))
        self.assertEqual([r["basis"] for r in report[0]["targets"]], ["supplied-low-floor"] * 2)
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

    def test_low_and_high_targets_share_floor(self):
        self.floor = 3 << 30
        with self.assertRaises(ValueError):
            self.render()
        self.floor += 16 << 20
        self.render()
        self.targets[-1]["normal_memory_max_bytes"] = str(3 << 30)
        with self.assertRaisesRegex(ValueError, "target_budget_above_usable_memory"):
            self.render()

    def test_transition_exact_and_one_byte_below(self):
        self.floor = (3 << 30) + (16 << 20)
        _, report = self.render()
        peak, = report[0]["transitions"]
        self.assertEqual(peak["spareBytes"], 0)
        self.assertEqual(peak["requiredBytes"], self.floor)
        self.floor -= 1
        with self.assertRaisesRegex(ValueError, "transition_peak_above_usable_memory.*deficitBytes=1$"):
            self.render()

    def test_nonadjacent_transition(self):
        # The intermediate target fits either endpoint independently.
        self.targets.insert(1, dict(vm_memory_bytes=str(6 << 30),
                                    normal_memory_max_bytes=str(1 << 30), huge_pools=pools(4, 0)))
        self.supply["automatic"]["targets"].insert(1, dict(vmMemoryBytes=str(6 << 30), buffers=256))
        self.floor = (3 << 30) + (8 << 20)
        with self.assertRaisesRegex(ValueError, f"transition_peak_above_usable_memory.*{self.low}.*{2*self.low}"):
            self.render()

    def test_normal_peak_can_differ_from_hstate_peak(self):
        self.targets[-1]["normal_memory_max_bytes"] = str((1 << 30) + (32 << 20))
        self.floor = (3 << 30) + (16 << 20)
        with self.assertRaisesRegex(ValueError, "transition_peak_above_usable_memory.*deficitBytes=33554432"):
            self.render()

    def test_fixed_single_target_has_no_transition(self):
        self.targets.pop()
        self.supply["automatic"]["targets"].pop()
        self.doc["releases"][1]["bounds"]["max_memory_mib"] = 4096
        self.limits["huge_pools"] = pools(4, 1)
        _, report = self.render()
        self.assertEqual(report[0]["transitions"], [])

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


    def variant(self):
        row = self.doc["releases"][1]
        row["default_flavor"] = False
        c = row["creation"]
        c["budget"].update(bootstrap_buffer_bytes=256*8192, maximum_buffer_bytes=4096*8192)
        native = c["vm"]["generic_guest"]["policy_templates"]["templates"][0]["policy"]
        native["max_buffers"] = 4096
        self.targets[0]["huge_pools"] = self.limits["huge_pools"] = pools(4, 0)
        self.targets[1]["huge_pools"] = self.supply["huge_pool_ceiling"] = pools(19, 0)
        self.targets[1]["normal_memory_max_bytes"] = str(3 << 30)
        return dict(auto_flavor="huge-auto", auto_max_buffers=1024, auto_normal_bytes=1 << 30,
                    minimum_normal_bytes=(1 << 30)-4096, outside_total_bytes=1 << 30)

    def test_variant_preserves_source_and_reports_failed_source(self):
        args = self.variant()
        raw, reports = self.render(**args)
        doc = json.loads(raw)
        self.assertEqual(doc["releases"][:-1], self.doc["releases"])
        row = doc["releases"][-1]
        self.assertFalse(row["default_flavor"])
        c = row["creation"]
        self.assertEqual(c["flavor_id"], args["auto_flavor"])
        self.assertEqual(c["budget"]["maximum_buffer_bytes"], 1024*8192)
        guest = c["vm"]["generic_guest"]
        self.assertEqual(guest["policy_templates"]["templates"][0]["policy"]["max_buffers"], 1024)
        self.assertEqual(guest["supply"]["huge_pool_ceiling"], pools(7, 0))
        self.assertEqual(guest["supply"]["targets"][0]["huge_pools"], pools(4, 0))
        self.assertTrue(reports[0]["retainedSourceBudget"].startswith("target_budget_above_usable_memory"))
        self.assertEqual(reports[0]["transitions"][0]["requiredBytes"], (2 << 30) + (14 << 20))
        with self.assertRaises(ValueError):
            self.render(raw, **args)

    def test_variant_needs_explicit_capacity_and_valid_evidence(self):
        args = self.variant()
        for key, value in (("auto_flavor", "guest-hugetlb"), ("auto_flavor", "Bad_ID"),
                           ("auto_flavor", None), ("auto_max_buffers", 2048), ("auto_max_buffers", 512),
                           ("auto_normal_bytes", 1 << 29), ("minimum_normal_bytes", 1 << 30),
                           ("minimum_normal_bytes", None), ("outside_total_bytes", (1 << 30)+1)):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self.render(**{**args, key: value})

    def test_variant_rejects_invalid_manual_source(self):
        args = self.variant()
        self.targets[1]["huge_pools"] = self.supply["huge_pool_ceiling"] = pools(18, 0)
        with self.assertRaisesRegex(ValueError, "source maximum not covered"):
            self.render(**args)

    def test_variant_still_checks_conservative_floor(self):
        args = self.variant()
        self.floor = (2 << 30) + (14 << 20) - 1
        with self.assertRaisesRegex(ValueError, "deficitBytes=1"):
            self.render(**args)


if __name__ == "__main__":
    unittest.main()
