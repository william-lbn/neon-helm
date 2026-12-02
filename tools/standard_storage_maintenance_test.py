import base64
import copy
import importlib.util
import json
import pathlib
import subprocess
import tempfile
import unittest

import yaml
from standard_storage_observation import lsn,verify_native
from standard_storage_material import payloads
from standard_storage_transition import bridge_config,digest

spec=importlib.util.spec_from_file_location('storage_maintenance',pathlib.Path(__file__).with_name('standard-storage-maintenance.py'))
tx=importlib.util.module_from_spec(spec);spec.loader.exec_module(tx)


def owner(rev,status='deployed',mark='original',manifest='old',values='old'):
    return dict(revision=rev,status=status,description=mark,manifest=manifest,values=values)


class Journal(unittest.TestCase):
    def setUp(self):
        self.site=object.__new__(tx.Site)
        self.site.state=pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.old=owner(3);self.new=owner(4,mark='token',manifest='new',values='new')
        self.site.record={'owners':{'core':self.old},'history':[],'phase':'prepared',
                          'pending':dict(action='advance',step='bridge',owner='core',previous=self.old,
                                         expected={'manifest':'new','values':'new'},marker='token')}
        self.site.current=lambda role:(self.new,b'')
        self.site.verify_owners=lambda skip=None:None
        self.site.validate=lambda:None
        self.site.proof=lambda steps=None:{'native':'original','steps':steps}
        self.site.save=lambda:None
        self.site.target={'releases':{'core':{'name':'original'}}}
        self.site.namespace='original'

    def test_unknown_response_is_settled_once(self):
        self.site.recover()
        self.assertEqual(self.site.record['lastProof']['steps'],['bridge'])
        self.assertEqual(len(self.site.record['history']),1)
        with self.assertRaises(ValueError):self.site.recover()

    def test_settled_revision_retains_its_replayable_full_observation(self):
        self.site.recover()
        ref=self.site.record['events'][0]['proofSHA256']
        path=self.site.state/'observations'/(ref+'.json')
        self.assertEqual(tx.read(path),self.site.record['lastProof'])
        self.assertEqual(ref,self.site.archive_proof(tx.read(path)))
        path.write_text('{}')
        with self.assertRaises(ValueError):self.site.archive_proof(self.site.record['lastProof'])

    def test_never_started_command_leaves_original_deployed(self):
        self.new=self.old
        self.site.recover()
        self.assertFalse(self.site.record['history'])

    def test_foreign_latest_or_repeated_revision_is_rejected(self):
        for k,v in [('revision',7),('description','other'),('manifest','unaudited'),('values','unaudited'),('status','failed')]:
            with self.subTest(k=k):
                prior=copy.deepcopy(self.new);self.new[k]=v
                with self.assertRaises(ValueError):self.site.recover()
                self.new=prior

    def test_post_write_proof_failure_keeps_intent_and_history(self):
        self.site.proof=lambda steps=None:(_ for _ in ()).throw(ValueError('bytes changed'))
        with self.assertRaises(ValueError):self.site.recover()
        self.assertIn('pending',self.site.record)
        self.assertFalse(self.site.record['history'])

    def test_partial_known_upgrade_rolls_back_to_exact_original(self):
        self.new['status']='pending-upgrade';self.new['description']='Preparing upgrade'
        def rollback(*args):
            self.assertEqual(args[:4],('helm','rollback','original','3'))
            self.new=owner(5,mark='Rollback to 3')
        self.site.command=rollback;self.site.rollback()
        self.assertEqual(self.site.record['phase'],'rolled-back')
        self.assertEqual(self.site.record['owners']['core']['manifest'],'old')

    def test_partial_unknown_upgrade_is_not_rolled_back(self):
        self.new['status']='pending-upgrade';self.new['manifest']='foreign'
        with self.assertRaises(ValueError):self.site.rollback()

    def test_recovery_verifies_latest_other_release(self):
        self.site.verify_owners=lambda skip=None:(_ for _ in ()).throw(ValueError('foreign control release'))
        with self.assertRaises(ValueError):self.site.recover()

    def test_rollback_failure_can_be_reconciled_one_revision_at_a_time(self):
        self.site.record['pending'].update(action='rollback',expected={'values':'new','manifest':'new'},pop=False,targetRevision=2,marker='Rollback to 2')
        self.new.update(status='pending-rollback',description='Rollback to 2')
        def run(*args):
            self.new=owner(5,mark='Rollback to 2',manifest='new',values='new')
        self.site.command=run
        self.site.retry_rollback()
        self.assertEqual(self.site.record['phase'],'rolled-back')


