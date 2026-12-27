# 在既有站点完成首个固定规格资格

资格试验沿用原站点的身份、存储、Scheduler、计算控制器和 Worker。专用 Helm Chart 只产生同一业务 namespace 的一个 immutable ConfigMap 和一个有限时长 Job。原公开目录的字节和服务绑定由准备工具读取。Job 在进程内使用一次性私有目录调用原项目创建入口。普通 API/Worker 持续读取各自原配置；其他租户无法在 capabilities 中选到这个私有 ID。

## 现场准备

用原安装收据和站点配置检查实际 release、API/Worker 镜像、公开目录 UID/摘要、节点及 Host Lease。命令只读 Kubernetes。

```sh
python3 -B tools/standard-compute-pilot.py inspect --site "$SITE" --receipt "$INSTALL_RECEIPT" --out "$OP/observed.json"
```

原 API 与 Worker 须运行同一合格的正式镜像，原创建开关已开放。由原 Host Owner 在指定允许节点取得完整 v11 域、真实系统 CPU 预留及原 Pod/VM placement。对于旧 v10，使用原 Scheduler 的显式原 placement 快照迁移；v5 的节点需先走它实际支持的原内存账本升级步骤。原 VM 的 CPU 合同继续按原出生解释。

通过公开产品创建单独的验收组织。记录实际创建者的 actor ID、当前原组织管理角色和创建事件。该组织只容纳命名的试验项目。由这个用户签发原产品支持的、限该组织且可写的 API key，保留其 key ID。使用一个同 namespace 的独立 immutable Secret，存放 `owner-token` 和一个新试验库的 `database-password`。Secret 名和 UID 进入私有请求。凭据不写入 Helm values 或 release 历史。

`neon-shared-compute-pilot/v1` 请求包含以下输入。

- `site` 取 `observed.json` 中的 `clusterUID`、`namespaceUID`、`revision`、`image` 和完整 `publicCatalog`。
- `nodes` 按节点名称索引，每项保留 `uid` 和 `leaseUID`。只选已具备 v11 CPU 域的原允许节点。
- `candidate` 沿用首个隔离出生的普通页规格结构。镜像、节点选择器、权限、存储和资格签发者沿用同 PG 版本的原 standard 行。实际数值由本次预算来源确定。
- `actor`、`ownerKeyID`、`organization`、`projectName`、`requestKey`、`project`、`expiresUnix` 共同限定这笔意图。requestKey 使用 `pilot-` 加 32 位随机十六进制。项目 ID 使用原控制面算法，等于 `prj_` 加 `SHA256(actor + NUL + "POST:/organizations/" + organization + "/projects" + NUL + requestKey)` 的前 16 位。有效期采用明示的 Unix 秒，最长 24 小时。
- `credentialSecret` 包含 `name` 和 `uid`。将正式发布器的 `image` 填入 `pilotImage`，其完整回执摘要填入 `pilotMaterialSHA256`。运行中的 CP 源码及正式镜像必须与该专用命令的来源相符。

```sh
python3 -B tools/standard-compute-pilot.py prepare --site "$SITE" --receipt "$INSTALL_RECEIPT" --request "$REQUEST" --package "$PACKAGE" --material "$PILOT_HARBOR_RECEIPT" --out "$OP/pilot-values.json"
helm template "$TRIAL_RELEASE" charts/neon-compute-pilot -n "$NS" --kube-version "$KUBE_VERSION" -f "$OP/pilot-values.json" > "$OP/rendered.yaml"
kubectl create --dry-run=server -f "$OP/rendered.yaml"
```

在原维护及组织 Owner 授权内，使用原 namespace 安装唯一试验 release，保留原 Helm 和 API 收据。

```sh
helm install "$TRIAL_RELEASE" charts/neon-compute-pilot -n "$NS" -f "$OP/pilot-values.json" --wait --wait-for-jobs --timeout 3m
kubectl -n "$NS" logs "job/neon-pilot-${REQUEST_KEY#pilot-}"
```

