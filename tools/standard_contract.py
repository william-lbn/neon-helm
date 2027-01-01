"""标准部署共用合同：私有状态、完整输入、原集群身份和只读镜像检查。"""
import contextlib
import base64
import fcntl
import hashlib
import ipaddress
import json
import os
import pathlib
import re
import ssl
import stat
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request


def sha(data):
    return hashlib.sha256(data).hexdigest()


def product_version(value):
    """The product label is distinct from each component's Helm chart version."""
    if not isinstance(value, str) or not re.fullmatch(r'v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}', value):
        raise ValueError('Expected a product version such as v0.1 or v0.1.1')
    return value


def set_product_version(lock, requested):
    """Only an explicit choice can label the current build, including a successor."""
    if requested is None:
        lock.pop('productVersion', None)
    else:
        lock['productVersion'] = product_version(requested)


def product_receipt(raw):
    """Use the exact source lock bytes covered by the verified archive."""
    from standard_release_profile import require_document

    lock = json.loads(raw, object_pairs_hook=require_document)
    if not isinstance(lock, dict):
        raise ValueError('Expected a standard source lock object')
    descriptor = lock.get('controlRelease')
    if isinstance(descriptor, dict) and 'productVersion' in descriptor and (
            product_version(descriptor['productVersion']) != lock.get('productVersion')):
        raise ValueError('Control release and source lock declare different product versions')
    if 'productVersion' not in lock:
        return {}
    return {'productVersion': product_version(lock['productVersion']), 'sourceLockSHA256': sha(raw)}


def installed_product(files, tools):
    """Bind the label to the same input snapshot and inventory as the installation."""
    pin = files.get('release/standard-source-lock.json')
    if pin is None:
        return {}
    root = pathlib.Path(tools or __file__).resolve().parents[1]
    raw = safe_path(root / 'standard-source-lock.json').read_bytes()
    if sha(raw) != pin:
        raise RuntimeError('Source lock changed while reading the product version')
    fields = product_receipt(raw)
    if fields:
        sums = safe_path(root / 'SHA256SUMS').read_bytes()
        entries = [line for line in sums.splitlines() if line.endswith(b'  standard-source-lock.json')]
        if sha(sums) != files.get('release/SHA256SUMS') or entries != [(pin + '  standard-source-lock.json').encode()]:
            raise RuntimeError('Product version does not match the release inventory')
    return fields


def sql_certificate_san(host):
    """校验对客户端公布的 SQL 主机，并生成同一主机的证书 SAN。"""
    if not isinstance(host, str) or not host or len(host) > 253 or host.lower() == 'localhost':
        raise RuntimeError('SQL NodePort 必须声明内网 DNS 名称或 IPv4 地址')
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split('.')
        dns_label = r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?'
        if not all(re.fullmatch(dns_label, part) for part in labels) or all(part.isdigit() for part in labels):
            raise RuntimeError('SQL NodePort 的 DNS 证书名称无效') from None
        return 'DNS:' + host
    if address.version != 4 or address.is_unspecified or address.is_loopback or address.is_link_local or address.is_multicast:
        raise RuntimeError('SQL NodePort 当前仅支持可路由的 IPv4 地址或 DNS 名称')
    return 'IP:' + str(address)


def validate_sql_service(value, console):
    if not isinstance(value, dict):
        raise RuntimeError('sqlService 必须是对象')
    if value == {'type': 'ClusterIP'}:
        return value.copy()
    if set(value) != {'type', 'nodePort', 'host'} or value['type'] != 'NodePort':
        raise RuntimeError('sqlService 仅允许 ClusterIP，或明确声明 host 与 nodePort 的 NodePort')
    port = value['nodePort']
    if type(port) is not int or not 30000 <= port <= 32767:
        raise RuntimeError('SQL NodePort 必须为 30000..32767 内的整数')
    if console.get('type') == 'NodePort' and console.get('nodePort') == port:
        raise RuntimeError('SQL 与控制台不得使用同一个 NodePort')
    sql_certificate_san(value['host'])
    return value.copy()


def require_external_sql_host(sql, namespace, domain, proxy):
    """拒绝本次安装自身的集群别名，避免以同一张证书为错误地址背书。"""
    host = sql['host'].lower()
    for name in ('proxy', proxy['public']['name']):
        short = name.lower() + '.' + namespace.lower()
        if host in {name.lower(), short, short + '.svc', short + '.svc.' + domain.lower()}:
            raise RuntimeError('SQL NodePort 不得公布集群内部的代理服务名')


