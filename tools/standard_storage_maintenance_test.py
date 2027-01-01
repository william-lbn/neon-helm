import base64
import copy
import importlib.util
import json
import pathlib
import subprocess
import tempfile
import unittest

from standard_storage_observation import pageserver_progress,lsn,verify_native,current_inventory
from standard_storage_material import payloads,product_binding,secure_values
from standard_storage_transition import bridge_config,digest

spec=importlib.util.spec_from_file_location('storage_maintenance',pathlib.Path(__file__).with_name('standard-storage-maintenance.py'))
tx=importlib.util.module_from_spec(spec);spec.loader.exec_module(tx)


def owner(rev,status='deployed',mark='original',manifest='old',values='old'):
    return dict(revision=rev,status=status,description=mark,manifest=manifest,values=values)


class PrivateTransport(unittest.TestCase):
    def setUp(self):
        self.account='site-product'
        self.control=dict(objectStorage=dict(enabled=False,existingSecret='',s3=dict(enabled=False)))
        self.minio=dict(enabled=True,bucket='wal',existingSecret='root',
                        productStorage=dict(enabled=True,existingSecret=self.account,bucket='product'))
        self.target={'objects':{'mode':'unbound-private'}}

    def bind(self):
        return product_binding(self.target,self.control,self.minio)

    def test_explicit_private_transport_keeps_control_unchanged(self):
        self.assertEqual(self.bind(),(self.account,True))
        site=object.__new__(tx.Site)
        material={'unboundProduct':True}
        site.record={'material':material}
        self.assertEqual(site.steps(),tuple(s for s in tx.STEPS if not s.startswith('product')))
        with self.assertRaises(ValueError):secure_values(self.control,'control',material,'product')
        self.assertFalse(self.control['objectStorage']['enabled'])
        self.assertEqual(self.control['objectStorage']['existingSecret'],'')

    def test_active_product_still_requires_original_inventory(self):
        self.control['objectStorage'].update(enabled=True,existingSecret=self.account)
        self.control['objectStorage']['s3']['apiListenerEnabled']=True
        with self.assertRaises(ValueError):self.bind()
        self.target['objects']={}
        with self.assertRaises(ValueError):self.bind()
        self.target['objects']['inventories']=[{'path':'original'}]
        self.assertEqual(self.bind(),(self.account,False))
        self.target['objects']['mode']='unbound-private'
        with self.assertRaises(ValueError):self.bind()

    def test_mixed_access_and_early_consumers_are_refused(self):
        for data,key,value in [(self.target['objects'],'originals',[]),(self.control,'objectEntrances',{'s3':{}}),
                 (self.control,'functions',{'enabled':True}),(self.control['objectStorage'],'existingSecret',self.account),
                 (self.control['objectStorage']['s3'],'origin','https://objects.example'),
                 (self.control['objectStorage']['s3'],'gatewayService','storage'),
                 (self.control['objectStorage']['s3'],'enabled',True)]:
            before=dict(data)
            data[key]=value
            with self.assertRaises(ValueError):self.bind()
            data.clear();data.update(before)

    def test_rejects_shared_or_missing_account(self):
        product=self.minio['productStorage']
        for delta in (dict(bucket='wal'),dict(enabled=False),dict(existingSecret='root'),dict(existingSecret='')):
            before=dict(product)
            product.update(delta)
            with self.assertRaises(ValueError):self.bind()
            product.update(before)

    def test_live_control_owner_and_mounts(self):
        spec=dict(containers=[dict(name='api')])
        workload=dict(metadata=dict(annotations={'meta.helm.sh/release-name':'control'}),spec=dict(template=dict(spec=spec)))
        tx.check_unbound_consumers(workload,'control',self.account)
        with self.assertRaises(ValueError):tx.check_unbound_consumers(workload,'other',self.account)
        for volume in (dict(secret=dict(secretName=self.account)),dict(projected=dict(sources=[dict(secret=dict(name=self.account))]))):
            spec['volumes']=[volume]
            with self.assertRaises(ValueError):tx.check_unbound_consumers(workload,'control',self.account)
        spec['volumes']=[]
        spec['containers'][0]['env']=[dict(name='NEON_OBJECT_STORAGE_CONFIG_FILE')]
        with self.assertRaises(ValueError):tx.check_unbound_consumers(workload,'control',self.account)

    def test_listener_preference_is_not_a_binding(self):
        flag='NEON_S3_LISTENER_ENABLED'
        for enabled in (False,True):
            env=[dict(name=flag,value=str(enabled).lower())]
            spec=dict(containers=[dict(name='api',env=env)])
            workload=dict(metadata=dict(annotations={'meta.helm.sh/release-name':'control'}),spec=dict(template=dict(spec=spec)))
            tx.check_unbound_consumers(workload,'control',self.account,enabled)
            for actual in (None,not enabled,'true'):
                with self.assertRaises(ValueError):tx.check_unbound_consumers(workload,'control',self.account,actual)
            for name in ('NEON_S3_BIND','NEON_S3_REGION','NEON_S3_PUBLIC_ORIGIN','NEON_STORAGE_BUFFER_DIR',
                         'NEON_STORAGE_LISTENER_TLS_DIR','NEON_OBJECT_STORAGE_CONFIG_FILE'):
                spec['containers'][0]['env']=env+[dict(name=name,value='configured')]
                with self.assertRaises(ValueError):tx.check_unbound_consumers(workload,'control',self.account,enabled)

    def test_listener_rejects_duplicate_or_indirect_configuration(self):
        flag='NEON_S3_LISTENER_ENABLED'
        spec=dict(containers=[dict(name='api')])
        workload=dict(metadata=dict(annotations={'meta.helm.sh/release-name':'control'}),spec=dict(template=dict(spec=spec)))
        for env in ([dict(name=flag,value='true')]*2,[dict(name=flag,valueFrom={'fieldRef':{}})]):
            spec['containers'][0]['env']=env
            with self.assertRaises(ValueError):tx.check_unbound_consumers(workload,'control',self.account,True)

    listing=(b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
             b'<Name>product</Name><Prefix/><KeyCount>0</KeyCount><MaxKeys>1</MaxKeys>'
             b'<IsTruncated>false</IsTruncated></ListBucketResult>')

    def test_listing_matches_every_transport(self):
        proof=current_inventory(self.listing,'product')
        self.assertEqual(proof['currentKeys'],0)
        row=dict(inventory=proof,bucketSHA256=proof['bucketSHA256'])
        self.assertEqual(tx.verified_unbound_inventory({'9000':row,'9443':row}),proof)
        for evidence in ({},{'9443':row},{'9000':row,'9443':{}},{'9000':dict(row,bucketSHA256='other')}):
            with self.assertRaises(ValueError):tx.verified_unbound_inventory(evidence)

    def test_nonempty_or_filtered_listing_rejected(self):
        for key in (b'<Contents/>',b'<CommonPrefixes/>',b'<Prefix>part</Prefix>',b'<KeyCount>1</KeyCount>',
                    b'<StartAfter>existing</StartAfter>',b'<NextContinuationToken>x</NextContinuationToken>'):
            with self.assertRaises(ValueError):current_inventory(self.listing.replace(b'<Prefix/>',key),'product')
        with self.assertRaises(ValueError):current_inventory(self.listing.replace(b'false',b'true'),'product')

    def test_invalid_listing_or_different_bucket_rejected(self):
        for body in (b'',b'<!DOCTYPE bad>'+self.listing,self.listing+b' '*65536,self.listing[:-1],
                     self.listing.replace(b'product',b'other'),self.listing.replace(b'MaxKeys',b'Max'),
                     self.listing.replace(b'ListBucketResult',b'Error')):
            with self.assertRaises(ValueError):current_inventory(body,'product')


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
    @staticmethod
    def progress(projected,visible):
        return pageserver_progress(dict(last_record_lsn='1/40',disk_consistent_lsn='1/30',
                remote_consistent_lsn=projected,remote_consistent_lsn_visible=visible))

    @staticmethod
    def timeline(values):
        row={f'safekeeper{i}':dict(id=i,term=1,flush=32,commit=32,backup=16) for i in range(1,4)}
        row['pageserver-managed']=dict(active=True,pg=18,**values)
        return {'timeline':row}

    def test_remote_restart_uses_confirmed_index(self):
        current=self.progress('0/0','1/30')
        self.assertEqual(current['projected'],0)
        self.assertEqual(current['remote'],lsn('1/30'))
        legacy={k:current[k] for k in ('last','disk','remote')}
        verify_native(self.timeline(current),self.timeline(legacy))
        with self.assertRaises(ValueError):verify_native(self.timeline(self.progress('0/0','1/20')),self.timeline(legacy))

    def test_remote_missing_or_inconsistent_visible(self):
        for pair in [('0/0',''),('0/0','1/31'),('1/20','1/30'),('1/31','1/30'),('invalid','1/30')]:
            with self.assertRaises(ValueError):self.progress(*pair)
        with self.assertRaises(KeyError):pageserver_progress({'remote_consistent_lsn':'0/0'})

    def test_remote_rejects_regression_across_generations(self):
        before=self.timeline(self.progress('1/25','1/20'))
        for a,b in [('0/0','0/0'),('0/0','1/24'),('1/30','1/19'),('1/21','1/20')]:
            with self.assertRaises(ValueError):verify_native(self.timeline(self.progress(a,b)),before)
        with self.assertRaises(ValueError):verify_native(self.timeline(dict(last=lsn('1/40'),remote=lsn('1/30'),disk=lsn('1/30'))),before)

    def test_remote_distinct_watermarks(self):
        current=self.progress('1/25','1/20')
        self.assertEqual(current['visible'],lsn('1/20'))
        self.assertEqual(current['remote'],lsn('1/25'))
        verify_native(self.timeline(self.progress('1/30','1/20')),self.timeline(current))
        verify_native(self.timeline(self.progress('0/0','1/25')),self.timeline(current))

    @staticmethod
    def recovery():
        prior={'standard-storage-maintenance.py':'a','standard_storage_observation.py':'b','helm':'c'}
        changes={'standard-storage-maintenance.py':'cli','standard_storage_observation.py':'observer'}
        current={**prior,**changes}
        pending=dict(action='advance',owner='pageserver',step='pages')
        record=dict(planSHA256='plan',toolsSHA256=prior.copy(),phase='progress',pending=pending)
        return record,dict(toolsSHA256=prior.copy()),prior,current,digest(changes)

    def test_recovery_source_binding(self):
        args=self.recovery()
        before=copy.deepcopy(args)
        result=tx.observer_transition(*args)
        self.assertEqual(args,before)
        self.assertEqual(result['previous'],args[2])
        self.assertEqual(result['replacement'],args[3])
        for field,value in [('owner','core'),('action','rollback'),('step','wal1')]:
            args=self.recovery()
            args[0]['pending'][field]=value
            with self.assertRaises(ValueError):tx.observer_transition(*args)

    def test_recovery_rejects_other_tools(self):
        for i,key in [(0,'toolsSHA256'),(1,'toolsSHA256'),(2,'helm'),(3,'helm'),(3,'unexpected'),(3,'standard_storage_observation.py')]:
            args=self.recovery()
            args[i][key]='drift'
            with self.assertRaises(ValueError):tx.observer_transition(*args)
        with self.assertRaises(ValueError):tx.observer_transition(*self.recovery()[:-1],'unapproved')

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
        import yaml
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
