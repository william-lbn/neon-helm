import json
import pathlib
import unittest

from standard_branch_relay_test import LocalSite
from standard_object_tls import prepare_credentials, object_tls_mode
from standard_sql_service_test import PROFILE, generate
import tempfile


class ObjectTLS(unittest.TestCase):
    def test_explicit_modes_and_fresh_generator(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=pathlib.Path(tmp)
            settings=json.loads((PROFILE/'site-input.example.json').read_bytes())
            settings.update(kubeconfig=str(path/'original-kubeconfig'),objectStorageTransport='site-tls',allowLabHTTPObjectStorage=False)
            original=generate(settings,path/'site')
            config=json.loads(original.read_bytes())
            def vals(key):
                return json.loads((original.parent/config['releases'][key]['values']).read_bytes())
            minio=vals('core')['minio']['internalTLS']
            cp=vals('control')['objectStorage']['internalTLS']
            ps=vals('pageserver')
            self.assertEqual(minio['caSecret'],cp['caSecret'])
            self.assertEqual(ps['objectStoreCASecret'],minio['caSecret'])
            self.assertEqual(ps['config']['objectStoreEndpoint'],'https://'+cp['minioDNS']+':9000')
            self.assertNotEqual(minio['serverSecret'],cp['s3ServerSecret'])
            self.assertEqual(minio['serverDNS'],'minio.'+settings['workloadNamespace']+'.svc.'+settings['clusterDomain'])
            self.assertTrue(object_tls_mode(config))
        for value in ({'allowLabHTTPObjectStorage':False},{'allowLabHTTPObjectStorage':True,'objectStorageTransport':'site-tls'}):
            with self.assertRaises(ValueError):object_tls_mode(value)

    def test_signing_key_stays_private_and_each_service_has_own_uid(self):
        with tempfile.TemporaryDirectory() as tmp:
            s=LocalSite(tmp)
            s.values['core']={'minio':{'internalTLS':{'caSecret':'roots','serverSecret':'minio','serverDNS':'minio.product.svc.cluster.local'}}}
            s.values['control']['objectStorage']={'enabled':True,'s3':{'enabled':True},'internalTLS':{'s3ServerSecret':'s3','s3DNS':'s3.product.svc.cluster.local'}}
            prepare_credentials(s)
            self.assertEqual(set(s.objects['roots']['data']),{'ca.crt'})
            self.assertEqual(set(s.objects['minio']['data']),{'tls.key','tls.crt'})
            self.assertEqual(set(s.objects['s3']['data']),{'tls.key','tls.crt'})
            self.assertNotEqual(s.objects['minio']['data']['tls.key'],s.objects['s3']['data']['tls.key'])
            self.assertTrue(all(obj['immutable'] for obj in s.objects.values()))
            leaves=s.report['objectStorageTrust']['listeners']
            self.assertEqual(leaves['s3']['dns'],'s3.product.svc.cluster.local')
            self.assertNotEqual(leaves['s3']['uid'],leaves['minio']['uid'])
