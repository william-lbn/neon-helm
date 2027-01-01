# Neon Helm 标准部署与验收

当前通用方案按[架构与边界](架构与边界.zh-CN.md)、[故障与接续](故障与接续.zh-CN.md)、[发行与文档](发行与文档.zh-CN.md)分层维护。下述原验收结果是历史事实，新工具的检查另列归档。

## 4.0.3 分集群最终验收

最终产品化发布和端到端验收统一使用 `v0.1`。架构标识为 `4.0.3`。冻结时在总清单和各分集群发行锁中写入 `productVersion`，关联六条 GitHub 维护线的提交、同提交 CI、镜像摘要、Chart 版本和站点清单修订。每份安装、PG17 与 PG18 业务、B6、B9、回滚和恢复回执都记录 `v0.1` 及实际使用的发行锁摘要。

在 `package-standard-site.py` 建包和 `package-qualified-site-successor.py` 的准备、正式打包阶段使用 `--product-version v0.1`。分集群各包的 `standard-source-lock.json` 与安装收据必须能追溯到总清单中的同一构建。同一产品版本的修复按独立构建号和新摘要追踪。回滚记录实际来源版与目标版，恢复后复验同一套 `v0.1` 制品。两版业务、B6、B9 和回滚恢复都通过后，按最终冻结清单发布 `v0.1`。

## 两种部署拓扑的必验要求

**同一套 Helm 必须同时支持单集群研发和多集群生产。** 以产品能力、数据归属和生命周期划分组件。站点清单决定角色部署到哪些集群、命名空间和故障域。两种拓扑共用同一版源码、Chart、镜像摘要、配置模型和部署入口。禁止维护研发专版、硬编码集群数量或通过关闭安全与一致性校验适配单集群。

| 分层 | 设计与实现要求 | 端到端验收依据 |
| --- | --- | --- |
| 产品与服务 | 从用户创建项目、选择计算、连接数据库、缩零唤醒到退役，明确每个操作的 API、执行者、状态归属、失败处理和对外结果。 | 同一用户用例在两种拓扑均可完成。用户无需指定集群、节点或内部服务地址。 |
| 组件与数据 | 按独立升级、扩缩、权限和故障边界组织 Chart。说明每个组件负责的状态、依赖、就绪条件、数据保留和恢复顺序。 | SQL 路由唯一，计算按用户边界运行。WAL、在线存储、对象持久层能完成写入、读取和恢复。管理和观测故障可定位。 |
| 站点与连接 | 站点清单将角色映射到一个或多个实际目标。集中解析集群身份、命名空间、服务端点、证书、访问权限、存储与资源预算。 | 同集群用受控的本地服务发现，跨集群用显式发布的可达端点。校验对端身份与授权，拒绝缺失、歧义、证书不匹配和错误站点。 |
| Helm 与编排 | 统一入口按依赖图生成安装单元与 values。共享 CRD、控制器、权限和入口逐项指定唯一管理方。组件只消费已声明的依赖。 | 同一目标重复执行不重复创建资源。升级或撤销单个角色不误改共享对象。部分失败能按原操作继续或回退，卸载按依赖逆序执行。 |

使用同一次冻结的 `v0.1` 制品分别从空环境部署并验收。每种拓扑独立记录站点修订、集群身份、实际版本、发行锁摘要、用户操作号、数据校验和资源结算。两种站点的配置和派生计划可不同，运行的组件必须能追溯到同一发行清单。

- **单集群研发**　全部必需角色落在同一 Kubernetes 集群。验证同址资源隔离、共享对象只创建一次、服务发现、限额、部分升级、回滚和完整卸载。不得依赖上次安装的对象或额外集群。
- **多集群生产**　按实际角色和故障域分布部署，四集群为参考。验证跨集群发现、TLS、最小权限、依赖不可达时的保护、重连与恢复。变更组件落点时复核状态归属和路由，按迁移计划切换有状态服务。
- **统一放行**　两种拓扑分别用 PG17、PG18 从真实前端贯通选配、创建、TLS SQL 读写、伸缩、缩零唤醒、数据恢复与退役。按实际部署执行升级、回滚、恢复和复验。B6、B9 仍在多集群生产拓扑的双版基础业务通过后专项签收。仅渲染、旧单集群记录或一套拓扑的结果都不能替代另一套现场证据。