class Ownership(unittest.TestCase):
    def test_product_identity_is_preserved_in_both_transport_configurations(self):
        site=object.__new__(tx.Site)
        site.state=pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        site.command=lambda *a:subprocess.check_output(a,stderr=subprocess.DEVNULL)
        mat=dict(minioDNS='minio.original.svc.cluster.local',s3DNS='control-s3.original.svc.cluster.local',productBucket='product',walBucket='neon',
                 ca='root',minioLeaf='minio-leaf',productLeaf='product-leaf',bridgeOriginal='original-cfg',bridgeNative='native-cfg',productBridge='bridge',productFinal='final')
        old={'endpoint':'http://minio:9000','access_key':'fixture-user','secret_key':'fixture-password','lab_http':True,'bucket':'product','region':'site'}
        values={'accessKey':b'fixture-user','secretKey':b'fixture-password','config.json':json.dumps(old).encode(),'custom':b'arbitrary'}
        resource={'data':{k:base64.b64encode(v).decode() for k,v in values.items()}}
        first=payloads(site,mat,resource)
        self.assertEqual(first,payloads(site,mat,resource))
        for field,port in [('bridge',9443),('final',9000)]:
            data=first[field][1]
            self.assertEqual({k:v for k,v in data.items() if k!='config.json'}, {k:v for k,v in values.items() if k!='config.json'})
            self.assertEqual(json.loads(data['config.json']),dict(old,endpoint='https://'+mat['minioDNS']+':'+str(port),lab_http=False))
        resource['data']['secretKey']=base64.b64encode(b'different').decode()
        with self.assertRaises(ValueError):payloads(site,mat,resource)

    def test_three_independent_original_nodes_and_archived_progress(self):
        value={'timeline':dict({f'safekeeper{i}':dict(id=i,term=2,flush=32,commit=32,backup=16) for i in range(1,4)},
                               **{'pageserver-managed':dict(active=True,pg=17,last=32,remote=16,disk=20)})}
        verify_native(value,value)
        for key in ('id','term','flush','commit','backup'):
            current=copy.deepcopy(value);current['timeline']['safekeeper2'][key]-=1
            with self.assertRaises(ValueError):verify_native(current,value)
        current=copy.deepcopy(value);current['timeline'].pop('safekeeper3')
        with self.assertRaises(ValueError):verify_native(current,value)
        self.assertEqual(lsn('2/ABCDEF01'),0x2abcdef01)

    def test_renderer_binds_resource_input(self):
        doc={'apiVersion':'v1','kind':'Service','metadata':{'name':'minio'}}
        raw=yaml.safe_dump(doc);row={'input':digest([doc]),'output':[doc],'namespace':'original'}
        self.assertEqual(list(yaml.safe_load_all(tx.render_record(row,raw))),[doc])
        with self.assertRaises(ValueError):tx.render_record(row,raw.replace('minio','other'))

    def test_compatibility_proxy_uses_only_loopback_and_verified_tls_on_final_backend(self):
        dns='minio.neon.svc.cluster.local'
        self.assertIn('http://127.0.0.1:9000',bridge_config(False,dns))
        self.assertIn('proxy_ssl_verify on;',bridge_config(True,dns))
        self.assertNotIn('http://127.',bridge_config(True,dns))
        self.assertIn('proxy_set_header Host $http_host;',bridge_config(True,dns))


if __name__=='__main__':unittest.main()
