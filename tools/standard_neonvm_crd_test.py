import copy
import json
import unittest
from unittest.mock import patch
import standard_neonvm_crd as u


class SourceAndTransition(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.target, cls.entry, cls.lock = u.supply(u.ROOT)
        cls.before = u.shapes(cls.target, cls.entry)[0]

    def live(self, current=False):
        d = copy.deepcopy(self.target)
        d["metadata"].update(uid="crd-original", resourceVersion="19")
        d["spec"]["conversion"]["webhook"]["clientConfig"]["caBundle"] = "original"
        d["status"] = {"conditions": [{"type": "Established", "status": "True"}], "storedVersions": ["v1"]}
        if not current:
            u.version(d)[1]["schema"] = copy.deepcopy(self.before)
        return d

    def test_source_lock_and_exact_transition(self):
        live = self.live()
        ops, final = u.transition(live, self.target, self.entry)
        self.assertEqual([x["op"] for x in ops], ["test"] * 4 + ["add"] * 2)
        self.assertEqual(final, self.live(True)["spec"])
        self.assertEqual(ops[0]["value"], "crd-original")
        self.assertEqual(ops[1]["value"], "19")
        self.assertEqual(u.webhook(live), u.webhook(self.live(True)))
        changed = copy.deepcopy(live)
        old = u.bootstrap(u.version(changed)[1]["schema"])
        old["properties"][u.FIELD] = ops[-2]["value"]
        old[u.RULES].insert(int(ops[-1]["path"].rsplit("/", 1)[1]), ops[-1]["value"])
        self.assertEqual(changed["spec"], final)

    def test_other_live_schema_and_partial_install_refused(self):
        for edit in ("optional", "partial", "other"):
            d = self.live()
            boot = u.bootstrap(u.version(d)[1]["schema"])
            if edit == "optional": boot["required"].append(u.FIELD)
            elif edit == "partial": boot["properties"][u.FIELD] = {"type": "integer"}
            else: boot["properties"]["vmUID"]["maxLength"] += 1
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                u.transition(d, self.target, self.entry)

    def test_old_vm_field_presence_and_values(self):
        def vm(b): return [{"metadata": {"uid": "same"}, "spec": {"dsgaBootstrap": b}}]
        self.assertEqual(u.identities(vm(None), False)["same"], [False, False, None])
        self.assertEqual(u.identities(vm({}), False)["same"], [True, False, None])
        for v in (0, 1):
            self.assertEqual(u.identities(vm({u.FIELD:v}), True)["same"], [True, True, v])
            with self.assertRaises(ValueError): u.identities(vm({u.FIELD:v}), False)
        for v in (True, None, 2, -1, "1"):
            with self.assertRaises(ValueError): u.identities(vm({u.FIELD:v}), True)

    def fake(self):
        case = self
        class Cluster:
            def __init__(self): self.live=case.live();self.mutations=0;self.dry=0;self.uid="cluster";self.rows={"old":[True,False,None]}
            def state(self):return copy.deepcopy(self.live)
            def read(self,*args):return {"metadata":{"uid":self.uid}}
            def members(self,current):return self.rows.copy()
            def patch(self,ops,dry):
                after=case.live(True);after["metadata"]["resourceVersion"]="20"
                if dry:self.dry+=1
                else:self.live=after;self.mutations+=1
                return after
        return Cluster()

    def test_plan_apply_receipt_and_resume(self):
        c=self.fake();plan=u.planned(c,self.target,self.entry,self.lock)
        self.assertEqual((c.dry,c.mutations),(1,0))
        result=u.apply(c,self.target,self.entry,self.lock,plan)
        self.assertTrue(result["changedThisRun"])
        self.assertFalse(u.apply(c,self.target,self.entry,self.lock,plan)["changedThisRun"])
        self.assertEqual(c.mutations,1)
        self.assertEqual(u.planned(c,self.target,self.entry,self.lock)["phase"],"already-current")

    def test_changed_cluster_uid_ca_rv_member_or_plan_refused(self):
        for key in ("cluster","uid","ca","rv","vm","patch"):
            c=self.fake();p=u.planned(c,self.target,self.entry,self.lock)
            if key=="cluster":c.uid="other"
            if key=="uid":c.live["metadata"]["uid"]="other"
            if key=="ca":c.live["spec"]["conversion"]["webhook"]["clientConfig"]["caBundle"]="other"
            if key=="rv":c.live["metadata"]["resourceVersion"]="20"
            if key=="vm":c.rows.clear()
            if key=="patch":p["patch"].pop()
            with self.subTest(key=key), self.assertRaises(ValueError):u.apply(c,self.target,self.entry,self.lock,p)
            self.assertEqual(c.mutations,0)

    def test_server_default_or_conversion_drift_refused(self):
        c=self.fake()
        value=self.live(True);value["spec"]["conversion"]={"strategy":"None"}
        with patch.object(c,"patch",return_value=value),self.assertRaises(ValueError):
            u.planned(c,self.target,self.entry,self.lock)

if __name__=="__main__":unittest.main()
