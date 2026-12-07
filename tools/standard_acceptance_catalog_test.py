import base64
import json
from hashlib import sha256
from pathlib import Path
import tempfile
import unittest

from standard_acceptance_catalog import catalog_for_acceptance
from standard_control_upgrade import manifest_digest


class AcceptanceCatalog(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.install = self.root / 'install/receipt.json'
        self.install.parent.mkdir(mode=0o700)
        self.op = self.root / 'control-upgrades/cp-r4-r5'
        self.op.mkdir(parents=True,mode=0o700)
        self.entry = {'release':'cp', 'namespace':'db'}
        self.installed = {'clusterUID':'cluster','createdResources':[]}
        self.catalog = {'immutable':True,'metadata':{'name':'new','namespace':'db','uid':'456'},
                        'data':{'catalog.json':base64.b64encode(b'{}').decode()}}
        self.manifest = b'apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: a\n'
        self.latest = {'revision':5,'status':'deployed','description':'neon-control-upgrade op1'}
        self.state = {'stage':'maintenance-exit-recorded','exit':{'sha256':'exit'},'targetRevision':5,
                      'previousRevision':4,'id':'op1','original':{'revision':4,'clusterUID':'cluster',
                      'namespaceUID':'ns','namespace':'db','release':'cp'},
                      'catalogs':{'candidate':{'name':'new','uid':'456','sha256':sha256(b'{}').hexdigest()}},
                      'verified':{'manifestDigest':manifest_digest(self.manifest,'db')}}

    def call(self):
        (self.op / 'receipt.json').write_text(json.dumps(self.state))
        return catalog_for_acceptance(self.install,self.installed,self.entry,self.catalog,'ns',
                lambda *args: json.dumps([self.latest]).encode() if args[0] == 'history' else self.manifest)

    def test_original_release_is_checked_with_its_own_tools(self):
        from standard_acceptance_catalog import original_install_inputs
        from standard_contract import input_manifest
        package = self.root / 'original'
        (package / 'tools').mkdir(parents=True)
        tool = package / 'tools/standard_contract.py'
        tool.write_text('original tool')
        (package / 'SHA256SUMS').write_text('original inventory')
        (package / 'standard-source-lock.json').write_text('{}')
        chart = package / 'control-plane-chart/control'
        chart.mkdir(parents=True)
        (chart / 'Chart.yaml').write_text('original chart')
        site = {'catalogTemplate':'catalog.json','releases':{'control':{'values':'values.json','chart':str(chart)}}}
        config = self.root / 'site.json'
        for name in ('catalog.json','values.json','site.json'):
            (self.root / name).write_text('{}')
        installed = {'inputSet':input_manifest(config,site,tool)}
        self.assertEqual(original_install_inputs(config,site,installed),package)
        self.assertEqual(original_install_inputs(config,site,installed,package),package)
        tool.write_text('changed tool')
        with self.assertRaisesRegex(RuntimeError,'Original installation input set differs'):
            original_install_inputs(config,site,installed,package)

    def test_settled_current_catalog(self):
        self.assertEqual(self.call()['operation'], 'op1')

    def test_original_installation_and_replaced_secret(self):
        identity = {'kind':'Secret','namespace':'db','name':'new','uid':'456'}
        self.installed['createdResources'] = [identity]
        self.assertEqual(self.call()['source'],'install')
        identity['uid'] = 'stale'
        with self.assertRaisesRegex(RuntimeError,'original Catalog'):
            self.call()

    def test_unsettled_wrong_catalog_and_changed_manifest(self):
        self.state['stage'] = 'verified-ready-to-exit'
        with self.assertRaisesRegex(RuntimeError,'differs'):
            self.call()
        self.state['stage'] = 'maintenance-exit-recorded'
        self.catalog['metadata']['uid'] = 'replacement'
        with self.assertRaisesRegex(RuntimeError,'differs'):
            self.call()
        self.catalog['metadata']['uid'] = '456'
        self.manifest = self.manifest.replace(b'name: a',b'name: b')
        with self.assertRaisesRegex(RuntimeError,'differs'):
            self.call()