def verify_sql_publication(sql, namespace, domain, releases, proxy, service, deployment):
    """核对新站点实际生效的外部入口。只处理已声明的 NodePort，保留旧站点的恢复语义。"""
    if sql.get('type') != 'NodePort':
        raise RuntimeError('未声明外部 SQL 入口')
    require_external_sql_host(sql, namespace, domain, proxy)
    for resource, kind, name in ((service, 'Service', 'core'), (deployment, 'Deployment', 'control')):
        meta = (resource or {}).get('metadata') or {}
        if (not meta.get('uid') or meta.get('namespace') != namespace or meta.get('deletionTimestamp')
                or meta.get('labels', {}).get('app.kubernetes.io/instance') != releases[name]['release']
                or resource.get('kind') != kind):
            raise RuntimeError('SQL 入口对象不存在、正在删除或不属于当前发行')

    spec = service['spec']
    ports = [p for p in spec.get('ports', []) if p.get('name') == 'postgres']
    if (service['metadata']['name'] != proxy['public']['name'] or spec.get('type') != 'NodePort'
            or ('externalTrafficPolicy' in proxy['public']
                and spec.get('externalTrafficPolicy') != proxy['public']['externalTrafficPolicy'])
            or spec.get('selector') != {'app': 'proxy'} or len(ports) != 1
            or ports[0].get('protocol') != 'TCP' or ports[0].get('targetPort') != 'postgres'
            or ports[0].get('port') != proxy['port'] or ports[0].get('nodePort') != sql['nodePort']):
        raise RuntimeError('SQL Service 转发与本次站点输入不一致')

    # 不从环境列表构造整个字典，防止重复变量覆盖，也不记录其他容器配置。
    spec, status = deployment['spec'], deployment.get('status') or {}
    count = spec.get('replicas', 1)
    generation = deployment['metadata'].get('generation')
    if (type(count) is not int or count <= 0 or type(generation) is not int or generation <= 0
            or status.get('observedGeneration') != generation
            or any(status.get(k) != count for k in ('updatedReplicas', 'readyReplicas', 'replicas'))):
        raise RuntimeError('控制面尚未完成本次 SQL 入口配置的滚动更新')
    containers = [c for c in spec['template']['spec']['containers'] if c.get('name') == 'api']
    if len(containers) != 1:
        raise RuntimeError('控制面 API 容器不唯一')
    for key, expected in (('NEON_PUBLIC_PROXY_HOST', sql['host']),
                          ('NEON_PUBLIC_PROXY_PORT', str(sql['nodePort'])),
                          ('NEON_PG_TLS_MODE', 'verify-full')):
        items = [v for v in containers[0].get('env', []) if v.get('name') == key]
        if len(items) != 1 or 'valueFrom' in items[0] or items[0].get('value') != expected:
            raise RuntimeError('控制面公布的 SQL 地址、端口或 TLS 模式与实际入口不一致')


def require_node_port_free(port, services, purpose):
    for service in services:
        spec = service.get('spec', {})
        if spec.get('healthCheckNodePort') == port or any(item.get('nodePort') == port for item in spec.get('ports', [])):
            raise RuntimeError(purpose + ' NodePort 已被集群中的 Service 占用，尚未创建本次产品资源')


def require_sql_node_port_free(port, services):
    require_node_port_free(port, services, 'SQL')


def sql_wake_policy(site):
    policy = site.get('sqlWake', {'enabled': False})
    if not isinstance(policy, dict) or type(policy.get('enabled')) is not bool:
        raise RuntimeError('sqlWake.enabled 必须为布尔值')
    if not policy['enabled']:
        if len(policy) != 1:
            raise RuntimeError('未启用的 SQL 唤醒配置中存在残留项')
        return None
    bounds = {'brokerPort': (1024, 65535), 'proxyPort': (1024, 65535),
              'connectTimeoutSeconds': (5, 150), 'certificateDays': (1, 365)}
    required = {'enabled', *bounds}
    sql = site.get('sqlService')
    if not isinstance(sql, dict) or sql.get('type') not in ('NodePort', 'ClusterIP'):
        raise RuntimeError('启用 SQL 唤醒前须明确 SQL 入口')
    if sql['type'] == 'NodePort':
        required.add('externalTrafficPolicy')
        if policy.get('externalTrafficPolicy') != 'Local':
            raise RuntimeError('公开 SQL 首连要求显式声明 Local 流量策略')
    if set(policy) != required:
        raise RuntimeError('请声明代理端口、Broker 端口、连接时限和证书有效期')
    for name, (lo, hi) in bounds.items():
        n = policy[name]
        if type(n) is not int or not lo <= n <= hi:
            raise RuntimeError('无效的 SQL 唤醒设置 ' + name)
    return policy.copy()


