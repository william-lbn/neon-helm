import copy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from standard_contract import sql_wake_policy
from standard_contract import require_sql_node_port_free, sql_certificate_san, validate_sql_service


def load_tool(name):
    source = Path(__file__).with_name(f'{name}.py')
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


generate = load_tool('standard-init').generate
preflight = load_tool('standard-site').Site.preflight
PROFILE = Path(__file__).resolve().parents[1] / 'profiles/standard-site'
PUBLIC = {'type': 'NodePort', 'host': 'pg.site.example', 'nodePort': 31543}


class SiteInput(unittest.TestCase):
    def setUp(self):
        self.data = json.loads((PROFILE / 'site-input.example.json').read_text())
        self.data['allowLabHTTPObjectStorage'] = True
        self.data['kubeconfig'] = str((PROFILE / 'site-input.example.json').resolve())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def generated(self, name='site'):
        output = self.root / name
        path = generate(self.data, output, PROFILE)
        return tuple(json.loads(file.read_text()) for file in
                     (path, output / 'values/core.json', output / 'values/control.json'))

    def test_new_standard_site_keeps_the_internal_proxy_without_a_fixed_node_port(self):
        del self.data['sqlService']
        site, core, control = self.generated()
        service = core['proxy']['service']
        self.assertEqual(site['sqlService'], {'type': 'ClusterIP'})
        self.assertEqual(service['public'], {'enabled': False, 'name': 'neon-proxy-public', 'type': 'ClusterIP'})
        self.assertEqual(control['api']['publicProxyHost'], '')
        self.assertEqual(control['api']['publicProxyPort'], service['port'])
        self.assertEqual(control['api']['pgTLSMode'], 'verify-full')
        # Existing release and manually prepared values remain available.
        legacy = json.loads((PROFILE / 'values/core.json').read_text())
        self.assertEqual(legacy['proxy']['service']['public']['nodePort'], 30432)

    def test_one_sql_input_drives_fixed_node_port_and_advertised_proxy(self):
        self.data['sqlService'] = PUBLIC
        site, core, control = self.generated()
        self.assertEqual(site['sqlService'], PUBLIC)
        self.assertEqual(core['proxy']['service']['public'], {'enabled': True, 'name': 'neon-proxy-public',
                                                            'type': 'NodePort', 'nodePort': PUBLIC['nodePort']})
        self.assertEqual(control['api']['publicProxyHost'], PUBLIC['host'])
        self.assertEqual(control['api']['publicProxyPort'], PUBLIC['nodePort'])

    def test_public_certificate_san_validates_dns_and_ipv4_without_rewriting_the_host(self):
        self.assertEqual(sql_certificate_san(PUBLIC['host']), 'DNS:' + PUBLIC['host'])
        self.assertEqual(sql_certificate_san('192.168.3.11'), 'IP:192.168.3.11')
        for invalid in ('https://pg.site.example', 'pg.site.example,IP:1.2.3.4', 'invalid\nkey=value',
                        '127.0.0.1', '10.0.0.999', '2001:db8::2', '*.site.example'):
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                sql_certificate_san(invalid)

    def test_invalid_input_or_console_port_collision_is_rejected_before_writing_site_values(self):
        bad = dict(PUBLIC, nodePort=True)
        for value in (bad, dict(PUBLIC, nodePort=443), dict(PUBLIC, type='LoadBalancer'), {'type': 'NodePort'},
                      dict(PUBLIC, protocol='UDP')):
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                validate_sql_service(value, {'type': 'ClusterIP'})
        self.data['sqlService'] = PUBLIC
        self.data['consoleService'] = {'type': 'NodePort', 'nodePort': PUBLIC['nodePort']}
        with self.assertRaisesRegex(RuntimeError, '同一个 NodePort'):
            self.generated()
        self.assertFalse((self.root / 'site').exists())

    def test_preflight_checks_actual_requested_ports_before_any_bootstrap_work(self):
        self.data['sqlService'] = PUBLIC
        config, core, control = self.generated()
        requested = PUBLIC['nodePort']

        class BoundServices:
            def __init__(self):
                self.config = config
                self.values = {'control': copy.deepcopy(control), 'core': core}
                self.sql_wake = sql_wake_policy(self.config)
                self.commands = []

            def kube(self, *args):
                self.commands.append(args)
                if args == ('version',):
                    return {'serverVersion': {'major': '1', 'minor': config['kubernetesMinor']}}
                if args == ('get', 'services', '-A'):
                    return {'items': [{'spec': {'ports': [{'nodePort': requested}]}}]}
                raise AssertionError(f'unexpected preflight command: {args}')

        site = BoundServices()
        with self.assertRaisesRegex(RuntimeError, '已被集群中的 Service 占用'):
            preflight(site)
        self.assertEqual(site.commands, [('version',), ('get', 'services', '-A')])
        site = BoundServices()
        site.values['control']['api']['pgTLSMode'] = 'require'
        with self.assertRaisesRegex(RuntimeError, 'TLS 模式与原站点输入不一致'):
            preflight(site)
        self.assertEqual(site.commands, [('version',)])
        require_sql_node_port_free(requested, [{'spec': {'ports': [{'nodePort': 30432}]}}])
        with self.assertRaises(RuntimeError):
            require_sql_node_port_free(requested, [{'spec': {'healthCheckNodePort': requested}}])


if __name__ == '__main__':
    unittest.main()
