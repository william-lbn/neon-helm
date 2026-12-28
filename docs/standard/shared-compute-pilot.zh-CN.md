# 在既有站点完成首个固定规格资格

资格试验沿用原站点的身份、存储、Scheduler、计算控制器和 Worker。专用 Helm Chart 只产生同一业务 namespace 的一个 immutable ConfigMap 和一个有限时长 Job。原公开目录的字节和服务绑定由准备工具读取。Job 在进程内使用一次性私有目录调用原项目创建入口。普通 API/Worker 持续读取各自原配置；其他租户无法在 capabilities 中选到这个私有 ID。

## 现场准备

用原安装收据和站点配置检查实际 release、API/Worker 镜像、公开目录 UID/摘要、节点及 Host Lease。命令只读 Kubernetes。

```sh
python3 -B tools/standard-compute-pilot.py inspect --site "$SITE" --receipt "$INSTALL_RECEIPT" --out "$OP/observed.json"
```

原 API 与 Worker 须运行同一合格的正式镜像，原创建开关已开放。由原 Host Owner 在站点允许的节点池取得完整 v11 或 v12 域、真实系统 CPU 预留及原 Pod/VM placement。对于旧 v10，使用原 Scheduler 的显式原 placement 快照迁移；v5 的节点需先走它实际支持的原内存账本升级步骤。原 VM 的 CPU 合同继续按原出生解释。

### 资格池与实际调度

两种准备流程都从已安装的 standard 目录按版本、区域与原租约范围取交集。每个节点须符合原选择器、主机名、调度器、安装身份及有效租约。v11 使用原 CPU 账本。v12 还要求物理内存记账版本 1 和显式系统大页预留向量，缺失不能按零处理。池为空时不提供可批准的摘要。安装身份不明、成员变化、租约持有人或代次变化、预留策略或发布版本变化均需重新核实原计划。常规续租时间与用量不进入批准摘要。

`eligible` 只计算候选数量。实际 Host 保留、物理内存与 Kubernetes 可分配余量须由原调度器在分配时核准。资格池不代表可售容量，不能用节点池通过替代 SQL 或启动验收。准备期间不改公开目录。运行中的实例按原计划管理，禁止给已受理的旧单重新选址。

### 固定规格请求

通过公开产品创建单独的验收组织。记录实际创建者的 actor ID、当前原组织管理角色和创建事件。该组织只容纳命名的试验项目。由这个用户签发原产品支持的、限该组织且可写的 API key，保留其 key ID。使用一个同 namespace 的独立 immutable Secret，存放 `owner-token` 和一个新试验库的 `database-password`。Secret 名和 UID 进入私有请求。凭据不写入 Helm values 或 release 历史。

`neon-shared-compute-pilot/v1` 请求包含以下输入。

- `site` 取 `observed.json` 中的 `clusterUID`、`namespaceUID`、`revision`、`image` 和完整 `publicCatalog`。
- 新请求从 `observed.json` 的 `placementPools` 选择对应的 PostgreSQL 版本和区域，使用该行的 `placementSHA256`，同时绑定发行包中 `standard-source-lock.json` 的 `sourceLockSHA256`。不填节点名。由调度器在整组可用主机中分配。
- 既有显式 `nodes` 保留历史语义，固定规格仍仅限原批准的 v11 节点，不能借旧批准使用新节点。禁止同时指定两种选择。已有固定规格请求按原命令和原参数处理，不追加自动选择的批准字段。
- `candidate` 沿用首个隔离出生的普通页规格结构。镜像、节点选择器、权限、存储和资格签发者沿用同 PG 版本的原 standard 行。实际数值由本次预算来源确定。固定普通页路径不得套用 Compact 专用内核或出生策略，后者须先取得独立的完整资格。
- `actor`、`ownerKeyID`、`organization`、`projectName`、`requestKey`、`project`、`expiresUnix` 共同限定这笔意图。requestKey 使用 `pilot-` 加 32 位随机十六进制。项目 ID 使用原控制面算法，等于 `prj_` 加 `SHA256(actor + NUL + "POST:/organizations/" + organization + "/projects" + NUL + requestKey)` 的前 16 位。有效期采用明示的 Unix 秒，最长 24 小时。
- `credentialSecret` 包含 `name` 和 `uid`。将正式发布器的 `image` 填入 `pilotImage`，其完整回执摘要填入 `pilotMaterialSHA256`。运行中的 CP 源码及正式镜像必须与该专用命令的来源相符。