def bind_sql_wake(site, values):
    """Derive the four charts from one frozen site policy before any mutation."""
    adapter, control, access = (values[k] for k in ('adapter', 'control', 'runtime-access'))
    proxy = values['core']['proxy']
    for section in (adapter, control, proxy):
        if 'sqlWake' in section:
            declared = section['sqlWake']
            if not isinstance(declared, dict) or set(declared) != {'enabled'} or declared['enabled'] is not False:
                raise RuntimeError('统一安装须从站点 sqlWake 派生，不能在单个 Chart 预置')
    if access.get('sqlWakeObservationEnabled', False) is not False or access.get('sqlWakeApiNamespace', '') != '':
        raise RuntimeError('站点尚未绑定，不能提前授予 SQL 唤醒观察权限')
    policy = sql_wake_policy(site)
    if policy is None:
        return None
    if (control['worker']['enabled'] is not True or proxy['enabled'] is not True or proxy['service']['type'] != 'ClusterIP'
            or proxy['legacyApiEnabled'] is not False or proxy['scaleToZero']['enabled'] is not False
            or control['api'].get('scaleToZeroEnabled', False) is not False):
        raise RuntimeError('SQL 首连需要独立的控制面进程和托管代理，不能复用旧的缩零路径')
    ns = site['namespaces']['workload']
    dns = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
    if not re.fullmatch(dns, ns) or access['workloadNamespace'] != ns:
        raise RuntimeError('SQL 服务命名空间与工作负载不一致')
    sql = validate_sql_service(site.get('sqlService'), control['service'])
    public = proxy['service']['public']
    if (sql['type'] == 'NodePort' and (public['enabled'] is not True or public['type'] != 'NodePort'
            or public.get('externalTrafficPolicy') != 'Local' or public.get('nodePort') != sql['nodePort'])):
        raise RuntimeError('公开 SQL 首连要求显式保留客户端来源的 Local 路由')
    if sql['type'] == 'ClusterIP' and (public['enabled'] is not False or public['type'] != 'ClusterIP'
                                       or 'externalTrafficPolicy' in public or 'nodePort' in public):
        raise RuntimeError('站点只允许集群内 SQL 入口')
    ingress = proxy.get('ingressPlacement', {})
    if not isinstance(ingress, dict) or set(ingress) - {'scope', 'controlPlaneTaint'}:
        raise RuntimeError('SQL 入口调度字段无效')
    scope = ingress.get('scope', 'Inherit')
    if scope not in ('Inherit', 'NodePort') or (scope == 'NodePort' and sql['type'] != 'NodePort'):
        raise RuntimeError('仅公开 NodePort 可单独选择 SQL 入口范围')
    if 'controlPlaneTaint' in ingress:
        taint = ingress['controlPlaneTaint']
        if (scope != 'NodePort' or not isinstance(taint, dict) or set(taint) != {'key', 'value'}
                or taint['key'] not in ('node-role.kubernetes.io/control-plane', 'node-role.kubernetes.io/master')
                or not isinstance(taint['value'], str) or len(taint['value']) > 63
                or not re.fullmatch(r'([A-Za-z0-9]([A-Za-z0-9_.-]*[A-Za-z0-9])?)?', taint['value'])):
            raise RuntimeError('SQL 入口仅可精确匹配控制面专用 NoSchedule 污点')
    # These ports are listeners in the corresponding chart, not site defaults.
    if policy['proxyPort'] == 8080 or policy['brokerPort'] in (8788, 8792, 8793, 8795):
        raise RuntimeError('SQL 唤醒专用端口与已保留的进程端口重叠')
    # The API release and its broker run together. Never infer their namespace
    # from the Runner access mode or the runtime-access chart's own release.
    api_namespace = site['releases']['control'].get('namespace', ns)
    if api_namespace != ns:
        raise RuntimeError('SQL 唤醒 API 与站点业务命名空间不一致')
    release = site['releases']['control']['release']
    prefix = (control.get('fullnameOverride') or release + '-control')[:50].removesuffix('-')
    if (access['apiServiceAccount'] != prefix + '-api' or access['workerServiceAccount'] != prefix + '-worker'):
        raise RuntimeError('SQL 唤醒观察授权与计算控制面的身份不一致')
    # No node, address, issuer, secret name, resource size or tenant policy in
    # the distribution. Names are stable only inside this immutable site.
    seed = [site['name'], ns, *(site['releases'][k]['release'] for k in ('control', 'adapter', 'core'))]
    suffix = sha(json.dumps(seed, separators=(',', ':')).encode())[:16]

    def name(kind):
        return 'sql-wake-' + kind + '-' + suffix

    def service(kind):
        return name(kind) + '.' + ns + '.svc'

    secrets = {kind: name(kind) for kind in ('bearer', 'ticket', 'adapter-server', 'adapter-client',
                                            'broker-server', 'broker-ca', 'adapter-ca')}

    def contains_reserved(v):
        if isinstance(v, dict):
            return any(contains_reserved(item) for item in v.values())
        if isinstance(v, list):
            return any(contains_reserved(item) for item in v)
        return isinstance(v, str) and v in reserved

    reserved = set(secrets.values()) | {name('broker'), name('adapter')}
    if contains_reserved(values):
        raise RuntimeError('新 SQL 身份与已使用的资源重名')
    account = adapter.get('fullnameOverride')
    if (not isinstance(account, str) or not re.fullmatch(r'[a-z](?:[-a-z0-9]{0,61}[a-z0-9])?', account)
            or account in ('default', access['apiServiceAccount'], access['workerServiceAccount'])):
        raise RuntimeError('SQL 适配器必须使用独立的工作负载身份')
    common = dict(enabled=True, connectTimeoutSeconds=policy['connectTimeoutSeconds'])
    route = dict(common, serviceName=name('adapter'), proxyPort=policy['proxyPort'],
                 proxyTokenSecret=secrets['bearer'])
    if sql['type'] == 'NodePort':
        # The Local data path cannot forward to a different node.
        proxy['workloadKind'] = 'DaemonSet'
    proxy['sqlWake'] = dict(route, caSecret=secrets['adapter-ca'])
    adapter['sqlWake'] = dict(route, brokerPort=policy['brokerPort'], brokerName=service('broker'),
                              brokerCASecret=secrets['broker-ca'], proxyTLSSecret=secrets['adapter-server'],
                              brokerClientTLSSecret=secrets['adapter-client'])
    control['sqlWake'] = dict(common, serviceName=name('broker'), brokerPort=policy['brokerPort'],
                              adapterServiceAccount=account,
                              adapterName=service('adapter'), ticketKeySecret=secrets['ticket'],
                              brokerTLSSecret=secrets['broker-server'])
    access['sqlWakeObservationEnabled'] = True
    access['sqlWakeApiNamespace'] = api_namespace
    return dict(names=secrets, adapter=service('adapter'), broker=service('broker'), days=policy['certificateDays'])


