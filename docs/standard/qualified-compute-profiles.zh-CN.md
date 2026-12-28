# 发行普通页固定规格和小规格 CPU 选择范围

## 用户选择与实际配额

对于同一 PostgreSQL 大版本、区域、内存和运行环境，创建项目或端点时允许用户选择已验证的 CPU 档位。客户端按毫核和 MiB 提交上下限。小规格采用固定 CPU 模式，两个 CPU 值相等。用户未指定规格时才采用最小已验证档。内存、镜像或内核不同时应提供独立选项。用户可在同一版本与区域内确认切换，系统不得自行更换规格、节点或放宽配额。普通弹性实例继续按已批准的上下限和独立预算提供服务。

### 多档资格与重装

在下文的独立小规格清单中选用 `neon-qualified-compact-compute/v2`。每一条 profiles 仍对应一次完整且独立的真实启动。相同 PostgreSQL 版本和规格 ID 的实测记录构成一组。只允许 CPU、Runner 的 CPU 请求和上限随选择变化。打包器核对原操作、同一实例的实际 CPU、内存、原始 VM、Pod、启动和 TLS SQL 回执，在公开 CPU 步长内逐档核实。重复、缺档、跨内核或借用其他档的证据都要停止打包。仅一档时仍保留其原始精确规格。v1 清单沿用每项单独选择的规则。

发行包保留每个实测档位的独立来源摘要。每次解包都应由这些记录重建范围与默认值，不能由 Helm 参数指定上下限。安装时只选择大版本和规格 ID，按目标站点重新发现资源。安装前应使用发行控制面逐档还原原有计划并核对预算。原封存操作不随新增选项变化。

### 现场验收

在 228 的真实控制台对照创建请求与操作号，核对 API 受理值、冻结计划、宿主机预算、调度结果、VM 的 CPU 限额与内存、Runner 的请求和限制。核对数据库版本、连接证书、读写和实际结算。记录用户可用内存与宿主开销的区别。无可用容量时保留选择并给出原因，禁止自动改档或补单。只读预览、单元测试和正式包的来源核验各自单独记账。最终从零安装后仍须从页面完整回归。

## 原单档发行路径

标准双规格发行继续提供 PG17、PG18 对应的默认普通页和显式 HugeTLB 四项。每个额外条目单独指定 PostgreSQL 大版本和 flavor ID。CPU 以毫核、内存以 MiB 表达。发行器从原出生的硬资源推导固定上下限；站点按 ID 选择已随包冻结的条目。

## 发行输入

在原 `package-standard-site.py --dual-release <dual.json>` 命令中增加 `--qualified-compute <compute.json>`。使用供正式 API/Worker 构建的 Go、模块缓存和完整干净的控制面检出。发行器用该模块锁编译只读核验器，并用该提交的生产 Catalog 解析器检查站点投影。原源码、正式镜像和 Chart 的双规格验证继续生效。

```json
{
  "apiVersion": "neon-qualified-compute/v1",
  "controlCommit": "<本次正式 CP 的完整提交>",
  "profiles": [{
    "id": "ordinary-fixed-small",
    "postgresVersion": 17,
    "nonce": "<采样前由读者生成的原挑战>",
    "sources": {
      "plan": {"path": "source/plan.json", "sha256": "<原文件 SHA-256>"},
      "vm": {"path": "source/vm.json", "sha256": "<原文件 SHA-256>"},
      "pod": {"path": "source/pod.json", "sha256": "<原文件 SHA-256>"},
      "node": {"path": "source/node.json", "sha256": "<原文件 SHA-256>"},
      "birth": {"path": "source/birth.json", "sha256": "<原文件 SHA-256>"},
      "qualification": {"path": "source/platform-qualification.json", "sha256": "<原文件 SHA-256>"},
      "cpu": {"path": "source/runner-cpu-observation.json", "sha256": "<原文件 SHA-256>"}
    }
  }]
}
```

输入取自可信资格人员对合法 Linux 测试出生的原始归档。计划取自控制面原创建操作。VM、Pod、Node、出生与平台资格取自同一现场；CPU 取自同一 Runner 的已完成挑战读回。原始文档在发行工作目录中以私有权限保存。标准包只携带模板、原文件摘要和平台资格摘要。

