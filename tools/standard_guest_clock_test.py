"""Run the clock release projection against the actual predecessor site catalog."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import json
import sys
import unittest
from standard_guest_successor import identity,key,native,portable_material_hash,project,validate
from standard_guest_clock import project_clock

PORTABLE_CATALOG = Path(__file__).resolve().parents[1] / "profiles/standard-site/runtime-catalog-template.json"
OLD_PATH = PORTABLE_CATALOG
if __name__ == "__main__" and len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
    OLD_PATH = Path(sys.argv.pop(1))
DATA = OLD_PATH.read_bytes()
OLD = json.loads(DATA)
if OLD_PATH != PORTABLE_CATALOG:
    assert sha256(DATA).hexdigest() == "c29ded7cdda1f8f7cfd927ef91b542b3150760f8219fbf9a5ee6b1d1cc62145a"

def dig(value):
    return sha256(value.encode()).hexdigest()

def pins(row):
    return (row["creation"]["image"].rsplit("@",1)[1], row["creation"]["vm"]["runner_image"].rsplit("@",1)[1],
            row["creation"]["vm"]["kernel_image"].rsplit("@",1)[1])

class ClockContractTest(unittest.TestCase):
    def setUp(self):
        support={}
        for row in OLD["releases"]:
            label=key(row);image,runner,kernel=pins(row)
            support[label]={"previousMaterialSHA256":portable_material_hash(row),"previousNativeSHA256":native(row)["build_manifest_sha256"],
              "previousManifest":image,"manifest":"sha256:"+dig(label+"-disk"),"previousRunnerManifest":runner,"runnerManifest":"sha256:"+dig(str(identity(row)[1])+"-runner"),
              "retainedKernelManifest":kernel,"nativeSHA256":dig(label+"-birth")}
        self.binding={"apiVersion":"neon-standard-guest-successor/v1","rows":{k:{"materialSHA256":v["previousMaterialSHA256"]} for k,v in support.items()},
                      "clock":{"rows":support}}
        self.lock={"guestRelease":self.binding}
        self.candidate=project_clock(OLD,self.binding,key,identity,native,portable_material_hash)
        for row in self.candidate["releases"]:
            support[key(row)]["materialSHA256"]=portable_material_hash(row)

    def test_exact_site_transition(self):
        self.assertEqual(project(OLD,self.binding),self.candidate)
        validate(self.lock,OLD,self.candidate,None,DATA)
        validate(self.lock,OLD,OLD,None,DATA)
        validate(self.lock,self.candidate,self.candidate,None,DATA)

    def test_mixed_original_runner_rejected(self):
        selected=deepcopy(self.candidate)
        selected["releases"][0]["creation"]["vm"]["runner_image"]=OLD["releases"][0]["creation"]["vm"]["runner_image"]
        with self.assertRaisesRegex(ValueError, "another field"):
            validate(self.lock,OLD,selected,None,DATA)

    def test_tampered_budget_rejected(self):
        old=deepcopy(OLD)
        old["releases"][0]["bounds"]["max_cpu_milli"]+=1000
        with self.assertRaisesRegex(ValueError,"Original qualified"):
            project(old,self.binding)

    def test_carrier_only_rejected(self):
        with self.assertRaisesRegex(ValueError,"matched Runner and disk"):
            project(OLD,self.binding,carriers_only=True)

    def test_ordinary_qualifier_atomic_update(self):
        support=self.binding["clock"]["rows"]
        for row in OLD["releases"]:
            m=support[key(row)]
            del m["materialSHA256"]
            if identity(row)[1]=="standard":
                supply=row["creation"]["vm"]["generic_guest"]["supply"]
                m.update(previousQualifierManifest=supply["qualifier_image"].rsplit("@",1)[1],
                         qualifierManifest="sha256:"+dig("new-qualifier"))
        new=project(OLD,self.binding)
        changed=[]
        for old,after in zip(OLD["releases"],new["releases"],strict=True):
            field=lambda row:row["creation"]["vm"]["generic_guest"]["supply"]["qualifier_image"]
            if field(old)!=field(after):
                changed.append(key(old))
        self.assertEqual(changed,["17/standard","18/standard"])
        wrong=deepcopy(new)
        supply=wrong["releases"][2]["creation"]["vm"]["generic_guest"]["supply"]
        supply["qualifier_image"]=new["releases"][0]["creation"]["vm"]["generic_guest"]["supply"]["qualifier_image"]
        with self.assertRaisesRegex(ValueError,"another field"):
            validate(self.lock,OLD,wrong,None,DATA)

    def test_bad_release_digest_rejected(self):
        self.binding["clock"]["rows"][key(OLD["releases"][0])]["materialSHA256"]="0"*64
        with self.assertRaisesRegex(ValueError,"release material"):
            project(OLD,self.binding)

if __name__=="__main__":
    unittest.main(verbosity=2)