def verify_sql_wake_catalog(catalog, adapter):
    """A new VM must grant reads to the same Adapter as its owning release."""
    account = adapter.get('fullnameOverride')
    releases = catalog.get('releases')
    if not account or not isinstance(releases, list) or not releases:
        raise RuntimeError('缺少负责 SQL 路由的 Adapter 身份或发行规格')
    for release in releases:
        try:
            declared = release['creation']['vm']['generic_guest']['supply']['adapter_service_account']
        except (KeyError, TypeError):
            raise RuntimeError('计算目录缺少 Adapter 身份') from None
        if declared != account:
            raise RuntimeError('计算目录中每代 VM 的路由读取身份必须与 Adapter 一致')


def ready_control_policy(values, site):
    """Apply site features only when the standard install enables resource creation."""
    settings = values['api']
    pitr = site.get('pitrEnabled', settings.get('pitrEnabled', False))
    if type(pitr) is not bool:
        raise RuntimeError('pitrEnabled 必须为布尔值')
    settings.update(creationEnabled=True, pitrEnabled=pitr)
    values['dsga'].update(createEnabled=True, suspensionEnabled=True)
    if values.get('sqlWake', {}).get('enabled'):
        if not sql_wake_policy(site):
            raise RuntimeError('站点未声明 SQL 唤醒')
        values['dsga']['autoSuspensionEnabled'] = True


def safe_path(path):
    """先检查原始路径的每级目录，不能先 resolve 再判断链接。"""
    path = pathlib.Path(os.path.abspath(path))
    for item in (*reversed(path.parents), path):
        if item.is_symlink():
            raise RuntimeError('状态或发行输入不能经过符号链接')
    return path


def private_state(path, readonly=False):
    path = safe_path(path)
    if not readonly:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError('状态目录必须由当前用户独占，权限为 0700')
    return path


