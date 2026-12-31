# neon-core

Storage Controller、Broker、Safekeeper、Proxy 与内置对象存储。属于 [Neon Helm](../../README.md)。

当前完整产品使用[标准部署流程](../../docs/standard/README.zh-CN.md)及显式生成的站点 values；Chart 版本以 Chart.yaml 为准。配置由 values.schema.json 校验，不跳过校验。镜像按摘要锁定，凭据通过 Secret 引用，不在默认值中放现场密码、地址或 UID。

Helm 管理常驻对象；业务运行时及原生预算由对应所有者管理。升级保持原 release 身份，未知结果按[原操作接续](../../docs/standard/故障与接续.zh-CN.md)处理。CI 负责源码、渲染和打包检查，不能替代真实业务验收。

标准配置关闭重复的旧内置 Pageserver，由 neon-managed-pageserver 承载已选定的管理模式。minio-init 是创建 bucket 的一次 Job，不是第二套 MinIO 服务。静态 PG18 SQL 候选 dsga-core/public 只预载 neon 与 pg_stat_statements；该独立静态路径不等于受管 Compute 的物理内存资格。

## 按 SQL 首连恢复托管计算

`proxy.sqlWake.enabled` 默认关闭。启用前先核实锁定的 `global.componentImages.proxy` 包含 DSGA V1 客户端，且控制面、Adapter 的专用监听和授权均已就绪。保持 `proxy.enabled` 开启，关闭 `legacyApiEnabled` 和旧的 `scaleToZero.enabled`。沿用默认禁用的 `projectInfoCache`，Chart 同时关闭计算路由缓存。只在直接 TCP 来源通过 IP 策略、支持的角色完成密码认证后才可请求恢复。

在 `proxy.sqlWake` 下填写与 Adapter 的 `sqlWake` 同值的 `serviceName`、`proxyPort`、`proxyTokenSecret` 和 `connectTimeoutSeconds`。标准安装将两者放入同一工作负载命名空间。Adapter 服务端证书须覆盖 `<serviceName>.<命名空间>.svc`，代理只连接该名称和端口下的 HTTPS `/cplane/`，不回退到旧的 `authEndpoint`。超时采用控制面相同的 SQL 连接预算，范围 5 至 150 秒。

`proxyTokenSecret` 仅引用独立的 `proxyToken`，至少 32 个可见 ASCII 字符且无空白。另由 `caSecret` 只投射验证 Adapter 的 PEM `ca.crt`。不得复用旧 HTTP 凭据、客户端 SQL 证书、Adapter 服务端私钥或内部 Broker 信任材料。证书与令牌在启动时读取，轮换时应使用新 Secret 名称并核对新 Pod。用户侧原 SQL TLS 配置不变。

内部入口限 ClusterIP。公网必须显式声明 `proxy.service.public.externalTrafficPolicy=Local`。全新站点先核空命名空间与端口，在服务端拒绝接管已有 Service，创建后复核实际策略。升级时在服务端核查原 Service 归属、选择器、端口和 Local 策略，拒绝缺少现场证据的离线升级。关闭唤醒时保留已选的 Local 设置。

代理以 TCP 对端为准，拒绝 PROXY Protocol v2 和私网白名单绕过。Local 只限制节点转发，无法证明上游保留了来源。放行前必须从真实入口核实源地址、无中间代理或 SNAT，并确认流量仅到达有本地就绪代理的节点。重调度后也要满足这些条件。无法确认时保持关闭，不调整现有入口或绑定节点。

## SQL NodePort ingress

The native proxy defaults to a Deployment. For a public SQL wake site the
installer selects a DaemonSet using the original placement, TLS and resource
policy. Keep the legacy proxy API and Deployment scaler disabled. Each eligible
node needs room for a proxy. Rolling updates also need room for one surge pod.

On upgrade, first deploy the DaemonSet with the original Service and traffic
policy. Check the live EndpointSlices and source path for every advertised
address. Only then set the existing NodePort to Local, verify client identity
and enable SQL wake. A node without a local ready proxy cannot serve this path.
If coverage fails, restore the previous traffic policy before reducing coverage.

### Separate SQL ingress placement

A site with NodePort addresses outside the data workload pool can opt in with
`proxy.ingressPlacement.scope=NodePort` on the proxy DaemonSet. Only the proxy
omits the data pool's required affinity. The site node selector, OS, architecture,
resources, ports and TLS stay in effect. The default `Inherit` keeps all constraints.

If an existing SQL ingress node is a control plane node, administrators can
specify the observed `controlPlaneTaint.key` and `controlPlaneTaint.value` under
`proxy.ingressPlacement`. The generated toleration uses Equal and NoSchedule.
An empty value matches only an empty value. No other workload inherits this
permission. Check the site address inventory, pressure and capacity before opting in.
