import base64
from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('certificate', Path(__file__).with_name('standard-console-certificate.py'))
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class ExistingConsole(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.item = None
        self.creates = 0
        self.lose_reply = False
        self.identity = mod.console_identity('https://192.0.2.47:30800', {'type':'NodePort','nodePort':30800}, 'unit-site')
        self.binding = {'release':'console','namespace':'product','namespaceUID':'namespace-uid',
                        'clusterUID':'cluster-uid','owner':{'apiVersion':'v1','kind':'Service','name':'console-web','uid':'service-uid'}}
        patcher = patch.object(mod, 'kube', self.kube)
        patcher.start()
        self.addCleanup(patcher.stop)

    def kube(self, *args, input=None):
        if 'get' in args:
            return deepcopy(self.item)
        self.assertEqual(args, ('create', '-f', '-'))
        self.assertIsNone(self.item)
        self.creates += 1
        self.item = json.loads(input)
        self.item['metadata']['uid'] = 'secret-uid'
        self.item['data'] = {k:base64.b64encode(v.encode()).decode() for k,v in self.item.pop('stringData').items()}
        if self.lose_reply:
            raise TimeoutError('response lost')
        return deepcopy(self.item)

    def job(self):
        return mod.Certificate(self.state, {'name':'unit-site'}, self.binding, self.identity)

    def test_certificate_and_stable_reconciliation(self):
        self.job().prepare()
        receipt = self.state / 'receipt.json'
        before = receipt.stat()
        self.job().reconcile()
        self.assertEqual(before.st_ino, receipt.stat().st_ino)
        self.assertEqual(self.creates, 1)
        evidence = json.loads(receipt.read_bytes())
        self.assertEqual(evidence['consoleAccess']['secretUID'], self.item['metadata']['uid'])
        mod.command('openssl','verify','-purpose','sslserver','-verify_ip','192.0.2.47','-CAfile',
                    self.state/'pki/console-root.crt',self.state/'pki/console.crt')
        with self.assertRaises(ValueError):
            mod.command('openssl','verify','-verify_ip','192.0.2.99','-CAfile',
                        self.state/'pki/console-root.crt',self.state/'pki/console.crt')

    def test_lost_response_reads_original_uid(self):
        self.lose_reply = True
        with self.assertRaises(TimeoutError):
            self.job().prepare()
        self.assertEqual(self.job().report['status'], 'create-submitted')
        self.job().prepare()
        self.assertEqual(self.job().report['status'], 'certificate-ready')
        self.assertEqual(self.creates, 1)

    def test_foreign_uid_owner_or_bytes_refused(self):
        self.job().prepare()
        original = deepcopy(self.item)
        for field in ('uid','owner','data','operation'):
            with self.subTest(field=field):
                self.item = deepcopy(original)
                if field=='uid':
                    self.item['metadata']['uid'] = 'other-uid'
                elif field=='owner':
                    self.item['metadata']['ownerReferences'][0]['uid'] = 'other-service'
                elif field=='operation':
                    self.item['metadata']['annotations']['neon.tech/console-certificate-operation'] = 'other'
                else:
                    self.item['data']['tls.crt'] = base64.b64encode(b'other-leaf').decode()
                with self.assertRaises(ValueError):
                    self.job().reconcile()

    def test_preexisting_secret_and_unowned_pki(self):
        self.item = {'metadata':{'name':'existing'}}
        with self.assertRaises(ValueError):
            self.job().prepare()
        self.item = None
        (self.state/'pki').mkdir(mode=0o700)
        with self.assertRaises(ValueError):
            self.job().prepare()
        self.assertEqual(self.creates, 0)

    def test_resume_local_interruption(self):
        job = self.job()
        job.save()
        (self.state/'pki').mkdir(mode=0o700)
        (self.state/'pki/partial').write_text('old')
        self.job().prepare()
        retained, = self.state.glob('incomplete-pki-*/partial')
        self.assertEqual(retained.read_text(),'old')
        self.assertEqual(self.creates, 1)


if __name__ == '__main__':
    os.umask(0o077)
    unittest.main()