def lock_state(path, readonly=False):
    flags = os.O_RDONLY if readonly else os.O_RDWR | os.O_CREAT
    fd = os.open(safe_path(path / 'lock'), flags | os.O_NOFOLLOW, 0o600)
    file = os.fdopen(fd, 'r' if readonly else 'r+')
    # The caller owns only a successfully acquired lock. A contended
    # non-blocking flock keeps the local frame alive in its traceback.
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError('状态锁必须是当前用户独占的普通文件')
        fcntl.flock(fd, (fcntl.LOCK_SH if readonly else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        return file
    except BaseException:
        file.close()
        raise


def atomic_json(path, value):
    path = safe_path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.pending-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as file:
            json.dump(value, file, indent=2, ensure_ascii=False)
            file.write('\n')
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)
    return path


def input_manifest(site_file, config, tools=None):
    """散列内容，不记录凭据；Chart、引用值、目录、执行工具和发行二进制均入锁。"""
    site_file = safe_path(site_file)
    base = site_file.parent
    tools = pathlib.Path(tools or __file__).resolve().parent
    files = {'site': site_file, 'catalog': base / config['catalogTemplate']}
    for name in ('standard-source-lock.json', 'SHA256SUMS'):
        path = tools.parent / name
        if path.exists():
            files['release/' + name] = path
    ca_file = config.get('registryAccess', {}).get('caFile')
    if ca_file:
        if not pathlib.Path(ca_file).is_absolute():
            raise RuntimeError('仓库 CA 必须为显式绝对路径')
        files['registry-ca'] = pathlib.Path(ca_file)
    for name, entry in sorted(config['releases'].items()):
        files['values/' + name] = base / entry['values']
        chart = safe_path(base / entry['chart'])
        if not chart.is_dir():
            raise RuntimeError('发行 Chart 目录不存在：' + name)
        for path in sorted(chart.rglob('*')):
            safe_path(path)
            if path.is_file():
                files['charts/' + name + '/' + path.relative_to(chart).as_posix()] = path
    for label, directory in [('tools', tools), ('bin', tools.parent / 'bin')]:
        if not directory.exists():
            continue
        for path in sorted(directory.rglob('*')):
            safe_path(path)
            if path.is_file() and '__pycache__' not in path.parts and path.suffix != '.pyc':
                files[label + '/' + path.relative_to(directory).as_posix()] = path
    manifest = {name: sha(safe_path(path).read_bytes()) for name, path in sorted(files.items())}
    return {'sha256': sha(json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()), 'files': manifest}


class OperationContract:
    def __init__(self, site_file, config, report, tools=None, fresh=False):
        self.site_file, self.config, self.report, self.tools = site_file, config, report, tools
        current = input_manifest(site_file, config, tools)
        previous = report.get('inputSet')
        if previous is None and not fresh:
            raise RuntimeError('历史收据没有完整输入锁，仅可只读检查；不能直接接续变更')
        if previous is not None and previous != current:
            raise RuntimeError('原发行输入已变化，禁止在原操作中混用新 Chart、values 或工具')
        product = installed_product(current['files'], tools)
        if (not fresh and product) or 'productVersion' in report:
            recorded = {k: report[k] for k in ('productVersion', 'sourceLockSHA256') if k in report}
            if recorded != product:
                raise RuntimeError('Product receipt differs from the original release')
        report.update(product)
        report['inputSet'] = current

    def check(self, cluster_uid):
        if input_manifest(self.site_file, self.config, self.tools) != self.report['inputSet']:
            raise RuntimeError('发行输入在执行期间发生变化，已停止后续变更')
        previous = self.report.get('clusterUID')
        if not cluster_uid or previous is not None and previous != cluster_uid:
            raise RuntimeError('目标集群身份变化，禁止继续原操作')
        self.report['clusterUID'] = cluster_uid


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError('镜像检查禁止跨端点重定向')


def registry_options(config):
    registry = config['registry']
    # registry 字段仅为主机与可选端口，仓库项目属于镜像路径。
    if not re.fullmatch(r'[a-zA-Z0-9.-]+(?::[0-9]{1,5})?', registry):
        raise RuntimeError('请显式配置内网镜像仓库主机和端口')
    options = config.get('registryAccess')
    if not isinstance(options, dict) or options.get('scheme') not in ('http', 'https'):
        raise RuntimeError('必须显式声明 registryAccess.scheme；不再隐式使用 HTTP')
    if options['scheme'] == 'http' and options.get('allowPlainHTTP') is not True:
        raise RuntimeError('内网明文仓库必须显式允许 allowPlainHTTP')
    return registry, options


def verify_images(config, refs):
    """只做 V2 HEAD/令牌 GET；不推送、不降级 TLS、不读取容器运行时密码。"""
    registry, options = registry_options(config)
    base = options['scheme'] + '://' + registry
    context = ssl.create_default_context(cafile=options.get('caFile'))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(), urllib.request.HTTPSHandler(context=context))
    deadline = time.monotonic() + min(max(float(options.get('timeoutSeconds', 120)), 1), 300)
    accept = 'application/vnd.oci.image.manifest.v1+json,application/vnd.docker.distribution.manifest.v2+json,application/vnd.oci.image.index.v1+json,application/vnd.docker.distribution.manifest.list.v2+json'
    credentials = {}
    if options.get('usernameEnv') or options.get('passwordEnv'):
        names = [options.get('usernameEnv', ''), options.get('passwordEnv', '')]
        if not all(re.fullmatch('[A-Za-z_][A-Za-z0-9_]*', n) and os.environ.get(n) for n in names):
            raise RuntimeError('声明的仓库只读认证环境变量缺失')
        credentials['Authorization'] = 'Basic ' + base64.b64encode((os.environ[names[0]] + ':' + os.environ[names[1]]).encode()).decode()

    def request(url, headers=None, method='GET'):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError('镜像检查超过本次总时限')
        return opener.open(urllib.request.Request(url, headers=headers or {}, method=method), timeout=min(20, remaining))

    verified = []
    try:
        for ref in sorted(set(refs)):
            match = re.fullmatch(re.escape(registry) + r'/([a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*)@(sha256:[a-f0-9]{64})', ref)
            if not match:
                raise RuntimeError('所有镜像必须来自声明的仓库，且锁定 sha256 摘要')
            repo, pin = match.groups()
            url = base + '/v2/' + repo + '/manifests/' + pin
            headers = dict(credentials, Accept=accept)
            try:
                response = request(url, headers, 'HEAD')
            except urllib.error.HTTPError as error:
                challenge = error.headers.get('WWW-Authenticate', '')
                status = error.code
                error.close()
                if status != 401 or not challenge.lower().startswith('bearer '):
                    raise RuntimeError('镜像不可读，请检查仓库存在性、权限和摘要') from None
                fields = dict(re.findall(r'([a-zA-Z]+)="([^"\r\n]*)"', challenge[7:]))
                realm = urllib.parse.urlsplit(fields.get('realm', ''))
                # 令牌端点必须与仓库同源；其他认证拓扑应另行显式评审，不向任意地址发令牌请求。
                if realm.scheme != options['scheme'] or realm.netloc != registry or realm.username or realm.fragment:
                    raise RuntimeError('仓库令牌端点必须与显式仓库同源')
                query = urllib.parse.parse_qsl(realm.query) + [('service', fields.get('service', registry)), ('scope', 'repository:' + repo + ':pull')]
                token_url = urllib.parse.urlunsplit((realm.scheme, realm.netloc, realm.path, urllib.parse.urlencode(query), ''))
                with contextlib.closing(request(token_url, credentials)) as issued:
                    payload = issued.read(1024 * 1024 + 1)
                if len(payload) > 1024 * 1024:
                    raise RuntimeError('仓库令牌响应过大')
                value = json.loads(payload)
                token = value.get('token') or value.get('access_token')
                if not isinstance(token, str) or not token or '\n' in token or '\r' in token:
                    raise RuntimeError('仓库未返回可用的只读令牌')
                headers['Authorization'] = 'Bearer ' + token
                response = request(url, headers, 'HEAD')
            with contextlib.closing(response):
                if response.status != 200 or response.headers.get('Docker-Content-Digest') != pin:
                    raise RuntimeError('仓库未确认所需镜像的原始摘要')
            verified.append(ref)
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError):
        raise RuntimeError('镜像检查未确认；请检查内网仓库、CA、权限和原摘要') from None
    return verified