```sh
python3 -B tools/standard-compute-pilot.py prepare --request-sha256 "$REQUEST_SHA256" --site "$SITE" --receipt "$INSTALL_RECEIPT" --request "$REQUEST" --package "$PACKAGE" --material "$PILOT_HARBOR_RECEIPT" --out "$OP/pilot-values.json"
helm template "$TRIAL_RELEASE" charts/neon-compute-pilot -n "$NS" --kube-version "$KUBE_VERSION" -f "$OP/pilot-values.json" > "$OP/rendered.yaml"
kubectl create --dry-run=server -f "$OP/rendered.yaml"
```

由独立审阅记录提供请求文件的 REQUEST_SHA256。安装前再次使用原输入复核站点与候选池，确保重新渲染结果和原文件一致。复核失败立即停止。只在原维护及组织 Owner 授权内，使用原 namespace 安装唯一试验 release，保留原 Helm 和 API 收据。

```sh
python3 -B tools/standard-compute-pilot.py verify --request-sha256 "$REQUEST_SHA256" --site "$SITE" --receipt "$INSTALL_RECEIPT" --request "$REQUEST" --package "$PACKAGE" --material "$PILOT_HARBOR_RECEIPT" --out "$OP/pilot-values.json"
helm install "$TRIAL_RELEASE" charts/neon-compute-pilot -n "$NS" -f "$OP/pilot-values.json" --wait --wait-for-jobs --timeout 3m
kubectl -n "$NS" logs "job/neon-pilot-${REQUEST_KEY#pilot-}"
```

Job 没有 Service、Ingress、监听端口、迁移、建管理员、seed 或第二个 Worker。它复用原认证、组织配额、原请求幂等事务和一次性凭据生产者，只投递本次确定的项目。审计中的组织创建者、当前组织管理权、匹配的实际 API key 和原操作预算必须同时成立。认证回放或网络中断后保留同一 requestKey，先从原操作和 Job 回执核对接受情况。请勿通过另一个 key 重建尚未确认的原意图。

原 Worker 执行已冻结的操作。试验项目的数据和 VM 是新创建的，独占自己的 UID、初始资格、Runner、Host 和 Owner。用原 API/SQL 验证，随后使用 `compute-profile-export` 采集独立来源，并按正式发行步骤核验。公开 rollout 是独立维护动作。目录放行前的 resume 会由原 API 重新选择目录，首例证据应在当前出生上取得。清理试验项目须使用该组织的原产品删除和原生退役路径；卸载试验 Chart 只涉及它自己的 Job 和 ConfigMap。

## 同站点 VM5 普通页的单次私有资格

只在已有站点的专用验收组织内测试一个项目。公开目录及其他客户的规格保持原状。此入口使用单独的普通页合同，原有固定 VM6 仍用前述命令。它不需要重装站点。先核实同源控制面、Worker、支持普通页合同的专用试点命令及其发布证据。任何原件不全时停止。

1. 使用 `inspect-ordinary`，沿用原 `inspect` 的站点、安装收据和只写新文件的参数。核对原集群、发布、两项工作负载、公开目录与绑定的节点和租约。仅选择具备 CPU 预留及相应账本的原放置域。节点状态不证明实时余量，仍须核验宿主和 Kubernetes 两项预算。
2. 独立审核私有请求的精确字节和 SHA-256。使用下方完整字段合同。在 `prepare-ordinary` 中沿用上文 `prepare` 的参数，使用 `--request-sha256` 指定已审核的摘要。不得从站点设置覆盖请求或现场生成放行值。
3. 以同样参数运行 `verify-ordinary`，`--out` 指向刚生成的原文件。它重读现场并逐字节比较，禁止覆盖。三步只读集群。结果不代表用户授权、创建、启动或正式资格。只有后续独立授权才能对同一份文件进行服务端预演及一次性 Job 安装；保留原单和所有原始证据。