核验器用生产 SDK 解码保护中的原始 journal、结清的首次服务准入、原平台资格和 Runner 出生，并核对 VM/Pod/Node UID、Node v11 CPU 持有、Runner cgroup 配额、虚拟 CPU 拓扑、内存槽、宿主内存持有和原始 PG buffer 数量。完整固定规格要求 CPU 及内存的 min/use/max 相等。500m 的实测目标是 500m cgroup 配额及一个在线虚拟 CPU。普通页组合要求原 HugeTLB 池数量为零。对每一笔新订单仍执行独立的出生、资格签发、Host 持有和首次服务准入。

原基本模板提供相同大版本、可搬迁镜像和策略文件。额外条目可提供已资格验证的预算、root 限制、Runner 请求、确切供应目标及其内存策略。策略需要在同一固定内存下至少提供两个已有来源的不同 buffer 目标。应用额外 kernel、guest、qualifier 或物理策略文件时，应先在对应的正式基础物料发行中绑定其独立资格。合格额度不足时返回失败。物理容量余量和旧请求的 CPU limit 不能授予新规格。

## 站点选择

在标准站点输入中增加如下字段。相同 ID 在 PG17、PG18 上分别取得资格后可分别选择。

```json
{"computeProfiles":[{"postgresVersion":17,"id":"ordinary-fixed-small"}]}
```

全新站点执行原 `standard-init.py` 和 `standard-site.py`。安装器在目标站点读取实际服务、Secret、节点和 Lease，为每项重新绑定。省略该字段可沿用原目录。

对已有站点，把原 Catalog 原件保存在操作私有目录。用下列命令仅生成候选文件，核对原普通页和 HugeTLB 条目的位置、内容，以及新行的已冻结站点绑定。

```sh
python3 -B tools/standard-compute-catalog.py --package "$PACKAGE" --original "$ORIGINAL_CATALOG" --settings "$SITE_SETTINGS" --out "$NEW_CATALOG"
```

随后使用标准控制面升级预演、现场对象 UID 和正式维护窗口流程。采用 catalog-only 模式时，原 API/Worker 须已运行验证该额外规格的同一正式镜像，两份 Foundation 回执须绑定本次起点的原目录。包外改写、未选 PG 大版本、替换默认项、删除或重排既有条目将失败。

## 首个隔离资格实例

先准备一个独占、没有既有 VM 和 Host 账本的 Kubernetes 集群。由该集群的预算负责人在站点配置中给出真实 `systemBytes` 和 `systemCPUMillicores`。目标集群的 `kube-system` UID 只约束这次隔离安装。资格站点的 Console、SQL 均使用 ClusterIP；从可到达集群网络的操作端运行首单。

`--qualification-input` 单独接受 `{"apiVersion":"neon-isolated-compute-qualification/v1","clusterUID":"<实际资格集群 UID>","candidates":[...]}`。每个候选包含 `postgresVersion`、`id`、`cpuMilli`、`memoryMiB`、`memorySlotBytes`、`budget`、`resourceLimits`、`runnerMemoryRequestBytes`、`runnerMemoryLimitBytes`、`supplyTargets`、`automatic`。后四套预算结构沿用当前对应普通页发行的 CP 协议。为新的内存范围提供独立的预算依据，尤其要核齐系统、PG、过渡和安全余量。一个固定内存下可配置两个独立 buffer 目标。合格镜像、策略、权限、服务和落盘目标由原普通页基础模板提供。

```sh
python3 -B tools/standard-init.py --config "$DEDICATED_SITE" --qualification-input "$CANDIDATES" --out "$SITE"
python3 -B tools/standard-site.py install --site "$SITE/site.json" --state "$STATE"
python3 -B tools/acceptance/prepare-standard-acceptance.py --site "$SITE/site.json" --deployment "$STATE/receipt.json" --out "$ACCEPTANCE"
NEON_SITE_ROOT="$ACCEPTANCE" KUBECONFIG="$QUALIFICATION_KUBECONFIG" sh tools/acceptance/start-business-e2e.sh "$ORG" "$PG" "$CASE" "$FLAVOR"
```

从 prepare 工具的实际输出取新组织 ID，将 CASE 设为本次三位验收编号。安装器要求原 Node/Pod 快照、不可重复的首次 Host CAS、经原 scheduler 发布的 v11 账本和显式 CPU 系统预留。对通过首单的实例，从 `operations.payload->'dsga_creation'` 按该项目及创建操作 ID 导出冻结原计划；该对象仅引用凭据，原管理 Secret 不作为发行输入。

在与资格 API、Runner PodIP 可达的只读操作端，使用正式 CP 的 api/go.mod 编译随包源码，或使用同一源码生成的已校验 Linux 工具。

