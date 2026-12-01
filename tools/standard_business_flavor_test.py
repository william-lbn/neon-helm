import unittest

from standard_business_flavor import catalog_release, check_guest_images, public_runtime, release_sha256


def release(pg, region, flavor, default):
    return {"region":region,"default_flavor":default,"creation":{"postgres_version":pg,"flavor_id":flavor,"image":"disk-"+flavor,
            "vm":{"runner_image":"runner-"+flavor,"kernel_image":"kernel-"+flavor}}}


class BusinessFlavorTest(unittest.TestCase):
    def test_capabilities_do_not_fall_back_to_default_for_explicit_flavor(self):
        default = {"region_id":"west","postgres_version":17,"create_enabled":True}
        huge = {**default,"flavor_id":"guest-hugetlb"}
        caps = {"postgres_runtimes":[default],"compute_flavors":[{**default,"flavor_id":"standard"},huge]}
        self.assertEqual(public_runtime(caps,17,""),default)
        self.assertEqual(public_runtime(caps,17,"guest-hugetlb"),huge)
        with self.assertRaises(ValueError):
            public_runtime(caps,18,"guest-hugetlb")
        with self.assertRaises(ValueError):
            public_runtime(caps,17,"GUEST")
        caps["compute_flavors"].append({**huge,"region_id":"east"})
        with self.assertRaises(ValueError):
            public_runtime(caps,17,"guest-hugetlb")
        self.assertEqual(public_runtime(caps,17,"guest-hugetlb","east")["region_id"],"east")

    def test_original_public_intent_selects_its_major_region_and_flavor(self):
        for major in (17,18):
            old = release(major,"west","standard",True)
            huge = release(major,"west","guest-hugetlb",False)
            catalog = {"releases":[release(35-major,"west","standard",True),release(major,"east","guest-hugetlb",False),huge,old]}
            original = {"postgres_version":major,"region_id":"west"}
            self.assertIs(catalog_release(catalog,original),old)
            self.assertIs(catalog_release(catalog,{**original,"flavor_id":"guest-hugetlb"}),huge)
            with self.assertRaises(ValueError):
                catalog_release(catalog,{**original,"flavor_id":"unknown"})
            self.assertNotEqual(release_sha256(old),release_sha256(huge))
            catalog["releases"].append(huge)
            with self.assertRaises(ValueError):
                catalog_release(catalog,{**original,"flavor_id":"guest-hugetlb"})

    def test_original_vm_must_match_selected_images(self):
        row = release(18,"west","guest-hugetlb",False)
        creation = row["creation"]
        spec = {"runnerImage":creation["vm"]["runner_image"],"guest":{"kernelImage":creation["vm"]["kernel_image"],
                "rootDisk":{"image":creation["image"]}}}
        check_guest_images({"spec":spec},row)
        spec["guest"]["rootDisk"]["image"] = "disk-standard"
        with self.assertRaises(ValueError):
            check_guest_images({"spec":spec},row)