请求沿用专用组织、创建者、限定凭据和请求键规则。仅接受以下内容。

- `apiVersion` 为 `neon-shared-ordinary-compute-pilot/v1`。保留 `actor`、`ownerKeyID`、`organization`、`project`、`projectName`、`requestKey`、`expiresUnix`、`credentialSecret`、`pilotImage` 和 `pilotMaterialSHA256`，并绑定发行包 `standard-source-lock.json` 的 `sourceLockSHA256`。
- `site` 包含本次观察的 `clusterUID namespaceUID revision namespace release image api worker publicCatalog apiSecret serviceAccount` 原字段。只保存必要的名称、身份和摘要。自动选择使用同一次观察的 `placementSHA256` 替代 `nodes`，由工具按实时身份展开。已有显式批准的节点和租约 UID 不扩围。
- `candidate` 只包含 `postgresVersion region bounds default_bounds runner_floor runner_ceiling non_buffer_reserve_bytes outside_upper_bytes targets`。CPU、内存和 Runner 键与原目录合同一致。两轴都必须有范围。沿用原槽位、PG 原生启动和最大缓冲数、内核、镜像、存储、权限及采样策略。每个目标只含 `vm_memory_bytes`、`normal_memory_max_bytes`、`buffers`，前两项和 `outside_upper_bytes` 用正十进制字符串。缓冲数及 `non_buffer_reserve_bytes` 用正整数。每档须能独立作为初始档，普通页上限加外部预留必须在最低档内。
- `selection` 是该订单唯一允许的四项边界，必须落在候选许可内，可选固定或弹性。对外发行的 `computeSizing` 仍独立要求完整矩阵；私有试点不得替代该项审批。

试点子进程加载的专用副本只投影指定版本和区域的默认 `standard` 行。原行号、行数、其他规格和正式 Secret 不变。输出的 `neon-ordinary-compute-pilot/v1` 只用于对应版本的试点程序。原 Worker 仍须按冻结计划执行。真实首次启动、TLS SQL、取证及退役各自核验。未进入正式发布的试点规格不得假定可以恢复。

## 小规格首次启动的独立材料

普通页小规格由发行端给出已审核的资源组合，站点只选区域、数据库版本和规格 ID。每次资格验证只对应一个组合。产品可提供多种组合，正式目录的资源范围、自动伸缩与实际调度仍各自验收。不要把资格试验范围写成租户默认值。

先用原 `inspect` 取得对应区域和主版本的可用池。使用独立审批的 `neon-shared-compact-compute-pilot/v1` 请求。沿用普通页的完整 `site`、组织和用户、项目名、项目 ID、请求键、到期时间、专用凭证引用、程序镜像、来源锁及验收回执摘要。另给出 `placementSHA256` 与 `compactReleaseSHA256`。只接受 `candidate` 的 `id`、`postgresVersion` 和 `region`。禁止传入 `nodes` 或覆盖发行参数。节点或租约身份变化时停止，重新核对池和原订单。

发行描述采用 `neon-compact-compute-material/v1`。以下内容须来自同一次被核准的构建与发布。

