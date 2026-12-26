"""只比较配置字段，不创建服务或调用 Kubernetes。"""
import copy
import unittest

from standard_contract import verify_sql_publication


class PublishedNodePort(unittest.TestCase):
    def setUp(self):
        self.sql = {'type': 'NodePort', 'host': 'pg.site.example', 'nodePort': 31543}
        self.releases = {k: {'release': k} for k in ('core', 'control')}
        self.proxy = {'public': {'name': 'pg-public'}, 'port': 5432}
        self.port = dict(name='postgres', protocol='TCP', targetPort='postgres', port=5432, nodePort=31543)
        def metadata(name, release):
            return dict(uid=name, namespace='site', name=name, generation=3,
                        labels={'app.kubernetes.io/instance': release})
        self.service = dict(kind='Service', metadata=metadata('pg-public', 'core'),
                            spec=dict(type='NodePort', ports=[self.port], selector={'app': 'proxy'}))
        self.env = [dict(name='NEON_PUBLIC_PROXY_HOST', value=self.sql['host']),
                    dict(name='NEON_PUBLIC_PROXY_PORT', value='31543'),
                    dict(name='NEON_PG_TLS_MODE', value='verify-full')]
        containers = [dict(name='api', env=self.env)]
        self.api = dict(kind='Deployment', metadata=metadata('control-api', 'control'),
                        spec=dict(replicas=1, template=dict(spec=dict(containers=containers))),
                        status=dict(observedGeneration=3, updatedReplicas=1, readyReplicas=1, replicas=1))

    def verify(self):
        verify_sql_publication(self.sql, 'site', 'corp.local', self.releases, self.proxy, self.service, self.api)

    def test_external_port_is_not_the_service_port(self):
        self.verify()
        self.env[1]['value'] = '5432'
        with self.assertRaises(RuntimeError):
            self.verify()

    def test_published_host_and_tls_are_explicit(self):
        for index, value in [(0, ''), (0, 'proxy.site.svc'), (2, 'require')]:
            original = self.env[index]['value']
            self.env[index]['value'] = value
            with self.subTest(index=index, value=value), self.assertRaises(RuntimeError):
                self.verify()
            self.env[index]['value'] = original
        # 声明与控制面都指向同一内部别名时，一致性比较本身无法识别错误。
        for host in ('proxy', 'proxy.site', 'proxy.site.svc', 'PROXY.site.svc.corp.local',
                     'pg-public.site.svc.corp.local'):
            self.sql['host'] = self.env[0]['value'] = host
            with self.assertRaises(RuntimeError):
                self.verify()

    def test_ambiguous_or_indirect_port(self):
        self.env.append(copy.copy(self.env[1]))
        with self.assertRaises(RuntimeError):
            self.verify()
        self.env.pop()
        self.env[1]['valueFrom'] = {}
        with self.assertRaises(RuntimeError):
            self.verify()

    def test_actual_service_must_still_bind_the_advertised_port(self):
        self.port['nodePort'] += 1
        with self.assertRaises(RuntimeError):
            self.verify()

    def test_wrong_release_or_old_generation(self):
        self.api['status']['observedGeneration'] -= 1
        with self.assertRaises(RuntimeError):
            self.verify()
        self.api['status']['observedGeneration'] += 1
        self.service['metadata']['labels']['app.kubernetes.io/instance'] = 'unrelated'
        with self.assertRaises(RuntimeError):
            self.verify()