[历史验收报告](acceptance-20261124.zh-CN.md)记录了当时单集群的清理、空环境安装和 PG17、PG18 业务结果。下文命令对应当前发行工具的能力。分集群编排、复验和回滚仍需交付，不能将同一份单集群参数分别在每个目标上执行。

**部署以站点清单为准。** 计算与 SQL 入口、在线存储、对象持久层、管理与观测是四类逻辑角色。四集群仅为参考。版本化的站点清单将角色、组件、副本和故障域映射到实际目标。拆分或合并落点时，重新验证隔离、容量、网络、证书和恢复边界。禁止在 Chart 和脚本中写死集群数量、地址、节点或用户规格。

| 顺序 | 必须完成的工作 | 通过依据 |
| --- | --- | --- |
| 1　研发首验 | 按 B7 用户选配与弹性、B8 五项服务、B1/B2 故障与恢复、B3/B4 大页与内存归还、B5 预热与交接补齐缺口。保留 C1、C2 的双版基础证据 | 每笔请求能追溯到实际分配、业务结果和结清。研发期间保存计时与诊断，B6、B9 两项专项保持待验 |
| 2　分域交付与冻结 | 在标准 Helm 入口按角色和目标集群拆分 Chart、配置生成、安装、升级、卸载、恢复和回滚脚本。定义每个组件的依赖、输入输出、健康判据和失败续接点 | 依赖图无环，目标身份可核实，支持空环境安装。冻结六条维护线的 GitHub 提交和同提交 CI、镜像摘要、Chart、发行锁及站点修订。私有绑定留在站点侧 |
| 3　清场与重装 | 先外置验收原件，按项目归属退役并核账，按依赖逆序卸载旧环境，清除项目资源和数据。保留明确的共享平台基线 | 独立验空后，按冻结清单和依赖顺序从零部署。逐域核实运行身份、实际镜像与跨域连接。目标不符或写入结果不明时停在原操作 |
| 4　双版业务复验 | PG17、PG18 分别从真实前端新建业务，复验 C1、C2 和上述五组功能 | 同一冻结版本和站点修订下，两版均须通过。关联用户选择、API、调度、VM、TLS SQL、WAL、对象读写、权限隔离和资源归还。保留两套独立证据 |
| 5　最终专项 | 仅在第 4 步双版通过后执行 B6、B9 | B6 验跨主机迁移、源端隔离、单一路由、会话与数据一致及失败恢复。B9 在目标拓扑验性能、稳定性、资源收益、降级和可观测性，使用同口径基线与正式样本 |
| 6　回滚与恢复 | 按组件依赖执行真实回滚，核实服务、数据和账本兼容性，再恢复目标版本并复验受影响业务 | 记录实际修订、结果和恢复时间。B6、B9 仍是最终放行必过项。变更冻结输入时重新锁定并复验影响范围 |

每阶段按发行锁、站点修订、角色、PG 版本、场景和原操作号关联证据。安装记录、历史样本或离线测试不能替代本轮业务结果。凭据与原始运维记录只保存在受控环境。

## 站点边界与前置

启用内网对象入口时，在标准站点输入中声明 `consolePublicOrigin`，并在 `objectEntrances` 中按需提供 `s3` 或 `minioConsole`。各入口的 `origin` 为私有 HTTPS 根地址，带显式的 `nodePort`；所有公开 Service 的端口均须独占。`minioConsole` 另需 `sourceCIDRs` 与 `nodeName`。管理地址使用独立主机名或 IP，解析到该节点的 InternalIP，且 Kubernetes 主机名标签与 `nodeName` 相同。入口的 TLS Secret UID、CA 摘要和地址分别记录在原部署回执的 `s3Access`、`minioConsoleAccess`。将对应公有根证书 `pki/s3-root.crt` 或 `pki/minio-console-root.crt` 分发给需要的内网客户端。

