import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from standard_branch_issuer import configure, install, platform, verify_ready
from standard_branch_relay_test import LocalSite


class BranchIssuer(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.site = LocalSite(temp.name)
        self.site.config['branchServices'] = {}
        self.control = self.site.values['control']
        self.spec = dict(controllerNamespace='issuer-system', controllerDeployment='controller',
                         controllerServiceAccount='issuer-agent',clusterResourceNamespace='issuer-system',
                         durationHours=2160,renewBeforeHours=360)
        configure(self.control,self.site.config,self.site.ns['workload'],self.spec)
        self.projected = self.control['branchRelayCertificates']
        self.site.objects = {}

    def kube(self, kind, name, ns=None):
        return self.site.objects.get((kind,name,ns))

    def server_discovery(self, command, verb, kind, *args):
        if (command,verb,kind)==('kubectl','get','--raw'):
            return json.dumps({'resources':[{'name':name} for name in
                ('validatingadmissionpolicies','validatingadmissionpolicybindings')]}).encode()
        return self.original_command(command,verb,kind,*args)

    def fixture(self):
        self.original_command = self.site.command
        self.site.objects[('Deployment','controller','issuer-system')] = {
            'status':{'availableReplicas':1},
            'spec':{'template':{'spec':{'serviceAccountName':'issuer-agent','containers':[{
                'args':['--cluster-resource-namespace=$(POD_NAMESPACE)'],
                'env':[{'name':'POD_NAMESPACE','valueFrom':{'fieldRef':{'fieldPath':'metadata.namespace'}}}],
            }]}}}}
        self.site.objects[('Namespace','issuer-system',None)]={'metadata':{'uid':'trust-key-ns'}}
        for name in ('clusterissuers.cert-manager.io','certificaterequests.cert-manager.io'):
            self.site.objects[('crd',name,None)]={'metadata':{'uid':name}}

    def test_platform_proves_private_ca_namespace_and_certificate_controller(self):
        self.fixture()
        with patch.object(self.site,'get',self.kube),patch.object(self.site,'command',self.server_discovery):
            self.assertEqual(platform(self.site),'trust-key-ns')
            self.site.objects[('Deployment','controller','issuer-system')]['spec']['template']['spec']['serviceAccountName']='unrelated'
            with self.assertRaisesRegex(ValueError,'ServiceAccount'):
                platform(self.site)
        spec = dict(self.spec,clusterResourceNamespace=self.site.ns['workload'])
        with self.assertRaisesRegex(ValueError,'separate'):
            configure(self.control,self.site.config,self.site.ns['workload'],spec)

    def test_key_and_public_bundle_are_separated_and_bound_to_original_uids(self):
        import base64
        self.fixture()
        server_key,server_root=self.site.rootCA('server-root')
        _,client_root=self.site.rootCA('client-root')
        def create(body):
            name,ns,kind=body['metadata']['name'],body['metadata']['namespace'],body['kind']
            assert (kind,name,ns) not in self.site.objects
            body['metadata'].update(uid='uid-'+name,labels={'neon.tech/site-bootstrap':self.site.config['name']})
            self.site.objects[(kind,name,ns)]=body
            return body
        def secret(name,data,ns=None,type='Opaque',immutable=False):
            return create({'kind':'Secret','metadata':{'name':name,'namespace':ns},'type':type,'immutable':immutable,
                           'data':{key:base64.b64encode(value.encode()).decode() for key,value in data.items()}})
        with patch.object(self.site,'get',self.kube),patch.object(self.site,'command',self.server_discovery), \
             patch.object(self.site,'secret',secret),patch.object(self.site,'create',create,create=True):
            install(self.site,server_key,server_root,client_root)
            receipt=dict(self.site.report['branchIssuer'])
            install(self.site,server_key,server_root,client_root)
            self.assertEqual(self.site.report['branchIssuer'],receipt)
            key=self.kube('Secret',self.projected['signingSecret'],'issuer-system')
            self.assertEqual(set(key['data']),{'tls.crt','tls.key'})
            self.assertIsNone(self.kube('Secret',self.projected['signingSecret'],self.site.ns['workload']))
            trust=self.kube('ConfigMap',self.projected['trustConfigMap'],self.site.ns['workload'])
            self.assertEqual(set(trust['data']),{'server-ca.crt','client-ca.crt'})
            self.assertNotIn('PRIVATE KEY',str(trust))
            key['metadata']['uid']='another-uid'
            with self.assertRaisesRegex(ValueError,'immutable branch issuer'):
                install(self.site,server_key,server_root,client_root)

    def test_install_waits_for_exact_mounted_issuer_and_compiled_deny_policies(self):
        name=self.projected['issuerName']
        self.site.report['branchIssuer']={'name':name,'signingSecret':self.projected['signingSecret']}
        self.site.objects[('ClusterIssuer',name,None)]={'metadata':{'uid':'issuer-original'},
            'spec':{'ca':{'secretName':self.projected['signingSecret']}}}
        for prefix in ('','-requests'):
            policy=name+prefix
            self.site.objects[('ValidatingAdmissionPolicy',policy,None)]={'metadata':{'generation':2},
                'spec':{'failurePolicy':'Fail'},'status':{'observedGeneration':2,'typeChecking':{}}}
            self.site.objects[('ValidatingAdmissionPolicyBinding',policy,None)]={'spec':{'policyName':policy,'validationActions':['Deny']}}
        with patch.object(self.site,'get',self.kube),patch.object(self.site,'command') as invoked:
            verify_ready(self.site)
            self.assertEqual(invoked.call_count,3)
            self.assertEqual(self.site.report['branchIssuer']['issuerUID'],'issuer-original')
            self.site.objects[('ValidatingAdmissionPolicy',name,None)]['status']['typeChecking']['expressionWarnings']=['mismatch']
            with self.assertRaisesRegex(ValueError,'admission boundary'):
                verify_ready(self.site)