Job 没有 Service、Ingress、监听端口、迁移、建管理员、seed 或第二个 Worker。它复用原认证、组织配额、原请求幂等事务和一次性凭据生产者，只投递本次确定的项目。审计中的组织创建者、当前组织管理权、匹配的实际 API key 和原操作预算必须同时成立。认证回放或网络中断后保留同一 requestKey，先从原操作和 Job 回执核对接受情况。请勿通过另一个 key 重建尚未确认的原意图。

原 Worker 执行已冻结的操作。试验项目的数据和 VM 是新创建的，独占自己的 UID、初始资格、Runner、Host 和 Owner。用原 API/SQL 验证，随后使用 `compute-profile-export` 采集独立来源，并按正式发行步骤核验。公开 rollout 是独立维护动作。目录放行前的 resume 会由原 API 重新选择目录，首例证据应在当前出生上取得。清理试验项目须使用该组织的原产品删除和原生退役路径；卸载试验 Chart 只涉及它自己的 Job 和 ConfigMap。

## 同站点 VM5 普通页的单次私有资格

只在已有站点的专用验收组织内测试一个项目。公开目录及其他客户的规格保持原状。此入口使用单独的普通页合同，原有固定 VM6 仍用前述命令。它不需要重装站点。先核实同源控制面、Worker、支持普通页合同的专用试点命令及其发布证据。任何原件不全时停止。

1. 使用 `inspect-ordinary`，沿用原 `inspect` 的站点、安装收据和只写新文件的参数。核对原集群、发布、两项工作负载、公开目录与绑定的节点和租约。仅选择具备 CPU 预留及相应账本的原放置域。节点状态不证明实时余量，仍须核验宿主和 Kubernetes 两项预算。
2. 独立审核私有请求的精确字节和 SHA-256。使用下方完整字段合同。在 `prepare-ordinary` 中沿用上文 `prepare` 的参数，增加 `--request-sha256` 指定已审核的摘要。不得从站点设置覆盖请求或现场生成放行值。
3. 以同样参数运行 `verify-ordinary`，`--out` 指向刚生成的原文件。它重读现场并逐字节比较，禁止覆盖。三步只读集群。结果不代表用户授权、创建、启动或正式资格。只有后续独立授权才能对同一份文件进行服务端预演及一次性 Job 安装；保留原单和所有原始证据。

请求沿用专用组织、创建者、限定凭据和请求键规则。仅接受以下内容。

- `apiVersion` 为 `neon-shared-ordinary-compute-pilot/v1`。保留 `actor`、`ownerKeyID`、`organization`、`project`、`projectName`、`requestKey`、`expiresUnix`、`credentialSecret`、`pilotImage` 和 `pilotMaterialSHA256`，并绑定发行包 `standard-source-lock.json` 的 `sourceLockSHA256`。
- `site` 包含本次观察的 `clusterUID namespaceUID revision namespace release image api worker publicCatalog apiSecret serviceAccount` 原字段。只保存必要的名称、身份和摘要。各 `nodes` 条目沿用原 UID 和租约 UID。
- `candidate` 只包含 `postgresVersion region bounds default_bounds runner_floor runner_ceiling non_buffer_reserve_bytes outside_upper_bytes targets`。CPU、内存和 Runner 键与原目录合同一致。两轴都必须有范围。沿用原槽位、PG 原生启动和最大缓冲数、内核、镜像、存储、权限及采样策略。每个目标只含 `vm_memory_bytes`、`normal_memory_max_bytes`、`buffers`，前两项和 `outside_upper_bytes` 用正十进制字符串。缓冲数及 `non_buffer_reserve_bytes` 用正整数。每档须能独立作为初始档，普通页上限加外部预留必须在最低档内。
- `selection` 是该订单唯一允许的四项边界，必须落在候选许可内，可选固定或弹性。对外发行的 `computeSizing` 仍独立要求完整矩阵；私有试点不得替代该项审批。

试点子进程加载的专用副本只投影指定版本和区域的默认 `standard` 行。原行号、行数、其他规格和正式 Secret 不变。输出的 `neon-ordinary-compute-pilot/v1` 只用于对应版本的试点程序。原 Worker 仍须按冻结计划执行。真实首次启动、TLS SQL、取证及退役各自核验。未进入正式发布的试点规格不得假定可以恢复。