应用 SDK 使用开通分支时颁发的端点、访问密钥、签名区域与 path-style 地址；分支端点形如 `https://<S3 主机>:<端口>/s3/<branch>`。TLS 监听转发到原应用 S3 服务。MinIO 管理员使用原 MinIO Secret 的凭据和自己的管理地址。MinIO 的后端存储地址保持集群内可达；其原始 S3 分享链接的可达范围取决于该地址。管理端口不颁发应用分支密钥。

历史验收采用一个 RKE2 集群和 5 个 worker；这不是通用方案的主机或节点数量要求。当前发行资格要求 Kubernetes 1.36，并在输入显式声明 kubernetesMinor；其他小版本需要独立资格，不能仅改版本开关。当前资格范围为 linux/amd64、KVM、声明的本地存储与内网镜像仓库。内置 MinIO 使用明确许可的实验 HTTP 配置；Compute 管理和 SQL 客户端分别校验 CA 与 verify-full。这不是生产 HA、全链路 TLS、外部 S3 或多站点共享 Host 域的验收。

平台先提供 Kubernetes 管理凭据、Ready/可调度且有 KVM 资源的 worker、网络附件 CRD、共享 cert-manager、实际 StorageClass 和可用的 Harbor 摘要镜像。系统组件按当前原生发行使用 kube-system/neonvm-system；产品空间可配置，独立平台空间沿原生协议采用 neon-control-*。所有普通 Pod（包括 init container）必须有明确的内存硬限；入口检查实际值，缺失时拒绝初始化，不能以估算容量填平。

管理节点需要 Python 3.12+、PyYAML、OpenSSL 和 kubectl。发布包携带固定版本 Linux Helm、Node 及已通过原生 SDK 测试的 Host 核验工具。Harbor 与这些平台前置由运维明确配置，不属于卸载时可删除的 Neon 数据。

## 构建与安装

从包内 profiles/standard-site/site-input.example.json 复制并填写显式输入。standard-init.py 拒绝覆盖既有站点，生成的 /secure/site-config/site.json 声明 kubeconfig、clusterDomain、namespace、registry、存储根目录、Host 开销策略、工具镜像、9 个 release 的 Chart/values 和发行目录模板。IP、路径和运行规格是可替换的站点输入；程序不写死 worker 名单或拼接实验池标签。

控制面 Chart 来自 control-plane 对应提交的 charts/neon-control-plane。禁止用 Helm 仓库中旧的同名 Chart 替代。先提交源码，再以 package-standard-site.py 的 --control-plane-source、--runtime-bin、--host-proof 和 --out 组装包；包内 standard-source-lock.json 与 SHA256SUMS 固定源码、实际测试及二进制摘要。Go 工具的上下文生成器位于 tools/host-decommission/context.py，必须使用干净且精确的 Autoscaling 提交。

推荐一次入口：填写显式输入后，执行 bash tools/standard-up.sh /secure/site-input.json /secure/new-site-operation。操作目录必须全新；失败后保留 config、install 和原回执，不重复执行包装器。

需要逐层核对时，可按下面的等价分步流程操作。解包后检查摘要，在管理节点执行：

```bash
cd neon-standard
sha256sum -c SHA256SUMS
export PATH="$PWD/bin:$PATH"
python3 -B tools/standard-init.py --config /secure/site-input.json --out /secure/site-config
python3 -B tools/standard-site.py install --site /secure/site-config/site.json --state /var/lib/neon/site-install
```

当前发行内置对象存储使用 HTTP。内网使用时需要在输入中显式设置 allowLabHTTPObjectStorage: true；false 会在生成阶段直接拒绝，不进入集群变更。仓库协议与对象存储协议分别声明，二者不是同一个开关。

默认控制台与 MinIO 使用 ClusterIP，不预占固定 NodePort。控制台如需 NodePort，在输入 consoleService 中明确声明 type 与 nodePort；节点 IP 由访问方选择。对象存储区域由 objectStoreRegion 声明，区域和可用区不从实验主机名称推导。组件资源和持久卷容量等细项可在生成的 values 中于首次安装前确定；完整输入锁会拒绝安装接续时混入修改后的值。