def preflight_image_references(config, values, catalog):
    """区分初步检查与实际使用，避免把未启用的兼容默认值当成部署依赖。

    values 会保留 Chart 的可选功能和历史兼容输入，单纯扫描全部字符串
    无法判断它们是否生成 Pod。初步检查这些值中已明确指向站点仓库的镜像。
    toolsImage 和运行时目录属于实际使用的直接合同，所有引用都必须检查，
    包括错误指向外部仓库的引用，不能在这里过滤掉。

    本函数不放行任何实际镜像：helmApply 在每次写入前仍从真实渲染结果
    收集 image 并调用严格的 verify_images。未启用字段只有在真正生成
    工作负载时才成为部署依赖；不能为了通过预检搬运无关镜像或关闭检查。
    返回的计数仅作诊断，不输出可能含操作者输入的原始字符串。
    """
    def collect(value):
        if isinstance(value, dict):
            return set().union(*(collect(item) for item in value.values())) if value else set()
        if isinstance(value, list):
            return set().union(*(collect(item) for item in value)) if value else set()
        return {value} if isinstance(value, str) and '@sha256:' in value else set()
    configured = collect(values)
    site_values = {ref for ref in configured if ref.startswith(config['registry'] + '/')}
    mandatory = collect(catalog) | {config['toolsImage']}
    return site_values | mandatory, len(configured - site_values)


