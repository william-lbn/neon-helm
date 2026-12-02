import copy
import unittest

from standard_compute_candidate_test import host_example
from standard_compute_profiles_test import load


class LegacyHost(unittest.TestCase):
    def setUp(self):
        self.m=load('standard-host-cpu-preview')
        site,self.node,binding,profile=host_example()
        legacy={k:v for k,v in profile.items() if k not in ('cpu_accounting_version','system_cpu_millicores')}
        self.old=site.host_bootstrap_row(self.node,binding,legacy,str(4<<30))
        self.model={'protocol_version':10,'binding':binding,'profile':legacy,'outside_bytes':str(4<<30),'placements':[]}

    def test_exact_legacy_projection(self):
        target=self.m.project(self.old,self.node,self.model,1000)
        self.assertEqual(target['cpu_accounting_upgrade_mode'],'original-placement-snapshot-v1')
        self.assertEqual(target['kubernetes_budget']['protocol_version'],2)
        self.assertEqual(target['kubernetes_budget']['allocatable_cpu_millicores'],'15500')
        self.assertEqual(target['initialize_mode'],self.old['initialize_mode'])
        self.assertEqual(target['binding'],self.old['binding'])
        self.assertNotIn('system_cpu_millicores',self.old['profile'])
        for case in ('oldcpu','v5','node','memory','reserve','wronglease','oldhash'):
            o=copy.deepcopy(self.old);v=copy.deepcopy(self.model);n=copy.deepcopy(self.node);reserve=1000
            if case=='oldcpu':o['profile']['system_cpu_millicores']='1'
            if case=='v5':v['protocol_version']=5
            if case=='node':n['metadata']['uid']='other'
            if case=='memory':v['outside_bytes']='1'
            if case=='reserve':reserve=15500
            if case=='wronglease':v['binding']['lease_uid']='other'
            if case=='oldhash':o['kubernetes_budget']['profile_sha256']='1'*64
            with self.subTest(case=case),self.assertRaises(ValueError):self.m.project(o,n,v,reserve)

    def test_pod_cpu_init_sidecar_overhead(self):
        def c(n):return {'resources':{'requests':{'cpu':str(n)+'m'}}}
        pod={'spec':{'containers':[c(750),c(15)],'initContainers':[dict(c(250),restartPolicy='Always'),c(1150)],'overhead':{'cpu':'125m'}}}
        self.assertEqual(self.m.request_cpu(pod),1525)
        pod['spec']['ephemeralContainers']=[c(100)]
        with self.assertRaises(ValueError):self.m.request_cpu(pod)

    def test_only_one_node_config_and_scheduler_checksum(self):
        import json
        cm=('ConfigMap','kube-system','scheduler-plugin-config');dep=('Deployment','kube-system','autoscale-scheduler')
        new=self.m.project(self.old,self.node,self.model,1000);other={'a':'b'}
        def objs(row,check):
            return {cm:{'data':{'autoscale-enforcer-config.json':json.dumps({'dsgaHost':{'nodes':[row,other]}})}},dep:{'spec':{'template':{'metadata':{'annotations':{'checksum/runtime-config':check}},'spec':{'image':'original'}}}}}
        before=objs(self.old,'a'*64);after=objs(new,'b'*64)
        self.m.verify_delta(before,after,'kube-system',self.old,new)
        after[dep]['spec']['template']['spec']['image']='other'
        with self.assertRaises(ValueError):self.m.verify_delta(before,after,'kube-system',self.old,new)
