# 既有站点的对象存储 TLS 维护

全新站点在正常安装输入中使用 `"objectStorageTransport":"site-tls"` 和 `"allowLabHTTPObjectStorage":false`。安装器为新站点生成 MinIO、产品 S3 与受限 bucket 所需的配置。参见 [站点对象存储 TLS](站点对象存储TLS.zh-CN.md)。

既有站点使用 `tools/standard-storage-maintenance.py`。它读取原 MinIO、受限产品账户、独立 Pageserver 和三台 Safekeeper，在原 PVC 上更换传输方式。支持同一个工作负载命名空间中的三个独立 Helm release、单副本私有 MinIO、独立托管 Pageserver，以及控制面内置的产品 S3 监听器。现有业务提供公开 HTTPS 入口、原会话和原签名对象读取能力。维护期间 MinIO 的单副本会重启，客户端可能短暂中断。

## 原站点输入

将 `target.json` 保存在站点操作账户私有目录。下列结构中的值来自原安装或现场读取。UID 使用 Kubernetes 返回值，PG 版本来自原数据库。宿主机的 `packageRoot` 为已复开校验的正式包目录，`packageInventorySHA256` 为其 `SHA256SUMS` 文件的 SHA-256。目标 Kubernetes 集群由原 kubeconfig、kube-system UID 和业务命名空间 UID 共同指定。

```json
{
  "site": "RETAINED-SITE",
  "namespace": "neon-product",
  "clusterDomain": "cluster.local",
  "clusterUID": "ORIGINAL-KUBE-SYSTEM-UID",
  "namespaceUID": "ORIGINAL-WORKLOAD-NAMESPACE-UID",
  "kubeconfig": "/private/original/kubeconfig",
  "packageRoot": "/verified/neon-standard",
  "packageInventorySHA256": "ORIGINAL-PACKAGE-INVENTORY-SHA256",
  "registry": "registry.site.example:5000",
  "registryProject": "neon",
  "releases": {
    "core": {"name": "ORIGINAL-CORE-RELEASE", "revision": 1},
    "pageserver": {"name": "ORIGINAL-PAGESERVER-RELEASE", "revision": 1},
    "control": {"name": "ORIGINAL-CONTROL-RELEASE", "revision": 1}
  },
  "secretUIDs": {
    "ORIGINAL-MINIO-ROOT-SECRET": "UID",
    "ORIGINAL-PRODUCT-CONFIG-SECRET": "UID"
  },
  "minioServiceUID": "UID",
  "claims": {
    "minio-data": {"uid": "UID", "volumeName": "PV", "volumeUID": "PV-UID"},
    "safekeeper1-data": {"uid": "UID", "volumeName": "PV", "volumeUID": "PV-UID"},
    "safekeeper2-data": {"uid": "UID", "volumeName": "PV", "volumeUID": "PV-UID"},
    "safekeeper3-data": {"uid": "UID", "volumeName": "PV", "volumeUID": "PV-UID"},
    "ORIGINAL-PAGESERVER-CLAIM": {"uid": "UID", "volumeName": "PV", "volumeUID": "PV-UID"}
  },
  "owners": {
    "safekeeper1": {"serviceUID": "UID", "observerTokenFile": "/private/original/wal-observer"},
    "safekeeper2": {"serviceUID": "UID", "observerTokenFile": "/private/original/wal-observer"},
    "safekeeper3": {"serviceUID": "UID", "observerTokenFile": "/private/original/wal-observer"},
    "pageserver-managed": {"serviceUID": "UID", "observerTokenFile": "/private/original/pageserver-observer"}
  },
  "timelines": [{"tenant": "ORIGINAL-32-HEX", "timeline": "ORIGINAL-32-HEX", "pg": 17}],
  "objects": {
    "origin": "https://console.site.example:31303",
    "caFile": "/private/original/console-root.crt",
    "caSHA256": "ORIGINAL-CONSOLE-ROOT-SHA256",
    "readerState": "/private/original/reader-storage-state.json",
    "inventories": [
      {"path": "/api/v1/projects/prj_0123456789abcdef/branches/br_0123456789abcdef/storage/buckets", "expected": ["orders"]},
      {"path": "/api/v1/projects/prj_0123456789abcdef/branches/br_0123456789abcdef/storage/buckets/orders/objects", "expected": ["original-order.json"]}
    ],
    "originals": [
      {"path": "/storage/v1/br_0123456789abcdef/orders", "key": "original-order.json", "urlFile": "/private/original/signed-object-url",
       "bytes": 100, "sha256": "ORIGINAL-BYTE-SHA256"}
    ]
  }
}
```

