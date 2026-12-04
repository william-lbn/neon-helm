# Compute 资格作业

这个 Chart 供现有站点的独立 Compute 资格流程使用。通过标准工具为同一 PostgreSQL 大版本准备运行目录、当前身份约束以及试验专用凭据。Job 使用固定镜像摘要和已存在的 API ServiceAccount。站点配置单独保存，不随 Chart 打包。

CI 使用 `tests/fixtures/helm/neon-compute-pilot.json` 检查已声明的 Chart、Job 和外部 Secret 引用。该夹具只用于离线渲染。实际产品接入及端到端验收见 [Compute 资格配置](../../docs/standard/qualified-compute-profiles.zh-CN.md)。