def configure_compute_startup(settings, control):
    """只下发站点实测的等待预算，不允许用站点输入覆盖其他 Worker 发行参数。"""
    if 'worker' not in settings:
        return
    key = 'computeStartupTimeoutSeconds'
    worker = settings['worker']
    if (not isinstance(worker, dict) or set(worker) != {key}
            or type(worker[key]) is not int or not 1 <= worker[key] <= 2147483647):
        raise RuntimeError('worker 只接受 1 到 2147483647 之间的整数 computeStartupTimeoutSeconds')
    control['worker'][key] = worker[key]


def control_chart_sources(git, helm, control, control_tree):
    """两个仓库独立枚举，不要求 Helm 对象库碰巧拥有控制面仓的新树。"""
    import yaml

    def entries(repo, tree):
        if not re.fullmatch('[0-9a-f]{40}', tree):
            raise RuntimeError('Control Chart tree identity required')
        rows = git(repo, 'ls-tree', '-rz', tree).split(b'\0')
        if rows.pop() != b'':
            raise RuntimeError('Truncated Control Chart inventory')
        files = {}
        for row in rows:
            header, path = row.decode().split('\t', 1)
            mode, kind, oid = header.split()
            if (kind != 'blob' or mode not in ('100644', '100755') or not re.fullmatch('[0-9a-f]{40}', oid)
                    or path in files or '\\' in path or {'', '.', '..'} & set(path.split('/'))):
                raise RuntimeError('Invalid Control Chart entry')
            files[path] = (mode, oid)
        required = {'Chart.yaml', 'values.yaml', 'values.schema.json', 'templates/api.yaml',
                    'templates/worker.yaml', 'templates/realtime-credentials.yaml'}
        if not required <= files.keys():
            raise RuntimeError('Incomplete Control Chart')
        return files

    def metadata(repo, tree):
        value = yaml.safe_load(git(repo, 'show', tree + ':Chart.yaml'))
        if not isinstance(value, dict) or value.get('name') != 'neon-control-plane':
            raise RuntimeError('Unexpected Control Chart identity')
        return {k: v for k, v in value.items() if k not in {'version', 'home', 'sources', 'maintainers', 'keywords'}}

    maintained = git(helm, 'rev-parse', 'HEAD:charts/neon-control-plane').decode().strip()
    left, right = entries(helm, maintained), entries(control, control_tree)
    # 只沿用资格包入口允许的目录元数据例外。其他发行路径已有的整树相等要求继续生效。
    diff = {k for k in left.keys() | right.keys() if left.get(k) != right.get(k)}
    if (diff - {'Chart.yaml', '.helmignore', 'README.md'}
            or metadata(helm, maintained) != metadata(control, control_tree)):
        raise RuntimeError('Control Chart runtime differs between Helm and control-plane')
    return maintained, left, right


def verify_packaged_control_charts(bundle, git, helm, control, expected_helm, expected_control):
    """最终封包前复核两个实际目录和安装入口，不能仅检查源端模板。"""
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise RuntimeError('Duplicate standard site field')
        return obj

    def regular(path, directory=False):
        if path.is_symlink() or not (path.is_dir() if directory else path.is_file()):
            raise RuntimeError('Invalid packaged Control Chart path')

    def walk(root):
        result = {}
        for path in root.iterdir():
            if path.is_symlink():
                raise RuntimeError('Unexpected Control Chart link')
            if path.is_dir():
                for key, entry in walk(path).items():
                    result[path.name + '/' + key] = entry
            else:
                regular(path)
                data = path.read_bytes()
                oid = hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()
                result[path.name] = ('100755' if path.stat().st_mode & 0o111 else '100644', oid)
        return result

    regular(bundle, True)
    for directory in ('profiles', 'profiles/standard-site', 'charts', 'control-plane-chart',
                      'charts/neon-control-plane', 'control-plane-chart/neon-control-plane'):
        regular(bundle / directory, True)
    profile = bundle / 'profiles/standard-site/site.json'
    regular(profile)
    site = json.loads(profile.read_bytes(), object_pairs_hook=unique)
    if site['releases']['control']['chart'] != '../../control-plane-chart/neon-control-plane':
        raise RuntimeError('Unexpected standard Control Chart selection')
    if git(control, 'rev-parse', 'HEAD:charts/neon-control-plane').decode().strip() != expected_control:
        raise RuntimeError('Control Chart source changed')
    maintained, left, right = control_chart_sources(git, helm, control, expected_control)
    if (expected_helm != maintained or walk(bundle / 'charts/neon-control-plane') != left
            or walk(bundle / 'control-plane-chart/neon-control-plane') != right):
        raise RuntimeError('Packaged Control Chart differs from source')