- `sourceLockSHA256` 对应正在运行的站点来源锁。`runner` 和 `qualifier` 完整引用继承同版原目录。`guest`、`kernel` 使用各自原仓库的新摘要。`guestManifestSHA256` 和 `kernelManifestSHA256` 取自回读的清单原始字节。
- `assemblySHA256` 指向装盘回执。描述文件的同一目录须保留 `assembly-receipt.json`、`assembly-inputs.json`、`normal-readback.json`、`dsga-normal-system-source.json`、`native-build.json`、`guest-manifest.json` 和 `kernel-manifest.json`。这些文件不含凭据。不得用重编码后的清单代替原件。
- `shape` 由发行审核决定。规格身份为 `id postgresVersion`，数量为正整数 `cpuMilli memoryMiB memorySlotBytes runnerMemoryBytes`。配套的 `budget resourceLimits compactBoot postgresBirth split` 沿用控制面和 Guest 原协议，十进制字符串与整数严格区分。每个档位单独核对 CPU 权益、VM 内存、Runner 预留、普通页角色上限、PG 缓冲、并发数、内核和原生程序。

按既有站点命令传入 `--site --receipt --request --request-sha256 --material --package --out`，另用 `--compact-release` 和 `--compact-release-sha256` 传入描述文件和单独核准的摘要。`prepare-compact` 只新建私有 values。`verify-compact` 使用相同参数重新读取现场并逐字节核对该文件。两步都不会启动 Job 或下单。控制面只接受对应的 `neon-compact-compute-pilot/v1` 合同，原站点与原目录不变。正式执行仍须核实新单授权、实时双预算与原账，实测调度、内核身份、PG 就绪、TLS SQL 和退役结清。

### 已受理的 Compact 如何接续首次 SQL

验收人员在原资格站点使用 `tools/standard-compact-acceptance.py`。工具只有 `observe` 和 `sql` 两个动作，必须使用原试点的组织级凭据和原受理记录。不会调用创建、重试、唤醒或退役接口。受理结果不明时先按原请求键找回操作。不能为取得普通创建流程的文件再建一个项目。

- 两步共用 `--site`、`--receipt` 指向原站点配置和 install/receipt.json。输入 `--request`、`--values`、`--accepted` 分别为试点原请求、已核准的私有 values JSON 和原 Job 输出的受理 JSON。分别通过同名加 `-sha256` 的选项提供独立确认的原件摘要。使用原文件，不重排 JSON。
- `--credentials` 指向原验收人员独占的私有凭据目录。仅使用制作原试点凭证时保留的 owner-token 与 database-password 两份普通文件，目录权限 0700，文件权限 0600 或 0400。站点核对原凭证 UID 和不可变标志。凭据不放入参数、日志、Chart、发行原件或归档。原凭证、HTTPS 站点或访问权限不可用时停止。
- 先用 `observe` 读取原操作。创建成功时逐项核对八步、原写端点、分支、入站保护、实际 CPU 和内存，再保存 operation.json。现场保存位置由原安装目录的父目录、compact-acceptance 与操作号唯一确定。不会选择其他端点。尚未完成时仅允许继续查询原号。
- 只对已授权且尚未发出 SQL 的新资格单使用 `sql`，另给出 `--confirm-sql-for` 原操作号和 `--operation-sha256` 上一步回执摘要。依次读取真实主版本、创建独立验收表、写入一万行、再查询行数、合计和有序校验值。每次通过产品原 query 路径核对本次代理连接实际返回的 `proxy_tls_mode`。缺失、降级、更换 VM、关闭或响应不明立即停止。
- `observe` 报告 NOT_STARTED、INCOMPLETE、UNCONFIRMED、UNSEALED 或 PASS。只有第一种允许进入首次 SQL。已有 SQL 目录时不得删除标记再发。中断后以原操作、每项 intent 与回执核对真实提交情况。缺失终态仍属未通过。不得重放写入、补造旧单或把无关闭记录当作 SQL 成功。
- 发行清单中 operation 与 sql 两项分别引用本次 operation.json 和 sql/receipt.json。用同一 VM 的原导出核验后才允许签发。私有验收凭据和操作细节不得进入用户安装包。

该流程不能证明动态伸缩、跨主机迁移、资源结清或从零安装成功。验收完成后仍按平台原流程退役并查账。