```sh
(cd "$CONTROL_SOURCE/api" && go build -mod=readonly -o "$EXPORT_TOOL" "$PACKAGE/tools/compute-profile-export/main.go")
"$EXPORT_TOOL" -kubeconfig "$QUALIFICATION_KUBECONFIG" -namespace "$NS" -vm "$VM" -uid "$VM_UID" -plan "$FROZEN_PLAN" -control-commit "$CONTROL_COMMIT" -out "$EVIDENCE"
```

导出器通过原 VM 的 UID、incarnation 和 compute ID 调用生产 CPU 读者。SDK 生成新 nonce，并在两次读取原身份之间完成同 Runner cgroup 与 Node 承诺核对。导出包含原计划、六份只读来源和 `manifest.json`。一次可将同一控制面提交下的独立来源整合为多个 profiles。拿该 manifest 执行正式发行步骤，然后在业务站点通过 `computeProfiles` 选择。资格集群的 VM/Pod/节点 UID 仅存在于被核对的私有原件中。

## 已通过首次启动的 Compact 规格

小规格沿用 [同站点首次启动](shared-compute-pilot.zh-CN.md) 的独立内核、Guest 和普通页资源合同。每个主版本与规格各自取得资格。常规的 `--qualified-compute` 输入继续限于原固定规格。新增路径在标准站点接续打包程序中启用，原四条发行记录和已批准的弹性范围都要保留。

### 取证时点与最小材料

先从已冻结的控制面和 Helm 提交生成标准包。使用原来源锁在真实站点执行已批准的小规格首次启动。在释放实例前取得原 `compute-profile-export` 导出、公开操作终态和该端点的业务 SQL 成功回执。沿用已有订单及 SQL 结果。遇到不明结果只查询原件。

`--foundations` 指向的私有材料目录下增加 `compact-compute/manifest.json`。清单仅含 `apiVersion`、`sourceLockSHA256`、`controlCommit`、`profiles`。版本为 `neon-qualified-compact-compute/v1`，其余两项分别为未加入规格池的原标准包来源锁原字节摘要和控制面提交全号。每个条目仅含 `id`、`postgresVersion` 与 `sources`。每份来源用清单所在目录下的相对 `path` 和原字节 `sha256` 定位。导出清单引用的文件以导出清单所在目录为准。

| 来源 | 要保留的原件 |
|---|---|
| export | 该笔订单的原生导出清单及七份原件，同一次 Runner 挑战和 Host 记账 |
| material | 资格准备时核准的小规格描述，以及原装盘回执、根盘读回、真实内核与镜像清单 |
| public | 当时运行的公开目录原字节 |
| values | 已验收的私有 Chart values，含批准合同与目录内容 |
| accepted | 试点程序成功输出的受理回执，含项目、操作、候选及冻结计划摘要 |
| payload | 同一操作的原 `operations.payload`，其中 `dsga_creation` 与原导出计划逐字节相同 |
| operation | 公开创建终态，含 `projectID operationID operationStatus` |
| sql | 同一项目和端点的原 `verify-business-sql.sh` 成功结果，含实际主版本、双端校验证书和有序数据校验值 |

私有资料置于包、源码和日志目录之外。按原始 JSON 保存，不重排计划键或添加换行，不附密码、令牌、连接串或 Secret 内容。每次启动只支持自己的资格证据。未取得终态、原 VM 已替换、身份变化、SQL 失败或制品不同均停止签发。不会因原件不足再次提交操作。

### 发行和重装

在同一来源、相同参数的 `package-qualified-site-successor.py` 正式打包过程中加入 `--compact-compute-sha256`，取值为独立核准的上述清单原字节 SHA-256。准备配方时不带此参数。打包器先复现之前的来源锁，然后用原模块核对实测数据和整份已接受计划，复算纯发行行与当前站点投影。核对工作使用离线依赖，不接触集群。证据核验与新包解压均成功后才认可新包回执。

新包通过 `qualifiedComputeProfiles` 绑定前置来源锁、审核清单、普通规格的有效目录和新增池。随包只保留可搬迁模板与摘要。确认两版数据库各自的规格已具备真实证据后，使用标准 `computeProfiles` 选择已批准的主版本和 ID。站点安装按实时发现重新绑定命名空间、存储、调度节点和租约，保留镜像摘要。旧站点增量操作仍按正式维护流程执行。每个小规格只承诺其实际资源组合，用户可选范围仍需完整的独立弹性矩阵。打包不能代替从零安装后的前端、SQL、伸缩、退役与回滚验收。