新站点默认也仅通过集群内部 Proxy 提供 PostgreSQL；`sqlService` 可显式选择 `{"type":"ClusterIP"}`。要公开给内网 SQL 客户端，设置 `{"type":"NodePort","host":"pg.site.example","nodePort":31543}`，其中 host 使用站点真实可达 DNS 或 IPv4 地址。安装前核对控制台端口与集群现有 Service 的端口占用，生成的 API 连接信息与原 PostgreSQL Proxy TLS 证书使用同一 host，客户端导入站点 Proxy CA 以 `sslmode=verify-full` 验证。原公开 Proxy Service 仍走 PostgreSQL TCP，端点选择协议不变。已有冻结 `site.json` 依据自己的旧入口配置接续。

state 必须是本机所有、权限 0700 的专用目录。先为独占环境选择新的目录；不要把生产或另一站点的 namespace 声明为待清理范围。

入口先确认没有旧 release、VM、Host 域或产品 PV，再生成全新密码、标准 Base64 幂等密钥、存储签名材料与证书。Namespace 的 Helm 归属只允许绑定本次入口已创建、UID 匹配的对象，不接管其他站点。

入口先创建各自 release 的依赖对象，读取新的 Service/Secret UID 后完成存储接线；管理 CA 只向 Agent 投影公钥。随后动态发现当前 worker，按原 Node UID 创建新 Lease、读取真实 capacity/allocatable、应用声明的预留与开销，准备私有 socket、预热 Agent、检查普通 Pod 硬限、冻结首次 CAS 输入。Host 账本确认后才生成新发行目录并开启控制面创建与暂停。KVM 资源使用 Kubernetes Quantity 解析，接受合法的 1k 表达。

每次实际 Helm 渲染均检查使用的镜像来自声明的 Harbor 并按 digest 可用；不能用节点缓存代替仓库可用证明。当前发行默认使用主 CNI，不部署旧的额外 VXLAN；Controller 启动仍需要的 IPAM 配置附件保留。

## 内网控制台 HTTPS

在新站点输入中设置 `consolePublicOrigin` 为内网客户端实际访问的 HTTPS Origin。使用 NodePort 时，同时在 `consoleService` 指定 `type: NodePort` 及相同的 `nodePort`。使用 ClusterIP 时需要站点已有通向此 Service 的通路。可选用内网 DNS 或可路由的 IP。安装会为实际主机生成对应的 DNS 或 IP SAN，将 Web 与 API 放在同一 TLS 监听器，并对会话启用 Secure Cookie。

将本次安装状态目录下的公开 CA 文件 `pki/console-root.crt` 交给客户端并核对安装收据 `consoleAccess.caSHA256`。访问 `consoleAccess.origin`，用状态目录的 `admin.private.json` 私下交接初始账户。叶证书有效期一年。更新证书时以新的 TLS Secret 引用滚动更新 Web，确认原站点凭据保留、实际证书名称和新有效期可由客户端验证。数据库客户端继续使用 SQL Proxy 和其独立 CA。S3 与 MinIO 的外部入口各自验收。

## 端到端流程

使用 tools/acceptance/prepare-standard-acceptance.py 的 --site、--deployment、--out 建立新验收目录。它核对本次安装输入摘要和 Namespace、API Secret、发行目录 Secret 的实际 UID，经公开 API 创建新组织。所有业务 helper 必须显式设置 NEON_SITE_ROOT、KUBECONFIG，不能复制旧 Host/PKI 回执或组织 ID。

每个 PG 大版本均执行公开创建、真实资格、Proxy verify-full SQL、10000 行校验、业务压力触发的 VM/Runner 自动 7→8→7Gi、独立 root-only 只读接口取得 Guest 物理增长与回缩、WAL 两次结清和数据保持。Root watcher 必须在压力前取得原 VM/PG 实例基线；目标 IP 来自当前 Node 的 InternalIP，不使用固定名称到 IP 映射。

随后通过原公开 Operation 暂停、确认原 VM/Runner Gone 与 Host 结算，再恢复到新 VM UID，复核原数据，最后正常退役并确认 holds/managed placements 为零。VM/Runner 清单或单独的 manifest 改变不能代替 Guest 物理证据；失败、未知和原重试操作分别留档，不重放未知写请求。

