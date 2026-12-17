# compute-management-gateway

认证的 Compute 管理与隔离的资源凭据代理。属于 [Neon Helm](../../README.md)。

当前完整产品使用[标准部署流程](../../docs/standard/README.zh-CN.md)及显式生成的站点 values；Chart 版本以 Chart.yaml 为准。配置由 values.schema.json 校验，不跳过校验。镜像按摘要锁定，凭据通过 Secret 引用，不在默认值中放现场密码、地址或 UID。

Helm 管理常驻对象；业务运行时及原生预算由对应所有者管理。升级保持原 release 身份，未知结果按[原操作接续](../../docs/standard/故障与接续.zh-CN.md)处理。CI 负责源码、渲染和打包检查，不能替代真实业务验收。

站点可通过 `dsga.privatePrewarm.enabled` 启用 Gateway 到受管 Compute 的预热客户端证书。启用前准备本发布命名空间中的客户端 TLS Secret 和 Compute 服务端 CA ConfigMap。客户端证书须允许 ClientAuth，ConfigMap 的 `ca.crt` 应包含对应 Compute 专用 Issuer 的公钥证书链。分别用 `clientTLSSecret` 和 `computeCAConfigMap` 引用这两个对象。普通管理服务仍使用单独的 DSGA 监听证书。