逐项列入要保护的全部原应用分支、数据库 timeline、桶和文件。工具遍历原产品 API 的每一页，与每个桶的实际键集合核对，再按长度和 SHA-256 读取每个原文件。空桶的 `expected` 使用空数组。按原只读产品账户刷新同一路径中的短时签名 URL 或会话，保留 `target.json` 中的原始文件身份。存储管理接口启用认证时提供原观察令牌。每轮还使用原受限产品身份向当前 MinIO 服务发送签名 HEAD，TLS 监听器必须通过私有 CA 与原 Service DNS 的验证。

## 计划、执行与恢复

使用同一维护主机、原 kubeconfig 和固定发行的 Helm。把随包的 `bin` 放在 PATH 前面，并提供 `kubectl`、`openssl` 和 Python 依赖 PyYAML。`--state` 是独立的 0700 目录。下例的 `TOOL` 为本包或对应已验签收的独立维护工具。

```sh
export PATH="$PACKAGE/bin:$PATH"
python3 -B "$TOOL" plan --target "$TARGET" --state "$STATE"
python3 -B "$TOOL" observe --target "$TARGET" --state "$STATE" --expect "$PLAN_SHA256"
python3 -B "$TOOL" prepare --target "$TARGET" --state "$STATE" --expect "$PLAN_SHA256"
python3 -B "$TOOL" advance --target "$TARGET" --state "$STATE" --expect "$PLAN_SHA256"
```

`plan` 绑定原 Secret 的 UID 和内容哈希、五个 Deployment 与 PVC/PV 归属、原业务字节、三节点 WAL、Pageserver LSN，以及每个阶段的实际 Chart 预演。审阅 `receipt.json` 和维护窗口后再调用 `prepare`。它保留原 Secret，生成这次维护独占的不可变 TLS 和产品配置 Secret。根私钥留在本地 0700 目录。原配置私有副本包含凭据，随原站点密钥资料保管。

每次 `advance` 提交一个阶段。首先在原 MinIO Pod 上增加 9443 和 9444 私有 TLS 端口，然后依次迁移三个 WAL 节点、Pageserver 和产品。原生 MinIO 监听完成切换后，产品、Pageserver 和三个 WAL 实例逐个回到 9000 和 9001，最后移除两个临时端口。Helm 使用原 release 并关闭初始化 hook。期间保持三个 release 的独占维护窗口。每个阶段完成后都比较原始挂载、签名对象、三节点 flush/commit/backup 和页面 remote 位置。全部阶段完成后执行 `settle`。

失去命令回执时执行 `recover`。它核对原日志、Helm revision、期望的资源和 values 哈希。需要撤销时执行 `rollback`，每次只反转最后一个已提交阶段。已登记的失败或遗留 pending-upgrade 可以按该阶段的唯一标记和期望清单回到原 revision。恢复回滚命令使用 `recover` 或 `retry-rollback`。逐步回到原状态后执行 `settle`。操作根中的 `plan.json` 保留冻结计划，`observations/<sha256>.json` 保存每一已结清 revision 的实际原对象和 WAL 读取明细，`receipt.json` 中的事件给出对应指纹和时间。只要仍要使用 Helm 历史回退，就保留私有操作根和本次不可变 Secret。