### 验收命令顺序

以下从解包目录执行；为每轮选择全新的受保护目录和案例号，任何未知结果都先观察原 Operation：

```bash
export PATH="$PWD/bin:$PATH"
export KUBECONFIG=/path/to/cluster-kubeconfig
export NEON_SITE_ROOT=/var/lib/neon/acceptance-current
python3 -B tools/acceptance/prepare-standard-acceptance.py \
  --site /secure/site-config/site.json \
  --deployment /var/lib/neon/site-install/receipt.json --out "$NEON_SITE_ROOT"
organization=$(python3 -B -c 'import json,os,pathlib;print(json.loads((pathlib.Path(os.environ["NEON_SITE_ROOT"])/"organization.json").read_text())["id"])')
for pg in 17 18; do
  bash tools/acceptance/start-business-e2e.sh "$organization" "$pg" 001
  bash tools/acceptance/verify-business-sql.sh "$pg" 001
done
```

验证 Guest 动态大页时，为 PG17、PG18 各用一个新的业务样本，在创建命令第四个参数显式传入 `guest-hugetlb`。该规格由 API 的 `compute_flavors` 返回。若站点有多个地域，可通过 `NEON_E2E_REGION` 选择。程序会把选中的发行条目保存在样本目录的 `selected-runtime.private.json`，后续负载核对原 VM 的 Guest、Runner 和内核镜像。

```bash
for pg in 17 18; do
  bash tools/acceptance/start-business-e2e.sh "$organization" "$pg" 002 guest-hugetlb
  bash tools/acceptance/verify-business-sql.sh "$pg" 002
done
```

对每个当前 Running VM，从真实 VM.status.node 和 Node.InternalIP 找到实际 Host，读取本轮目录、原 VM UID、Node UID、socket 路径与内存 slot。独立观察需具有该 Host 根权限的只读通道及 Python 3，不能拿管理面 manifest 代替：

```bash
# 在实际 Host 上执行，参数均来自当前原实例；本命令只读，不改变预算或内存。
bash tools/acceptance/watch-root-resource.sh SOCKET_PATH VM_UID PRIVATE_OBSERVER_DIR SLOT_BYTES
```

大页验收沿用同一原 Host 的 Root 观察器。保留业务增长、收缩、再次增长和最后回落四个阶段的原 `root-observations.jsonl`。观察器按 VM、Compute 和 PG 进程身份记录每个 hstate 的整 Guest 页池、空闲页、已预约页、PG cgroup 的实际用量和内核迁移计数。若运行中缺少原数组登记见证，样本记录 `unknown`。把已经完成的同一实例观测按时间顺序交给下列离线读者；路径变量取自本次样本的实际回执。

```bash
python3 -B tools/acceptance/guest_huge_observation.py \
  --case "$NEON_SITE_ROOT/business-pg17-002" --vm-uid "$VM_UID" \
  --observations "$FIRST_ROOT_LOG" "$SECOND_ROOT_LOG" --output "$PRIVATE_RESULT"
```

该结果要求整 Guest 池和 PG cgroup 的实际已计费字节均完成往返。它分别保留 cgroup 预约与实际用量。对 PG18 使用本版样本与观测。Host 物理退账单独取自同一 Runner/QEMU 的观测与 Host 账本；还未取得的退账记录为 `unknown`。SQL、WAL 和调度操作结算继续使用各自的原始回执。

确认该实例已取得 Root 基线后，在管理节点对每个 PG 大版本运行内存验收。工具使用两轮真实 SQL 负载，分别确认 Grow、安全 normal Shrink、Regrow 和自动回落，记录原 VM、Runner、PG boot、策略代次和每个独立 Resize 操作。第二轮等第一次缩容结清再启动：

```bash
export NEON_MEMORY_ATTEMPT=001
bash tools/acceptance/verify-ramped-automatic-memory.sh 17 001
bash tools/acceptance/verify-ramped-automatic-memory.sh 18 001
```

