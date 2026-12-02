from copy import deepcopy
import json
from pathlib import Path
import unittest

from standard_guest_successor import key,native,portable_material_hash,project
from standard_control_upgrade import validate_catalog


class FourDiskUpgrade(unittest.TestCase):
    def setUp(self):
        # Source fixtures are assembled from the frozen product materials during the release check.
        self.path=Path(__file__).resolve().parents[1]/"profiles/standard-site/runtime-catalog-template.json"
        catalog=json.loads(self.path.read_bytes())
        from os import environ
        if "NEON_GUEST_TEST_CATALOG" in environ:
            catalog=json.loads(Path(environ["NEON_GUEST_TEST_CATALOG"]).read_bytes())
        if len(catalog["releases"])!=4:
            self.skipTest("Four release rows required in this checkout")
        self.catalog=catalog
        self.binding={"apiVersion":"neon-standard-guest-successor/v1","rows":{}}
        for i,row in enumerate(catalog["releases"],1):
            new=deepcopy(row);pin="sha256:"+str(i)*64
            new["creation"]["image"]=new["creation"]["image"].split("@")[0]+"@"+pin
            native(new)["build_manifest_sha256"]=str(i+4)*64
            self.binding["rows"][key(row)]={"originalMaterialSHA256":portable_material_hash(row),"materialSHA256":portable_material_hash(new),
                "originalManifest":row["creation"]["image"].split("@")[1],"manifest":pin,
                "originalNativeSHA256":native(row)["build_manifest_sha256"],"nativeSHA256":native(new)["build_manifest_sha256"]}
        self.lock={"dualFlavorRelease":{},"guestRelease":self.binding}

    def uid(self,kind,ns,name):
        for row in self.catalog["releases"]:
            storage=row["creation"]["storage"]
            if name==storage["service_name"] and kind=="service":
                return storage["service_uid"]
            if name==storage["credential_secret_name"] and kind=="secret":
                return storage["credential_secret_uid"]
        raise ValueError("Unrecognized storage name")

    def run_check(self,old,new):
        validate_catalog(self.lock,json.dumps(old).encode(),json.dumps(new).encode(),self.uid)

    def test_material_transition(self):
        self.run_check(self.catalog,project(self.catalog,self.binding))

    def test_control_only_retains_either_generation(self):
        self.run_check(self.catalog,self.catalog)
        new=project(self.catalog,self.binding)
        self.run_check(new,new)

    def test_reject_changed_wiring_and_mixed_material(self):
        new=project(self.catalog,self.binding)
        new["releases"][0]["creation"]["namespace"]="elsewhere"
        with self.assertRaises(ValueError):self.run_check(self.catalog,new)
        new["releases"][0]=self.catalog["releases"][0]
        with self.assertRaises(ValueError):self.run_check(self.catalog,new)

    def test_helper_swap_and_previous_native_rejected(self):
        other=deepcopy(self.catalog)
        native(other["releases"][0])["array_helper_protocol_version"]=2
        with self.assertRaises(ValueError):project(other,self.binding)
        other=deepcopy(self.catalog)
        native(other["releases"][0])["build_manifest_sha256"]="f"*64
        with self.assertRaises(ValueError):project(other,self.binding)

    def test_relocated_project_and_site_wiring(self):
        original=json.loads(json.dumps(self.catalog).replace("10.11.9.236:5000/neon/","registry.example/alternate/"))
        for row in original["releases"]:
            row["region"]="other-region"
        candidate=project(original,self.binding)
        self.run_check(original,candidate)
        self.assertTrue(all(r["region"]=="other-region" for r in candidate["releases"]))
