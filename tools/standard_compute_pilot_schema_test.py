import copy
import importlib.util
from pathlib import Path
import unittest

spec=importlib.util.spec_from_file_location('pilot_schema',Path(__file__).with_name('standard-compute-pilot.py'))
pilot=importlib.util.module_from_spec(spec)
spec.loader.exec_module(pilot)


class FixedCPUAPISchema(unittest.TestCase):
    def test_live_served_original_contract(self):
        field={'type':'integer','minimum':0,'maximum':1}
        rule={'rule':'has(self.runtimeContractVersion) == has(oldSelf.runtimeContractVersion) && '
                     '(!has(self.runtimeContractVersion) || self.runtimeContractVersion == oldSelf.runtimeContractVersion)'}
        bootstrap={'properties':{'runtimeContractVersion':field},'x-kubernetes-validations':[rule]}
        version={'name':'v1','served':True,'storage':True,'schema':{'openAPIV3Schema':{'properties':{
            'spec':{'properties':{'dsgaBootstrap':bootstrap}}}}}}
        src={'metadata':{'name':'virtualmachines.vm.neon.tech'},'status':{'conditions':[{'type':'Established','status':'True'}]},
             'spec':{'versions':[version]}}
        pilot.fixed_vm_schema(src)
        for key in ('absent','pruned','not-stored','mutable','not-established'):
            with self.subTest(key=key):
                changed=copy.deepcopy(src)
                v=changed['spec']['versions'][0]
                b=v['schema']['openAPIV3Schema']['properties']['spec']['properties']['dsgaBootstrap']
                if key=='absent':del b['properties']['runtimeContractVersion']
                elif key=='pruned':b['properties']['runtimeContractVersion']['maximum']=0
                elif key=='not-stored':v['storage']=False
                elif key=='mutable':b['x-kubernetes-validations']=[]
                elif key=='not-established':changed['status']['conditions']=[]
                with self.assertRaises(ValueError):pilot.fixed_vm_schema(changed)