将原 Host 的私有 `receipt.json` 取回管理节点，按实际案例路径关联两份同一实例的观测：

```bash
python3 -B tools/acceptance/verify-memory-cycle-witness.py MANAGEMENT_RECEIPT ROOT_RECEIPT WITNESS_OUT
```

两版本分别保留关联结果、同一 TLS 会话的连续提交回执和原项目数据校验。还需取得原 Timeline 的三个 Safekeeper 持久及提交位点、标准 Gate 上的 Host 结算和 PG 原范围释放证据，才能宣布对应的内存和 WAL 场景完成。观察超时或原操作状态不明时，按本轮现有证据接续读取。完成内存验收后进入生命周期验收：

```bash
for pg in 17 18; do
  bash tools/acceptance/run-lifecycle-round.sh "$pg" 001 suspend
  bash tools/acceptance/verify-lifecycle.sh "$pg" 001 retire
done
```

所有工具都拒绝覆盖已存在的原意图或案例目录。失败不能靠换组织、案例、UID、报告或清除账本伪装成功；新的已授权验证尝试应保留旧失败及其正式清理结果，再使用新案例号。公开归档只包含审核字段、物理观测和私有原件摘要。

## 干净卸载

先通过公开业务流程完成 Compute 退役。独占站点可执行：

```bash
bash tools/standard-clean.sh /secure/site-config/site.json /var/lib/neon/site-clean EXACT_SITE_NAME --erase-data
```

入口存档原 Helm 输入、对象 UID、Host 快照及私有元数据库备份；停止业务生产者并确认没有活动 Operation，再正常停止全部原容量写入者，等待原 Lease 自然过期。停域工具复用 SDK 的完整模型验证，接受新 Host 合法的 v3/v5 普通 Pod 账本以及后续 v10；未知格式、不完整来源、VM/Runner、Hold、managed placement 或未确认退出都拒绝。

正式结束原 Host 域后，普通 Pod 保护交回 Kubernetes，保留共享 CNI/DNS。只清理可证明属于原 Neon 的 VXLAN 接口、桥和 NAT 链引用；只删除声明且确认无监听的私有 socket；Node 变更绑定原 UID/RV 与原内容。旧派生标签只有原快照、完整原池及当前值共同确认时才清理。

Helm 逆依赖卸载后，删除独占 namespace 和 Neon CRD。Retain 数据卷按原 PVC/PV/Node UID 与明确的存储根目录逐一核验，仅删除原 PVC UID 对应子目录，确认物理数据不存在后删除原 PV；不递归删除整个存储根目录。原现场 8 卷；标准方案关闭重复的旧内置 Pageserver 后为 7 卷。外部 S3 不在此内置 MinIO 擦除合同内，须提供明确的供应方清理流程。

最终必须同时确认 release、独占 namespace/CRD、旧 Host 材料、普通 Pod 保护和原 PV 数据均无残留，共享平台健康且 Harbor 可用。卸载不会删除 RKE2、共享网络、StorageClass、共享 cert-manager 或 Harbor。

## 失败接续与待优化项

每个阶段先持久化意图，再执行变更。进程退出或客户端等待超时不表示操作未执行；优先查原回执、Helm history 和对象 UID。禁止手改回执制造成功、删除 VM finalizer、清 WAL 或重置预算。

reconcile-helm 仅处理原生进程明确失败、当前 revision 已失败且用户 values 与原冻结输入一致的情形；它建立新的明确 revision 并保留原失败。--retry-phase 只开放有证据证明尚未提交 Host Lease/CAS 输入的边界，或失败且 release 不存在的 Helm 安装。存在未知写入时保留原意图，不自动重放。

Root 资源读取未确认时关闭准入仍是正确选择。已修复已结清安全关闭后暂停排空的活性断点，保留原预算、Owner、实例和原 Operation 的身份校验；首次 HTTP 异常的细分根因和自动可信恢复状态机仍需后续研发，当前只使用已有受权恢复协议。

初装能够发现当时真实合格节点，Compute 放置使用 Kubernetes 原生选择条件和冻结的真实 Host 身份。当前尚无新 Node 持续注册、预算/资格接入与候选发布的完整闭环；未登记节点不会自动进入已有 Compute 的冻结池。待提供新节点后实施和验收，不能把已有节点的跨节点恢复宣称为新节点持续自动接入。

