# neon-adapter

Part of [Neon Helm](../../README.md). Version 0.1.0.

Read the [deployment](../../docs/DEPLOYMENT.md), [upgrade](../../docs/UPGRADE.md)
and [production gates](../../docs/PRODUCTION-GATES.md) before use. The explicit
lab profile is in [profiles/lab/neon-adapter.json](../../profiles/lab/neon-adapter.json).

All supported settings are documented inline in values.yaml and validated by
values.schema.json. Defaults intentionally require operator-supplied image locks
and Secret references. Do not use --skip-schema-validation.

Helm release names and namespaces come from stack/stack.json. Preserve their
identities during migration. CI lints, renders and packages this chart on Linux.

## managed实例的精确只读校验

`managedRuntimeRead.computes` 默认空列表，旧路由不增加权限。平台明确登记原Compute时，须成对给出 `serviceName: cp-16hex` 与 `configSecretName: 同名-config`；重复、跨实例配对及通配均拒绝。只给本namespace指定配置Secret和SQL Service的get，保留原Role其它规则；不读取业务凭据Secret、controlSigningSeed、Node，也不授list或写权限。此权限用于新版本managed路由核验真实VM/config/Service绑定，不代表原Native初始化、Proxy SQL或内存资格已经通过。实际路由注册仍须先取得原NativeProbe成功，缺失或Unknown必须拒绝。

## SQL 首连恢复

`sqlWake.enabled` 默认关闭。确认镜像支持专用监听后，开启此项并填全以下字段。原 HTTP 服务、探针和原有凭据继续使用。新增的 ClusterIP 只指向同一发行命名空间内的 Adapter，使用 TLS 1.3 和专用令牌。Adapter 用另一套双向 TLS 身份连接控制面 Broker。

| `sqlWake` 字段 | 站点配置 |
|---|---|
| `serviceName`、`proxyPort` | 专用 Service 短名称和监听端口，应与 Proxy 配置一致。名称和端口须分别避开旧 Service 名及 HTTP 端口。 |
| `brokerName`、`brokerPort` | API 的独立 Broker 服务 DNS 名和端口。名称须匹配服务端证书，不填协议、路径或 IP。 |
| `connectTimeoutSeconds` | API、Adapter、Proxy 共用的连接时限，取 5 至 150 之间的整数秒。 |
| `proxyTokenSecret` | 键 `proxyToken` 供 Proxy 与此监听共用，至少 32 字节，必须与原 HTTP 令牌不同。 |
| `proxyTLSSecret` | 键 `tls.crt` 和 `tls.key`。Proxy 访问 `https://<serviceName>.<发行命名空间>.svc:<proxyPort>/cplane/`，服务端证书须覆盖该 DNS 名。Proxy 单独配置信任根。 |
| `brokerClientTLSSecret` | 键 `tls.crt` 和 `tls.key`。客户端叶证书只能有一个 DNS SAN，须与 API 端配置的 `adapterName` 一致。 |
| `brokerCASecret` | 键 `ca.crt`，用于校验 API Broker 的服务端证书。 |

四项 Secret 均引用本发行命名空间中预先准备的不同对象。模板只读挂载所需键，不生成证书，不增加 ServiceAccount 权限。证书和信任根在进程启动时加载，轮换后按发行流程重启 Adapter。要停用时先让 Proxy 停止使用此入口，再关闭 Adapter 侧的 `sqlWake.enabled`。

此配置不代表实际恢复就绪。应另核 Proxy 和 Broker 的身份、网络访问策略、控制面的退场读取权限及目标实例的 `managedRuntimeRead.computes` 授权。恢复后沿用原 VM、配置和 SQL Service 校验。
