# 站点对象存储 TLS

全新标准安装可在 `site-input.json` 选择 `"objectStorageTransport":"site-tls"` 和 `"allowLabHTTPObjectStorage":false`。旧 HTTP 站点使用原冻结输入。TLS 模式继续使用同一份站点的对象存储区域、独立产品 bucket、原生 S3 签名、原产品限制策略，以及独立的页面和 WAL 凭据。

| 连接 | TLS 对端 | 信任与授权 |
| --- | --- | --- |
| Safekeeper、原生 Pageserver、独立 managed Pageserver → MinIO 9000 | `minio.<namespace>.svc.<cluster-domain>` | Rust AWS SDK 经 native roots 读取只读 `SSL_CERT_FILE`，仍按各自 prefix 和原 bucket 写入 |
| 两个 mc 初始化 Job → MinIO 9000 | 同一 MinIO DNS | 首个 Job 仅初始化数据库 bucket，另一个创建受限的产品 bucket/身份/策略 |
| API、Worker、独立 Storage Gateway → 产品 bucket | 同一 MinIO DNS | Go MinIO 客户端独立的根证书池和同一受限产品身份 |
| MinIO 管理前端 → MinIO 9001 | 同一 MinIO DNS | Nginx 校验服务端证书与名称；源地址限制、独立管理域名和原管理认证继续有效 |
| S3 前端与签名文件入口 → 产品 S3 8793 | 原 release 的 S3 Service DNS | 服务端使用单独的密钥，两个 Nginx 入口校验站点 CA 和准确名称；保留签名的 Host、原始路径和查询 |

原 SQL Proxy 的 `metrics backup` 与 `parquet upload` 属于独立可选出口，标准 Chart 没有配置这些底层 S3 客户端。Proxy 到 PostgreSQL、Pageserver 到 Controller、存储 Broker、管理/健康探针是各自独立的传输路径。独立部署的 Storage Gateway 可显式设置 Chart 的 `internalTLS.caSecret/serverSecret` 并配套入口使用同一 Service DNS。更换独立 Gateway 所有者时应通过既有接管流程绑定原账户与源 Service。

站点私有操作目录存放对象根 CA 私钥。工作负载只收到本服务需要的公钥或叶子密钥。MinIO 与 S3 应用使用不同的叶子，Secret 标记 immutable，站点收据记录 UID、证书 SHA-256 与 DNS。MinIO 以原 UID 1000 读取独占的只读凭据投影，数据 PVC 的所有权不参与 TLS 配置。内置 MinIO 仍是单实例，生产可用性和备份恢复另行验证。

## 原有数据的迁移验收

既有站点升级前固定原 release/revision、MinIO/PV/PVC UID、bucket 及 prefix、原 Secret UID、原产品对象版本/哈希、Safekeeper WAL 位置与 Pageserver timeline。先备妥独立的新 TLS 叶子与公共根，核对镜像、完整 SAN 和原 MinIO 身份。原 HTTPS 外部入口与管理域名继续使用原证书，各客户端认证保持原角色。

原有产品 Secret 为 immutable，内容含历史 endpoint 和原受限身份。迁移应在私有站点事务中投影正确的 HTTPS endpoint，同时继承同一受限身份，记录新 Secret 的 UID、原 UID 及公共配置哈希。原 product-bucket 初始化 Job 具备变更用户/策略的能力。既有站点的发布者需在有明确维护窗口时切换 MinIO 和客户端；重放初始化 Job 或重新签发业务访问密钥需要单独的变更范围。

在 228 通过原用户验证总量、一个既有对象字节哈希、原持久化订单、每个原 timeline 的页面/归档 WAL 连续性，以及 MinIO 管理入口的源地址限制和拒绝情形。证书名称或 CA 错误时必须在发送凭据之前终止 TLS。回退按原 release、原 Secret 与原数据身份进行；保留原 WAL、bucket、PVC 与所有证据。118 的源码、单件 TLS 和离线 Chart 回执不计入跨组件或业务认证。