本轮 Host Chart 合同为 1..16 域、已验证 5 个 worker，控制面计划的更高上限不代表整套系统已验证该规模。其他资源规格、生产 HA/TLS、外部存储和故障恢复需分别资格与验收。既有 4 项私有 journal fixture 的跳过不计为通过。本轮核心 SQL/存储/控制面/内存流程不自动证明 Auth、Data API、Functions 等可选产品能力。

镜像构建早于最终 Git 提交，其已记录的基线加补丁不能改称为后来提交 SHA 的完整可重现认证。全量镜像与源码发行重新对齐按用户要求后续进行；当前实际所需制品已先发布 Harbor、精确摘要预检后才使用。

权限边界补充：placement.allowedNodeNames 只是放置筛选，开放筛选不能代表全局 Node 写授权。Agent 的 Node GET 与 Scheduler 的 Node GET/PATCH 都由本次可信 dsga.hostIdentities 的完整键集合生成非空 resourceNames；空可信集合直接拒绝。新增 Node 必须先完成可信登记和相应发行更新，不能借空列表扩大全局权限。本次 1、5、16 Host 渲染回归及实际 Kubernetes SubjectAccessReview 均核验该边界；Agent 始终无 Node PATCH 权限。

## 双版普通页与 Guest 大页发行

在 Linux 的标准组包命令中使用 `--dual-release <发行凭据清单>`。清单绑定原普通页模板、两版可重定位的大页资产、现场的独立四条目目录、两版 PostgreSQL 磁盘，以及 API、Web、Owner Agent 和其余运行镜像。可分发包包含通用模板和凭据摘要。现场原目录留在该场地私有证据目录。

`standard-up.sh` 按站点输入替换 registry、项目和区域，按原 Service、Secret、Host Lease 与 Node 发现结果绑定所有四条发行。PG17 和 PG18 默认均为 `standard`。请求 `guest-hugetlb` 才会选择对应的大页磁盘、Kernel、Runner 和资格作业。Daemon 制品由磁盘 Builder 消费。节点 Agent 使用独立的原授权续期修订，实际来源记录于包内 `standard-source-lock.json` 的 `dualFlavorRelease`。

## 控制面原位升级预演

已有安装升级控制面前，可在管理节点对目标包运行服务端预演。输入保留原安装目录、站点仓库和有效 Helm values。

```sh
python3 -B neon-standard/tools/standard-control-preview.py --site-operation "$original_site_operation" --out "$new_preview_dir"
```

回执包含原集群、命名空间、release 修订、API/Worker/Web 的实际目标镜像与资源差异。需要同时轮换运行目录时，提供 `--catalog-file` 和已验证过站点接线的候选文件。预演记录该文件摘要与目标 Secret 引用。运行时资格、业务数据保全、正式升级和升级后的 SQL 读回各自保存回执。

正式执行、原 SQL 对账及维护退出见[控制面升级事务](控制面升级事务.zh-CN.md)。

## 已发布节点停止证明的读取权限

受信站点发布者保存原不可变 ConfigMap 的 UID、证明 SHA256 和原 Node、Pod 身份后，可通过标准维护入口让当前 Scheduler 读取该证明。

```sh
python3 -B neon-standard/tools/standard-site.py authorize-node-stop \
  --site "$original_site_input" --state "$original_site_state" \
  --node-stop-reference "$trusted_source_reference"
```

引用文件用 `neon-dsga-node-stop-access/v1`。提供 `scope`、原集群 `clusterUID`、`node` 的 `name` 和 `uid`、`pod` 和 `claim` 的 `namespace`、`name` 和 `uid`，以及原证明的 `sha256`。领取证明前由原节点采集器完整验收物理状态。

维护入口读取原站点状态和不可变证明。它只为 `kube-system` 中这一个名称创建 ConfigMap `get` 权限。Role 和 RoleBinding 绑定原 ConfigMap UID，重复执行会回读并沿用原资源。退役仍由 Scheduler 和原 Owner 校验原证明、节点和配额，原 Chart 的显式名单继续适用于旧部署。