def _standard_hash(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
        digest.update(chunk)
    return digest.hexdigest()


def standard_archive_members(root, inventory, source_lock):
    """从本次清单与源码锁复算包内成员。目录和权限也要核对，避免丢失 Helm 执行位。"""
    def regular(path):
        identity = path.lstat()
        if not stat.S_ISREG(identity.st_mode) or identity.st_nlink != 1:
            raise RuntimeError('Standard package requires distinct regular files')
        return identity

    if not stat.S_ISDIR(root.lstat().st_mode):
        raise RuntimeError('Invalid standard package directory')
    for path, expected in ((root / 'SHA256SUMS', inventory), (root / 'standard-source-lock.json', source_lock)):
        regular(path)
        if path.read_bytes() != expected:
            raise RuntimeError('Standard package inventory or source lock changed')

    def directory(path):
        return ('directory', stat.S_IMODE(path.lstat().st_mode), 0, None)

    members = {'neon-standard': directory(root)}
    computed = []
    for path in sorted(root.rglob('*')):
        relative = path.relative_to(root).as_posix()
        if any(c in relative for c in ('\n', '\r', '\\')):
            raise RuntimeError('Invalid standard package member name')
        name = 'neon-standard/' + relative
        if stat.S_ISDIR(path.lstat().st_mode):
            members[name] = directory(path)
            continue
        entry = regular(path)
        with path.open('rb') as stream:
            value = _standard_hash(stream)
        members[name] = ('file', stat.S_IMODE(entry.st_mode), entry.st_size, value)
        if relative != 'SHA256SUMS':
            computed.append(f'{value}  {relative}\n')
    if (''.join(computed).encode('utf-8') != inventory or
            members['neon-standard/SHA256SUMS'][3] != hashlib.sha256(inventory).hexdigest() or
            members['neon-standard/standard-source-lock.json'][3] != hashlib.sha256(source_lock).hexdigest()):
        raise RuntimeError('Standard package bytes differ from inventory')
    for name in ('helm', 'node', 'host-decommission-check'):
        item = members.get('neon-standard/bin/' + name)
        if not item or item[0] != 'file' or not item[1] & 0o111:
            raise RuntimeError('Missing executable standard runtime')
    return members


def verify_standard_archive(path, members):
    """独立重开压缩包并逐件验收。不解包或运行。只有通过检查的那一份字节可用于回执。"""
    import gzip
    import tarfile

    def identity(st):
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise RuntimeError('Invalid standard archive file')
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

    original = identity(path.lstat())
    seen = set()
    with path.open('rb') as stream:
        if original != identity(os.fstat(stream.fileno())):
            raise RuntimeError('Standard archive replaced')
        digest = _standard_hash(stream)
        stream.seek(0)
        with gzip.GzipFile(fileobj=stream, mode='rb') as plain:
            with tarfile.open(fileobj=plain, mode='r:') as packed:
                for item in packed:
                    if item.name not in members or item.name in seen or item.linkname or item.sparse is not None:
                        raise RuntimeError('Unexpected or repeated standard archive member')
                    kind, mode, size, expected = members[item.name]
                    required = tarfile.DIRTYPE if kind == 'directory' else tarfile.REGTYPE
                    if (item.type != required or item.size != size or item.mode != mode or
                            item.uid != 0 or item.gid != 0 or item.mtime != 0 or item.uname or item.gname):
                        raise RuntimeError('Standard archive metadata changed')
                    if kind == 'file':
                        with packed.extractfile(item) as body:
                            if _standard_hash(body) != expected:
                                raise RuntimeError('Standard archive member differs from inventory')
                    seen.add(item.name)
                end = packed.offset
            if seen != set(members):
                raise RuntimeError('Incomplete standard archive')
            # tarfile 在首个空块即停止。再读到 gzip 尾部，检查零填充和 CRC。
            plain.seek(end)
            padding = plain.read(tarfile.RECORDSIZE + 2 * tarfile.BLOCKSIZE)
            if len(padding) < 2 * tarfile.BLOCKSIZE or any(padding) or plain.read(1):
                raise RuntimeError('Invalid standard archive trailer')
        if original != identity(os.fstat(stream.fileno())) or original != identity(path.lstat()):
            raise RuntimeError('Standard archive changed during verification')
    return digest
