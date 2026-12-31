# 控制面自动供应身份

仅部署SA/RBAC，无工作负载、预算、Token Secret或新执行器。用于Mac受限身份连接，以及后续同一控制面发行；平台namespace必须neon-control-*且与业务namespace分开。

API在业务namespace保留新建凭据并只读运行事实；Worker复用原创建Operation建立每VM Runner/Qualifier角色，保留Kubernetes原生防权限提升检查，不授bind/escalate。Qualifier只读117/118/119节点及实际Pod库存；原细粒度VM/配置/资格CM权由Worker绑定。Host lease只读精确三节点对象，平台策略CM只有Worker可写、原Agent另有get-only权限。

Worker具有业务namespace的CM更新权，是为原每VM State角色的合法委派；生产代码不把它用作预算写入口。跨namespace Pod list和kube-system pods/proxy GET的RBAC不能限定fieldSelector/动态Pod名，平台HTTP客户端仍固定原DaemonSet UID、节点、Pod身份、端口与GET。普通用户没有这些SA，不向浏览器传Token。

2026-11-08：21个权限对象渲染与真实server dry-run通过；master节点、错误Host对象及跨namespaceHost拒绝通过。日志在118 /data/neon-control-plane/runs/20261107-控制面重新启动/runtime-access-3b9106d1。此项不代表真实新项目/内存策略验收。

`fixedRunnerAccess.enabled` 用于 Host 与工作负载分属不同命名空间的站点。API 和 Worker 复用业务命名空间的现有身份。运行时命名空间单独创建 Qualifier 身份，节点名和 Host Lease 仍须精确匹配。Worker 只读取指定命名空间和 Role，并更新两个固定绑定。Runner 使用与 VM UID 和启动代际绑定的 ServiceAccount，获取相同的 Node 和 Host Lease 只读权限。Control 发行目录须引用安装后读回的 Role、绑定及两个命名空间 UID。

Agent 按租户命名空间管理 Owner Lease，并从专用运行时命名空间按名读取 Runtime Selection。Scheduler 在私有业务命名空间核验 Owner 和原调度记录。应用新发行或卸载前，按原业务入口完成本发行所属 VM 的退出、Owner 结算和验证，再撤销固定绑定。

## SQL 首连恢复的退场检查

SQL 首连唤醒默认关闭。开启时，标准安装从控制面 API 的发行命名空间派生 `sqlWakeApiNamespace`，禁止在站点单独预置。业务命名空间只增加一对专用 Role 和 RoleBinding，向实际 API 身份授予列出 Pod 和读取租约的权限。Runner 模式不决定 SQL 观察者的身份。

独立安装需显式提供 API 的实际命名空间，仅可选择业务命名空间，或在非固定模式下选择该图表的发行命名空间。禁止与默认账号、Worker 和同一命名空间的 Qualifier、Agent、Scheduler 共用身份。升级时检查绑定主体与 API Pod 身份一致。关闭时清空该字段并确认专用授权已移除，其他角色保持不变。

API 按原 VM 身份派生 Owner Lease 名，并分页核对所有 Pod 的属主。新权限仅含业务命名空间内的 `leases.get` 和 `pods.list`。这会允许读取该命名空间内已知名称的任意 Lease 和完整的 Pod 列表。若 Host Lease 也在这个命名空间，按名读取的范围也包括它们。要求隔离 Host Lease 的站点应使用现有的独立 Host 命名空间模式。

该选项只提供退场检查所需的权限。启用 SQL 首连恢复还需单独配置控制面、代理的身份与连接策略。若无法确认旧 Lease 和原属 Pod 已退出，API 拒绝签发恢复证明。