## Scheduler 的 Pod 保护权限

首次站点安装在 Host 账本激活前读取受管节点上的未结束 Pod，并用实际 Scheduler ServiceAccount 的 SubjectAccessReview 核对相关命名空间的 Pod `get` 和 `patch`。相同检查覆盖显式配置的命名空间和本次工作命名空间。缺少权限时会指出命名空间和操作，先补齐站点 Helm 配置再继续 Host 激活。

为现有站点新增工作命名空间时，先由该站点的 Helm 发行创建命名空间。在共享 Autoscaler 发行的 `dsga.scheduler.podProtectionNamespaces` 保留既有命名空间并加入新命名空间，预览只增加对应的 Role 和 RoleBinding，再执行升级。发布工作负载前，使用站点 kubeconfig 执行 `python3 -B tools/standard_pod_protection.py --namespace <工作命名空间>`。参数可重复，用于同时验证多个命名空间。

Scheduler 启动时会等待已有 Pod 和 Node 完成初始记账。启动超时的日志会列出尚未完成的对象种类、UID、命名空间和名称。授权失败时核对对应命名空间的实际 ServiceAccount 权限，再观察 Scheduler 就绪和一次真实调度。

## Guest HugeTLB 目录预检

用 `tools/standard_guest_huge_pool.py` 检查版本 3 目录中的 `guest-hugetlb` 行。准备独立核验的目录摘要、Guest 构建回执与摘要、支持 v2 供给协议的 Guard 提交，以及最低档真实启动时采集的可用内存下界。所有内存输入均以字节计。输出路径必须尚不存在。

```sh
python3 -IB tools/standard_guest_huge_pool.py "$catalog" \
  --sha256 "$catalog_sha" --receipts "$receipts" --receipts-sha256 "$receipts_sha" \
  --v2-guard-commit "$guard_commit" --low-memtotal-floor "$memtotal_floor" \
  --out "$new_catalog"
```

默认模式保留各档预算，将启动池设为首档向量，逐页型冻结上限。每档和任意两档之间的过渡都必须落在首档实测下界内。过渡按普通页较大值、外部预留上界和各页型较大值之和计算。若超出预算，检查报错中的目标与缺口，保留原始证据。

如需从已分离启动池与上限的非默认来源另建自动规格，向同一命令同时传入以下五项。工具先核对原生最大容量及对应页池，再按自动策略和启动数组逐型计算新规格。

- `--auto-flavor` 指定未占用的新规格 ID。
- `--auto-max-buffers` 必须等于自动策略的最大缓冲区数量，且低于原生最大数量。
- `--auto-normal-bytes` 为各档统一的普通页上限，按 64 KiB 对齐，至少保留原首档额度并严格高于实测最低要求。
- `--minimum-normal-bytes` 取自资格采集的普通页最低要求。
- `--outside-total-bytes` 取自资格采集的外部总量，不能超过来源预留上界。

自动模式保留原行并追加非默认规格。检查标准输出的 `retainedSourceBudget`。原行可能仍无法通过首次资格采集，应在对外开放前排除未通过的规格。静态预检不能代替各版本实际启动、Host 归属与运行时资格验证。

## 站点 Compute 冷启动预算

在标准站点输入 JSON 中可加入 "worker": {"computeStartupTimeoutSeconds": 720}。720 仅为示例。按实际站点冷拉镜像、初始化容器、Guest 和 Runner 的启动耗时选择秒数。只接受 1 到 2147483647 之间的整数。省略 worker 时沿用发行配置，当前 Chart 默认 300 秒。站点输入不能通过该对象覆盖节点选择、资源或进程模式。

生成后核对 values/control.json 中的 worker.computeStartupTimeoutSeconds 和站点指向的控制面 Chart。独立 Worker 启用时仅 Worker 接收该环境变量。合并进程时由角色为 all 的 API 接收。存储、资格签发、路由、首次 SQL 和故障恢复各自计时。仍须按原订单与 Owner 核对，禁止超时后另发订单。
