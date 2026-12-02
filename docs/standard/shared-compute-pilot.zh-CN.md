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
